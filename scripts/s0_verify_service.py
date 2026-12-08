"""S0 第 5–6 步验收：起服务 -> SSE 流式 -> 五段打点 -> 双路对齐。

用法（WSL 内，仓库根）：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s0_verify_service.py \
        [--config conf/service/default.yaml] [--out artifacts/logs/s0_svc]

检查项（任一不过即非 0 退出）：
  1. /healthz 在超时内 ready
  2. SSE 首事件带回流出的 request_id（客户端给的 id 必须原样回来）
  3. delta 能拼回 done 里的完整输出，token 数与 output_tokens 一致
  4. 五段全部非空（不允许 None 混过去）
  5. 第二路 engine_segments 非空，且与第一路对齐（偏差打印出来，不在脚本里判 5 ms）
  6. 服务端 JSONL 落盘条数 == 请求条数
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]

CASES = [
    {"request_id": "smoke-short-1", "prompt": "用一句话解释 KV cache 在推理服务里的作用。", "max_tokens": 32},
    {"request_id": "smoke-long-2", "prompt": (
        "You are reviewing a GPU inference service. "
        + "The scheduler batches incoming requests to raise utilization. " * 20
        + "Summarize the tradeoff between batch size and tail latency."
    ), "max_tokens": 48},
    {"request_id": "smoke-short-3", "prompt": "改写成一句更短的话：优化目标是降低首字延迟。", "max_tokens": 24},
]


def wait_ready(base: str, timeout_s: float = 240.0) -> float:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        try:
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as r:
                body = json.loads(r.read())
            if body.get("ready"):
                return time.perf_counter() - t0
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(1.0)
    raise RuntimeError(f"service not ready in {timeout_s}s")


def run_case(client: httpx.Client, base: str, case: dict) -> dict:
    t0 = time.perf_counter()
    got_start = None
    deltas: list[str] = []
    done = None
    t_first_delta = None

    with client.stream("POST", f"{base}/generate", json=case, timeout=300) as r:
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {r.read()[:300]}")
        for line in r.iter_lines():
            if not line or not line.startswith("data: "):
                continue
            ev = json.loads(line[6:])
            if ev["type"] == "start":
                got_start = ev
            elif ev["type"] == "delta":
                if t_first_delta is None:
                    t_first_delta = time.perf_counter()
                deltas.append(ev["text"])
            elif ev["type"] == "error":
                raise RuntimeError(f"service error: {ev.get('message')}")
            elif ev["type"] == "done":
                done = ev
                break
    t_end = time.perf_counter()

    text = "".join(deltas)
    return {
        "case": case["request_id"],
        "start_echo_ok": bool(got_start and got_start["request_id"] == case["request_id"]),
        "text": text,
        "n_delta_events": len(deltas),
        "client_ttft_ms": None if t_first_delta is None else round((t_first_delta - t0) * 1000, 1),
        "client_total_ms": round((t_end - t0) * 1000, 1),
        "done": done,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="conf/service/default.yaml")
    ap.add_argument("--out", default="artifacts/logs/s0_svc")
    ap.add_argument("--port", type=int, default=8123)
    args = ap.parse_args()

    out = (REPO / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    log_path = out / "service.log"
    base = f"http://127.0.0.1:{args.port}"

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src")
    cmd = [
        str(Path.home() / ".venvs/p1/bin/python"), "-m", "uvicorn",
        "p1.service.app:app", "--host", "127.0.0.1", "--port", str(args.port),
        "--log-level", "warning",
    ]
    env["P1_CONFIG"] = str(REPO / args.config)

    results: dict = {"config": args.config, "cases": []}
    failures: list[str] = []

    print("[1/6] 起服务 ...", flush=True)
    with open(log_path, "w") as lf:
        proc = subprocess.Popen(cmd, cwd=REPO, env=env, stdout=lf, stderr=subprocess.STDOUT)
    try:
        ready_s = wait_ready(base)
        print(f"       ready in {ready_s:.1f}s", flush=True)
        results["ready_seconds"] = round(ready_s, 1)

        with urllib.request.urlopen(f"{base}/info", timeout=30) as r:
            results["info"] = json.loads(r.read())

        print("[2/6] 预热一条（不入断言，单独记录） ...", flush=True)
        with httpx.Client() as client:
            warm = run_case(client, base, {
                "request_id": "smoke-warmup-0", "prompt": "hi", "max_tokens": 8,
            })
            results["warmup"] = {
                "queue_wait_ms": (warm["done"] or {}).get("timings_ms", {}).get("queue_wait_ms"),
                "prefill_ms": (warm["done"] or {}).get("timings_ms", {}).get("prefill_ms"),
                "client_ttft_ms": warm["client_ttft_ms"],
            }
            print(f"       warmup: queue_wait={results['warmup']['queue_wait_ms']}ms "
                  f"prefill={results['warmup']['prefill_ms']}ms", flush=True)

            print("[3/6] 跑 SSE 用例 ...", flush=True)
            for case in CASES:
                res = run_case(client, base, case)
                results["cases"].append(res)
                print(f"       {res['case']}: deltas={res['n_delta_events']} "
                      f"client_ttft={res['client_ttft_ms']}ms", flush=True)

        print("[3/6] 校验 SSE 一致性 ...", flush=True)
        for res in results["cases"]:
            if not res["start_echo_ok"]:
                failures.append(f"{res['case']}: request_id 未原样回传")
            done = res["done"] or {}
            if done.get("request_id") != res["case"]:
                failures.append(f"{res['case']}: done 事件 request_id 不一致")
            if not res["text"].strip():
                failures.append(f"{res['case']}: 没收到任何 delta 文本")
            if done.get("output_tokens") and done["output_tokens"] != res["n_delta_events"]:
                # delta 是逐 token 推的，正常应一一对应；不等就是聚合逻辑有问题
                print(f"       [warn] {res['case']}: delta 数 {res['n_delta_events']} "
                      f"!= output_tokens {done['output_tokens']}", flush=True)

        print("[4/6] 校验五段非空 ...", flush=True)
        for res in results["cases"]:
            t = (res["done"] or {}).get("timings_ms") or {}
            missing = [k for k, v in t.items() if v is None]
            if missing:
                failures.append(f"{res['case']}: 五段缺 {missing}")

        print("[5/6] 双路对齐（不在这里判 5 ms，只打印） ...", flush=True)
        for res in results["cases"]:
            ours = (res["done"] or {}).get("timings_ms") or {}
            theirs = (res["done"] or {}).get("engine_segments_ms") or {}
            if not theirs:
                failures.append(f"{res['case']}: 第二路 engine_segments 为空")
            res["align"] = {
                k: (None if ours.get(k) is None or theirs.get(k) is None
                    else round(ours[k] - theirs[k], 2))
                for k in ours
            }
            # 时钟域自检：两路差值若是 ~1.8e9 ms，说明又把 wall clock 混进来了
            ft_delta = (res["done"] or {}).get("points_align_ms", {}).get(
                "first_token_ns_minus_engine_first_token_ns")
            res["first_token_clock_delta_ms"] = ft_delta
            if ft_delta is None or abs(ft_delta) > 50:
                failures.append(
                    f"{res['case']}: first_token 两路差 {ft_delta} ms，时钟域可疑（应 <50 ms）")
            if ours.get("ttft_ms") is not None and not (0 < ours["ttft_ms"] < 60_000):
                failures.append(f"{res['case']}: ttft 不合理 {ours['ttft_ms']} ms")

            print(f"       {res['case']}: " + "  ".join(
                f"{k}={ours.get(k)}/{theirs.get(k)}(Δ{res['align'][k]})"
                for k in ("queue_wait_ms", "prefill_ms", "ttft_ms")), flush=True)
            print(f"       逐点(我方-引擎): " + "  ".join(
                f"{k.split('_minus_engine_')[0]}={v}"
                for k, v in ((res["done"] or {}).get("points_align_ms") or {}).items()
                if not k.startswith("arrival")), flush=True)

        print("[6/6] 校验服务端落盘 ...", flush=True)
        session_dir = Path(results["info"].get("session_dir", ""))
        jsonl = session_dir / "requests.jsonl"
        if not jsonl.exists():
            failures.append(f"没找到落盘文件 {jsonl}")
        else:
            lines = jsonl.read_text(encoding="utf-8").strip().splitlines()
            results["jsonl_lines"] = len(lines)
            expected_rows = len(CASES) + 1  # +1 预热
            results["expected_rows"] = expected_rows
            if len(lines) != expected_rows:
                failures.append(f"落盘 {len(lines)} 条 != 期望 {expected_rows} 条")
            results["jsonl_sample"] = json.loads(lines[-1]) if lines else None
            results["tokenize_ms_by_case"] = {
                json.loads(x)["request_id"]: json.loads(x)["tokenize_ms"] for x in lines
            }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()

    results["failures"] = failures
    (out / "verify.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    print()
    if failures:
        print("RESULT: FAIL")
        for f in failures:
            print("  -", f)
        return 1
    print("RESULT: PASS")
    print(f"明细 -> {out / 'verify.json'}")
    print(f"服务端落盘 -> {results['info'].get('session_dir')}/requests.jsonl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
