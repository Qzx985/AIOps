"""S0 第 9 步：三档到达率标定（最小 open-loop）。

做法：服务只起一次，按由低到高的到达率逐档跑固定时长窗口，档间冷却让队列排空。
每档记录 P95 TTFT / queue_wait（我方与引擎两侧）/ client_lag / 成功率，
然后按引擎侧排队程度定出 low / mid / high 三档（high 必须明显排队）。

为什么要引擎侧 queue_wait：我方准入队列在 S0 是直通的（queue_wait ≈ 0.05 ms），
真正的排队发生在引擎调度器里（scheduled_ts - queued_ts）。判"已排队"只能看后者。

用法（WSL 内，仓库根）：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s0_calibrate_arrival.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.loadgen.minimal import OpenLoopGen  # noqa: E402


def build_prompt_pool(tok, n: int, target_tokens: int) -> list[str]:
    """预 tokenize 的短 prompt 池：每条前缀不同，长度一致，避免任何共享前缀效应。"""
    unit = "The scheduler batches incoming requests to raise GPU utilization. "
    n_unit = max(1, len(tok.encode(unit)))
    reps = target_tokens // n_unit + 2
    pool = []
    for i in range(n):
        ids = tok.encode(f"[p{i:02d}] " + unit * reps)[:target_tokens]
        pool.append(tok.decode(ids))
    return pool


def pick_levels(levels: list[dict]) -> tuple[dict, dict, dict]:
    """把逐档结果分成 low / mid / high。

    low    最低档：轻载基线
    mid    排队出现前的最高档：接近容量但仍未排队，是健康的最高工作点
    high   首个 TTFT p95 相对 mid 放大 >=1.5 倍且引擎排队 p95 > 50 ms 的档：明确过载

    不用"qW 落在 10~50 ms"挑 mid：这个系统的拐点很陡
    （3.5 rps 队列 0.01 ms -> 3.75 rps 77.7 ms），中间态根本不存在。
    """
    q = lambda l: l["engine_queue_wait_ms"]["p95"] or 0.0  # noqa: E731
    clean = [l for l in levels if q(l) < 10]
    low = levels[0]["rate_rps"] if levels else None
    mid = clean[-1]["rate_rps"] if clean else None
    mid_p95 = next((l["ttft_ms"]["p95"] for l in levels if l["rate_rps"] == mid), None)

    high = None
    for l in levels:
        ttft = l["ttft_ms"]["p95"] or 0
        if q(l) > 50 and mid_p95 and ttft >= 1.5 * mid_p95:
            high = l["rate_rps"]
            break

    first_queued = next((l["rate_rps"] for l in levels if q(l) > 50), None)
    capacity = {
        "first_queued_rps": first_queued,
        "clean_max_rps": mid,
        "note": "clean_max 到 first_queued 之间是容量拐点区间",
    }
    rule = {
        "low": "最低档（轻载基线）",
        "mid": "引擎排队 p95 < 10 ms 的最高档（接近容量，健康上限）",
        "high": "引擎排队 p95 > 50 ms 且 TTFT p95 >= 1.5x mid 的最低档（明确过载）",
    }
    return {"low": low, "mid": mid, "high": high}, rule, capacity


def derive(levels: list[dict]) -> dict:
    """从逐档结果推出分档、容量拐点区间、SLO 基线。

    单独抽出来，是为了能在不重跑负载的情况下用同一套规则重算
    （`--from-json`）：改规则时不该重新制造一批测量数据。
    """
    pick, rule, capacity = pick_levels(levels)
    midlevel = next((l for l in levels if l["rate_rps"] == pick["mid"]), None)
    baseline = None if not midlevel else {
        "rate_rps": midlevel["rate_rps"],
        "n": midlevel["ttft_ms"]["n"],
        "ttft_p50_ms": midlevel["ttft_ms"]["p50"],
        "ttft_p95_ms": midlevel["ttft_ms"]["p95"],
        "ttft_p99_ms": midlevel["ttft_ms"]["p99"],
        "prefill_p95_ms": midlevel["prefill_ms"]["p95"],
        "client_lag_p99_ms": midlevel["client_lag_ms"]["p99"],
    }
    slo = None
    if baseline:
        raw = baseline["ttft_p95_ms"] * 1.2
        slo = {
            "short_p95_ttft_ms": int(-(-raw // 10) * 10),
            "rule": "mid 档 P95 TTFT × 1.2，向上取整到 10 ms",
            "would_breach_at_rps": [l["rate_rps"] for l in levels
                                    if (l["ttft_ms"]["p95"] or 0) > raw],
        }
    return {"pick": pick, "pick_rule": rule, "capacity": capacity,
            "baseline": baseline, "slo_suggest": slo}


def wait_ready(base: str, timeout_s: float = 300.0) -> float:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        try:
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as r:
                if json.loads(r.read()).get("ready"):
                    return time.perf_counter() - t0
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(1.0)
    raise RuntimeError(f"服务 {timeout_s}s 内未 ready")


async def main_async(args) -> int:
    out = (REPO / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    base = f"http://127.0.0.1:{args.port}"

    if args.from_json:
        src = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        src.update(derive(src["levels"]))
        src["recomputed_from"] = args.from_json
        (out / "calibration.json").write_text(
            json.dumps(src, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({k: src[k] for k in
                          ("pick", "capacity", "baseline", "slo_suggest")},
                         indent=2, ensure_ascii=False))
        print(f"\n写入 {out}/calibration.json")
        return 0 if src["pick"]["high"] is not None else 1

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src")
    env["P1_CONFIG"] = str(REPO / args.config)
    cmd = [str(Path.home() / ".venvs/p1/bin/python"), "-m", "uvicorn",
           "p1.service.app:app", "--host", "127.0.0.1", "--port", str(args.port),
           "--log-level", "warning"]
    log_path = out / "service.log"
    print("[1/5] 起服务 ...", flush=True)
    with open(log_path, "w") as lf:
        proc = subprocess.Popen(cmd, cwd=REPO, env=env, stdout=lf, stderr=subprocess.STDOUT)

    results = {"config": args.config, "levels": [], "rates": []}
    try:
        ready_s = wait_ready(base)
        results["ready_seconds"] = round(ready_s, 1)
        print(f"      ready {ready_s:.1f}s", flush=True)
        with urllib.request.urlopen(f"{base}/info", timeout=30) as r:
            results["info"] = json.loads(r.read())

        # prompt 池在本地预 tokenize（AGENT.md C：不许把 CPU tokenizer 成本混进到达率实验）
        from transformers import AutoTokenizer

        tok = AutoTokenizer.from_pretrained(results["info"]["model"])
        pool = build_prompt_pool(tok, args.pool_size, args.short_tokens)
        results["prompt_pool"] = {
            "n": len(pool),
            "tokens": [len(tok.encode(p)) for p in pool[:3]],
        }
        print(f"[2/5] prompt 池 {len(pool)} 条，每条 {results['prompt_pool']['tokens'][0]} tok",
              flush=True)

        # 预热（ADR D-10：首请求有一次性开销，不进任何统计）
        import httpx

        async with httpx.AsyncClient(timeout=120) as c:
            warm = OpenLoopGen(base, rate=1.0, duration_s=1.5, seed=0, prompt_pool=pool[:1],
                               max_tokens=8, tag="warm")
            await warm.run()
            print(f"      预热 {len(warm.records)} 条", flush=True)

        print("[3/5] 逐档压测 ...", flush=True)
        for rate in args.rates:
            g = OpenLoopGen(base, rate=rate, duration_s=args.duration, seed=args.seed,
                            prompt_pool=pool, max_tokens=args.max_tokens, tag="cal")
            t0 = time.perf_counter()
            await g.run()
            wall = time.perf_counter() - t0
            s = g.summary()
            s["wall_seconds"] = round(wall, 1)
            results["levels"].append(s)
            g.dump(out)
            print(f"      rate={rate:>4} rps  n={s['submitted']:>4} ok={s['success']:>4} "
                  f"succ={s['success_rate']}  ttft_p95={s['ttft_ms']['p95']} ms  "
                  f"engine_qw_p95={s['engine_queue_wait_ms']['p95']} ms  "
                  f"lag_p99={s['client_lag_ms']['p99']} ms", flush=True)
            await asyncio.sleep(args.cooldown)

        print("[4/5] 定档 ...", flush=True)
        results.update(derive(results["levels"]))
        pick = results["pick"]
        if pick["high"] is None:
            print("      [WARN] 没有任何档出现排队，到达率上限不够，需要加大 rates", flush=True)
        print(f"      low={pick['low']} mid={pick['mid']} high={pick['high']}  "
              f"拐点区间={results['capacity']['clean_max_rps']}~"
              f"{results['capacity']['first_queued_rps']} rps", flush=True)
        print(f"[5/5] 基线 {json.dumps(results['baseline'], ensure_ascii=False)}", flush=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=25)
        except subprocess.TimeoutExpired:
            proc.kill()

    (out / "calibration.json").write_text(
        json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n写入 {out}/calibration.json")

    ok = results.get("pick", {}).get("high") is not None
    print("RESULT:", "PASS（三档齐备，high 档已排队）" if ok else "FAIL（high 档未出现排队）")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="conf/service/default.yaml")
    ap.add_argument("--port", type=int, default=8125)
    ap.add_argument("--out", default="artifacts/logs/s0_calibration")
    ap.add_argument("--rates", default="0.5,1,2,3,3.5,3.75,4")
    ap.add_argument("--duration", type=float, default=20.0)
    ap.add_argument("--cooldown", type=float, default=5.0)
    ap.add_argument("--seed", type=int, default=101)
    ap.add_argument("--short-tokens", type=int, default=200)
    ap.add_argument("--max-tokens", type=int, default=64)
    ap.add_argument("--pool-size", type=int, default=8)
    ap.add_argument("--from-json", default=None,
                    help="不重跑负载，用现有 calibration.json 按当前规则重算分档")
    args = ap.parse_args()
    args.rates = [float(x) for x in args.rates.split(",") if x.strip()]
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
