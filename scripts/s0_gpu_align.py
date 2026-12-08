"""S0 第 7 步：把 CPU 侧打的段与 GPU 实际执行对齐（G0 的 <5 ms 判定）。

思路：nsys 抓内核时间线，用 CUDA Profiler API（`cudaProfilerStart/Stop`）把采集窗口
卡死在一条请求上，于是该窗口内出现的所有 kernel 就属于这条请求。然后比较三个量：

    our_window     我方 perf_counter 包的墙钟窗口（对应 processing_start -> finish）
    engine_window  引擎内部 scheduled_ts -> last_token_ts
    gpu_span       该窗口内所有 kernel 的 [最早 start, 最晚 start+duration]

两条 case：
    prefill_only   max_tokens=1  -> 只有 prefill（+1 步 decode），检验 prefill 段
    decode64       max_tokens=64 -> prefill + 64 步 decode，检验 prefill+decode 合计

为什么用离线 LLM 而不是起服务：Profiler API 必须在被采集的进程内调用，服务是另一个进程，
客户端调不到。这里的引擎配置从 conf/service/default.yaml 读，与服务的引擎一致；
服务路径本身的计时一致性已由 s0_verify_service.py 的双路（我方 vs RequestStateStats）验证过。

用法（WSL 内，仓库根）：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s0_gpu_align.py
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NSYS = "nsys"


# ---------------------------------------------------------------- 被测端
def run_case(args) -> int:
    """在 nsys 之下执行：只做一条请求，窗口用 Profiler API 卡死。"""
    from vllm import LLM, SamplingParams

    from p1.service.config import ServiceConfig

    cfg = ServiceConfig.load(args.config)
    llm = LLM(**cfg.engine_kwargs())
    tok = llm.get_tokenizer()

    base = (
        "A GPU inference service batches requests to raise utilization. "
        "Latency decomposes into queue wait, prefill and decode. " * 6
    )
    ids = tok.encode(base)
    sp_warm = SamplingParams(temperature=0, max_tokens=8, seed=0)
    sp_case = SamplingParams(temperature=0, max_tokens=args.max_tokens, seed=0)

    # 预热（不采）：首请求有一次性开销，见 ADR D-10
    llm.generate(ids, sp_warm)
    import torch

    torch.cuda.synchronize()

    torch.cuda.profiler.start()
    t0 = time.perf_counter_ns()
    out = llm.generate(ids, sp_case)
    torch.cuda.synchronize()
    t1 = time.perf_counter_ns()
    torch.cuda.profiler.stop()

    o = out[0]
    m = o.metrics
    rec = {
        "case": args.case,
        "max_tokens": args.max_tokens,
        "prompt_tokens": len(ids),
        "output_tokens": len(o.outputs[0].token_ids),
        "our_window_ns": t1 - t0,
        "engine": None if m is None else {
            "scheduled_ts": m.scheduled_ts,
            "first_token_ts": m.first_token_ts,
            "last_token_ts": m.last_token_ts,
            "prefill_ms": round((m.first_token_ts - m.scheduled_ts) * 1000, 3),
            "total_ms": round((m.last_token_ts - m.scheduled_ts) * 1000, 3),
            "decode_ms": round((m.last_token_ts - m.first_token_ts) * 1000, 3),
        },
    }
    Path(args.out_dir).mkdir(parents=True, exist_ok=True)
    (Path(args.out_dir) / f"{args.case}.json").write_text(
        json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print("CASE_JSON " + json.dumps(rec, ensure_ascii=False), flush=True)
    return 0


# ---------------------------------------------------------------- 采集与解析
def profile_case(case: str, args, out_dir: Path) -> dict:
    prefix = out_dir / f"nsys_{case}"
    cmd = [
        NSYS, "profile",
        "--trace=cuda",
        "--sample=none", "--cpuctxsw=none", "--cuda-memory-usage=false",
        # vLLM 的 decode 走 CUDA graph，不加 node 级追踪只会看到一次"graph launch"，
        # 拿不到 kernel 级时间线，span 会把整段 decode 压成一条记录
        "--cuda-graph-trace=node",
        "--capture-range=cudaProfilerApi",
        "--capture-range-end=stop",
        "--force-overwrite=true",
        "-o", str(prefix),
        sys.executable, str(Path(__file__).resolve()),
        "--mode", "run", "--case", case,
        "--config", args.config,
        "--max-tokens", str(args.max_tokens if case == "decode64" else 1),
        "--out-dir", str(out_dir),
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src")
    env.setdefault("HF_HUB_OFFLINE", "1")
    env.setdefault("HF_HUB_DISABLE_XET", "1")
    t = time.perf_counter()
    proc = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True, timeout=1200)
    dur = time.perf_counter() - t
    return {
        "case": case,
        "profile_seconds": round(dur, 1),
        "returncode": proc.returncode,
        "stdout_tail": proc.stdout[-1500:],
        "stderr_tail": proc.stderr[-2500:],
        "prefix": str(prefix),
    }


def gpu_span_from_report(prefix: Path) -> dict:
    """从 nsys 导出的 sqlite 里算 kernel 忙窗口。

    不用 `nsys stats --format csv`：它会先把 "Generating SQLite file ..." 这类进度行
    打到 stdout，混进 CSV 后 DictReader 会把进度行当表头（第一版就是这么错的 100%）。
    sqlite 里 CUPTI_ACTIVITY_KIND_KERNEL 有 start/end，直接查最稳。
    """
    import sqlite3

    rep = Path(str(prefix) + ".nsys-rep")
    if not rep.exists():
        return {"error": f"报告不存在: {rep}"}

    def has_kernels(path: Path) -> bool:
        if not path.exists() or path.stat().st_size == 0:
            return False
        try:
            con = sqlite3.connect(path)
            con.execute("SELECT count(*) FROM CUPTI_ACTIVITY_KIND_KERNEL").fetchone()
            con.close()
            return True
        except sqlite3.Error:
            return False

    # nsys 的落盘命名不统一：stats 写 <prefix>.sqlite，export 有时写成无扩展名的 <prefix>。
    # 而且它一旦看到同名 0 字节 db 就不覆盖，所以先清理再让 stats 生成。
    candidates = [Path(str(prefix) + ".sqlite"), Path(str(prefix))]
    db = next((c for c in candidates if has_kernels(c)), None)
    if db is None:
        for c in candidates:
            if c.exists() and c.stat().st_size == 0:
                c.unlink()
        p = subprocess.run(
            [NSYS, "stats", "--report", "cuda_gpu_trace", "--format", "csv", str(rep)],
            capture_output=True, text=True, timeout=900,
        )
        db = next((c for c in candidates if has_kernels(c)), None)
        if db is None:
            return {"error": "拿不到含 kernel 的 sqlite",
                    "stats_stderr": p.stderr[-300:]}

    con = sqlite3.connect(db)
    try:
        rows = con.execute(
            "SELECT start, end, demangledName FROM CUPTI_ACTIVITY_KIND_KERNEL"
        ).fetchall()
        if not rows:
            return {"error": "报告里没有 kernel 记录"}
        names = dict(con.execute("SELECT id, value FROM StringIds").fetchall())
    finally:
        con.close()

    starts = [r[0] for r in rows]
    ends = [r[1] for r in rows]
    lo, hi = min(starts), max(ends)
    busy = sum(e - s for s, e in zip(starts, ends))

    import collections

    per_kernel = collections.Counter()
    dur_by_name = collections.Counter()
    for s, e, nid in rows:
        nm = names.get(nid, "?")
        per_kernel[nm] += 1
        dur_by_name[nm] += e - s

    return {
        "n_kernels": len(rows),
        "gpu_span_ns": hi - lo,
        "gpu_busy_ns": busy,
        "gpu_idle_ratio": round(1 - busy / (hi - lo), 3) if hi > lo else None,
        "top_kernels_by_duration": [
            {"name": n[:80], "count": per_kernel[n], "total_ms": round(d / 1e6, 3)}
            for n, d in dur_by_name.most_common(5)
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["all", "run"], default="all")
    ap.add_argument("--case", default="prefill_only")
    ap.add_argument("--config", default=str(REPO / "conf/service/default.yaml"))
    ap.add_argument("--max-tokens", type=int, default=64)
    ap.add_argument("--out", default="artifacts/logs/s0_gpu_align")
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args()

    if args.mode == "run":
        args.out_dir = args.out_dir or str(REPO / args.out)
        return run_case(args)

    out_dir = (REPO / args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []

    for case in ("prefill_only", "decode64"):
        print(f"\n=== {case} ===", flush=True)
        prof = profile_case(case, args, out_dir)
        print(f"  profile {prof['profile_seconds']}s rc={prof['returncode']}", flush=True)
        case_json = out_dir / f"{case}.json"
        rec = json.loads(case_json.read_text(encoding="utf-8")) if case_json.exists() else {}
        span = gpu_span_from_report(Path(prof["prefix"]))

        ours_ms = rec.get("our_window_ns", 0) / 1e6
        eng = rec.get("engine") or {}
        row = {
            "case": case,
            "our_window_ms": round(ours_ms, 3),
            "engine_total_ms": eng.get("total_ms"),
            "engine_prefill_ms": eng.get("prefill_ms"),
            "engine_decode_ms": eng.get("decode_ms"),
            "gpu": span,
            "output_tokens": rec.get("output_tokens"),
            "profile_seconds": prof["profile_seconds"],
            "stderr_tail": prof["stderr_tail"] if prof["returncode"] != 0 else None,
        }
        if "gpu_span_ns" in span:
            gpu_ms = span["gpu_span_ns"] / 1e6
            row["gpu_span_ms"] = round(gpu_ms, 3)
            row["delta_gpu_minus_our_ms"] = round(gpu_ms - ours_ms, 3)
            if eng.get("total_ms") is not None:
                row["delta_gpu_minus_engine_ms"] = round(gpu_ms - eng["total_ms"], 3)
        results.append(row)
        print(json.dumps({k: row.get(k) for k in
                          ("case", "our_window_ms", "engine_total_ms", "gpu_span_ms",
                           "delta_gpu_minus_our_ms", "delta_gpu_minus_engine_ms")},
                         ensure_ascii=False), flush=True)

    (out_dir / "align.json").write_text(
        json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\n写入 {out_dir}/align.json")

    bad = [r for r in results if "gpu_span_ms" not in r]
    if bad:
        print("RESULT: FAIL（有 case 没拿到 GPU 数据）")
        return 1
    worst = max(abs(r.get("delta_gpu_minus_our_ms") or 0) for r in results)
    print(f"RESULT: 最大 |GPU - 我方| = {worst:.3f} ms "
          f"-> {'PASS (<5 ms)' if worst < 5 else 'FAIL (>=5 ms)'}")
    return 0 if worst < 5 else 1


if __name__ == "__main__":
    sys.exit(main())
