"""S3 交付物 5 的 GPU 侧：**一个 batch 的提交在 GPU 上是不是一次连续的 prefill**。

为什么不直接采服务进程（三条路都试过，2026-12-09）：
  - `--cuda-trace-scope=system-wide`：WSL 非 root、paranoid=2，`nsys status --environment`
    直接报 "CPU Profiling Environment (system-wide): Fail"，采不到任何 CUDA 活动；
  - 默认 `process-tree`：vLLM V1 的 EngineCore 是 spawn 出来的子进程，报告里只剩
    53 条 RUNTIME、0 条 KERNEL——CUPTI 注入没跟进去；
  - `VLLM_ENABLE_V1_MULTIPROCESSING=0`：只对离线 LLM 生效，AsyncLLM 仍起 EngineCore；
  - `nsys profile --attach-pid`：2026.1.3 没有这个选项。
所以 GPU 侧证据用**离线单进程**采（S0 已证明这条路能拿到 kernel），链条是：
    服务侧 ledger.submit == 引擎同一 step      —— S2 已证（1,203 批 scheduled_ts 逐位相等）
    引擎同一 step == GPU 一次连续 prefill 爆发  —— 本脚本证
两条合起来才敢说"批次记录与 GPU 时间线对齐"，报告里必须这么写，不能只说后半句。

**这不是一次实验 run**：离线路径没有 HTTP/SSE，绝对延迟不可与主矩阵比；只产对齐证据。

跑法（WSL 内，仓库根）：
  PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_gpu_step_align.py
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
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

NSYS = "nsys"
OUT = REPO / "artifacts/gpu_timeline"


def run_batches(args) -> int:
    """在 nsys 之下：同一批 N 条同时提交（= barrier 语义），记我方窗口与引擎时间点。"""
    from vllm import LLM, SamplingParams

    from p1.service.config import ServiceConfig

    cfg = ServiceConfig.load(args.config)
    llm = LLM(**cfg.engine_kwargs())
    tok = llm.get_tokenizer()

    short = ("A GPU inference service batches requests to raise utilization. " * 6)
    long = ("Latency decomposes into queue wait, prefill and decode. " * 30)
    s_ids, l_ids = tok.encode(short), tok.encode(long)

    sp_warm = SamplingParams(temperature=0, max_tokens=8, seed=0)
    sp = SamplingParams(temperature=0, max_tokens=args.max_tokens, seed=0)
    llm.generate([s_ids], sp_warm)          # 预热（不采）
    import torch

    torch.cuda.synchronize()

    recs = []
    for b in range(args.batches):
        ids = [l_ids, s_ids, s_ids][: args.n_seqs]
        torch.cuda.synchronize()
        # NVTX 区间：让 nsys 自己给这一批盖时间戳，与 kernel 同一时间基准。
        # 靠"kernel 间隔猜批边界"试过，不收敛（残差 4.2 s）。
        torch.cuda.nvtx.range_push(f"batch{b}")
        t0 = time.perf_counter_ns()
        outs = llm.generate(ids, sp, use_tqdm=False)
        torch.cuda.synchronize()
        t1 = time.perf_counter_ns()
        torch.cuda.nvtx.range_pop()
        m = outs[0].metrics
        recs.append({
            "batch": b, "n_seqs": len(ids),
            "prompt_tokens": sum(len(i) for i in ids),
            "our_window_ns": t1 - t0,
            "scheduled_ts": None if m is None else m.scheduled_ts,
            "first_token_ts": None if m is None else m.first_token_ts,
            "last_token_ts": None if m is None else m.last_token_ts,
        })
        print(f"  batch{b} n={len(ids)} window={(t1-t0)/1e6:.1f} ms", flush=True)

    (OUT / "batches.json").write_text(
        json.dumps(recs, indent=2, ensure_ascii=False), encoding="utf-8")
    print("BATCHES_JSON " + json.dumps(recs[:1], ensure_ascii=False), flush=True)
    return 0


def profile(args) -> int:
    prefix = OUT / "s3_step_prefill"
    OUT.mkdir(parents=True, exist_ok=True)
    cmd = [
        NSYS, "profile", "--trace=cuda,nvtx",
        "--sample=none", "--cpuctxsw=none", "--cuda-memory-usage=false",
        # node 级：prefill 是 eager 的，node 才能看到一条条 kernel；
        # decode 走 CUDA graph，node 会把每步展开——所以 max_tokens 取小值控制体量
        "--cuda-graph-trace=node",
        "--force-overwrite=true", "-o", str(prefix),
        sys.executable, str(Path(__file__).resolve()),
        "--mode", "run", "--config", args.config,
        "--batches", str(args.batches), "--n-seqs", str(args.n_seqs),
        "--max-tokens", str(args.max_tokens),
    ]
    env = {**os.environ, "PYTHONPATH": str(REPO / "src"),
           "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_XET": "1"}
    t = time.perf_counter()
    p = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True, timeout=1800)
    print(f"[nsys] {time.perf_counter()-t:.0f}s rc={p.returncode}", flush=True)
    if p.returncode != 0:
        print(p.stderr[-2000:], flush=True)
        return 1
    return 0


def analyse(args) -> int:
    """用 NVTX 区间做对齐：区间与 kernel 同在 nsys 时间基准，不需要猜时钟原点。

    对每一批比较三个量（都是时长，跨时间基准也成立）：
        nvtx_span   我方 range_push..pop 的墙钟长度（含 CPU 同步）
        gpu_span    区间内所有 kernel 的 [最早 start, 最晚 end]
        engine_span 引擎 scheduled_ts -> last_token_ts
    """
    import sqlite3

    from s3_gpu_timeline import kernels_from_report

    kernels, src = kernels_from_report(OUT / "s3_step_prefill")
    recs = {r["batch"]: r for r in json.loads((OUT / "batches.json").read_text(encoding="utf-8"))}

    db = Path(src)
    con = sqlite3.connect(db)
    try:
        names = dict(con.execute("SELECT id, value FROM StringIds").fetchall())
        # 标签在 `text` 列（`textId` 为 NULL 时不要用它——第一版就是这么取空的）
        nv = con.execute("SELECT start, end, text, textId FROM NVTX_EVENTS "
                         "WHERE end IS NOT NULL ORDER BY start").fetchall()
    finally:
        con.close()

    ranges = []
    for st, en, txt, tid in nv:
        label = txt or (names.get(tid, "") if isinstance(tid, int) else "")
        if label and label.startswith("batch"):
            ranges.append((label, int(st), int(en)))
    if not ranges:
        print(json.dumps({"error": "报告里没有 batch* 的 NVTX 区间"}, ensure_ascii=False))
        return 1

    ks = sorted(kernels)
    rows = []
    for label, st, en in ranges:
        idx = int(label[5:])
        inside = [(s, e) for s, e, _ in ks if st <= s <= en]
        r = recs.get(idx, {})
        row = {"batch": idx, "nvtx_span_ms": round((en - st) / 1e6, 3),
               "n_kernels": len(inside)}
        if inside:
            gs, ge = min(s for s, _ in inside), max(e for _, e in inside)
            row["gpu_span_ms"] = round((ge - gs) / 1e6, 3)
            row["gpu_start_lag_ms"] = round((gs - st) / 1e6, 3)
            row["gpu_end_lag_ms"] = round((en - ge) / 1e6, 3)
        if r.get("scheduled_ts") and r.get("last_token_ts"):
            row["engine_span_ms"] = round(
                (r["last_token_ts"] - r["scheduled_ts"]) * 1000, 3)
            row["n_seqs"] = r["n_seqs"]
        rows.append(row)

    ok = [r for r in rows if "gpu_span_ms" in r]
    if not ok:
        print(json.dumps({"error": "NVTX 区间内没有 kernel"}, ensure_ascii=False))
        return 1
    # GPU 忙窗应略短于我方区间（区间含 CPU 同步与 launch 开销），且覆盖区间的绝大部分
    cover = min(r["gpu_span_ms"] / r["nvtx_span_ms"] for r in ok)
    worst_lag = max(r["gpu_start_lag_ms"] for r in ok)
    out = {"source": src, "kernels_total": len(kernels), "n_ranges": len(ranges),
           "batches": rows, "min_gpu_over_nvtx": round(cover, 3),
           "max_gpu_start_lag_ms": worst_lag}
    (OUT / "step_align.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"RESULT: GPU 窗口 / 我方窗口 最小覆盖 {cover:.1%}；"
          f"kernel 起跑相对区间起点最大 {worst_lag:.1f} ms")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["all", "run"], default="all")
    ap.add_argument("--config", default=str(REPO / "conf/service/pinned-kv.yaml"))
    ap.add_argument("--batches", type=int, default=6)
    ap.add_argument("--n-seqs", type=int, default=3)
    ap.add_argument("--max-tokens", type=int, default=8)
    args = ap.parse_args()
    if args.mode == "run":
        return run_batches(args)
    return profile(args) or analyse(args)


if __name__ == "__main__":
    sys.exit(main())
