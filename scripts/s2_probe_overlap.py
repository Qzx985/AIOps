"""S2 探针 2：有请求在飞时提交新批，边界还保得住吗？

背景：探针 1 证明「空引擎 + pause 屏障」能做到 39/39 单 step。但严格串行派发
（一批跑完才交下一批）实测 TTFT ≈ 批周期/2 + prefill ≈ 1.1 s 起，SLO 250 ms
结构性不可达；而把 max_wait 设小又会把批大小压到 λW，吞吐塌到 0.7 rps。
所以第 2 步要改成「自由槽位派发」：只要 max_num_seqs − 在飞数 ≥ 批内条数就提交。

改之前必须先回答三件事，这就是本探针：
  1) 有请求在 decode 时提交的新批，`scheduled_ts` 还落在同一个 step 吗？
     （pause 冻的是全引擎，理论上仍是原子的；但要实测，不靠推理）
  2) pause/resume 在有在飞请求时贵多少？（PAUSED_ALL 会把在飞请求的 decode 一起冻住）
  3) 新批的 prefill 会不会与在飞请求的 decode 混在同一个 step 里？
     判据：在飞请求的输出时刻若落进新批的 [scheduled_ts, first_token_ts] 窗口，
     说明那一窗里引擎同时在产 decode token —— 混了。混了不是"错"，
     但 prefill 段就不再是纯净测量，必须如实报。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_probe_overlap.py
产物：artifacts/logs/s2/probe_overlap_<时间戳>.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from vllm.sampling_params import SamplingParams

from p1.loadgen.open import PromptPool, load_tokenizer
from p1.metrics import timing
from p1.service.config import REPO_ROOT, ServiceConfig
from p1.service.engine import EngineService

SPREAD_TOL_MS = 2.0
SUBMIT_TOL_MS = 5.0


def now_ns() -> int:
    return time.perf_counter_ns()


async def read_holder(rid: str, collector: Any, sink: list[dict[str, Any]]) -> None:
    """读一条"在飞"请求，把每个输出的到达时刻记下来（用于判 prefill 是否与 decode 混）。"""
    while True:
        out = await collector.get()
        sink.append({"rid": rid, "ts_ns": now_ns(), "finished": bool(out.finished)})
        if out.finished:
            return


async def trial(
    svc: EngineService,
    *,
    holders_n: int,
    new_n: int,
    holder_tokens: int,
    new_tokens: int,
    tag: str,
    settle_ms: int = 500,
) -> dict[str, Any]:
    """先放 holders_n 条长 decode 占住槽位，再提交 new_n 条新请求。"""
    engine = svc.engine

    holder_ids = [f"ov-{tag}-h{i}" for i in range(holders_n)]
    new_ids = [f"ov-{tag}-n{i}" for i in range(new_n)]
    holder_text = ("The quick brown fox jumps over the lazy dog. " * 12).strip()
    h_prompt, _ = svc.tokenize(holder_text)
    new_text = ("Batch scheduling determines which requests share a prefill step. " * 10).strip()
    n_prompt, _ = svc.tokenize(new_text)

    holder_events: list[dict[str, Any]] = []
    holders = await asyncio.gather(*[
        engine.add_request(rid, h_prompt,
                           SamplingParams(temperature=0.0, max_tokens=holder_tokens,
                                          seed=svc.cfg.seed),
                           prompt_text=holder_text)
        for rid in holder_ids
    ])
    htasks = [asyncio.create_task(read_holder(rid, c, holder_events))
              for rid, c in zip(holder_ids, holders)]

    # 让 holders 真正进入 decode（收到第一个 token 之后才算"在飞"）
    await asyncio.sleep(settle_ms / 1000)

    class _R:
        pass

    recs = []
    for rid in new_ids:
        r = _R()
        r.request_id = rid
        r.prompt_ids = n_prompt
        r.prompt_text = new_text
        r.max_tokens = new_tokens
        r.temperature = 0.0
        recs.append(r)

    t_submit = now_ns()
    collectors, submit_ns, detail = await svc.add_batch(recs)
    t_added = now_ns()

    results = []
    for c in collectors:
        while True:
            out = await c.get()
            if out.finished:
                results.append(asdict(out.metrics) if out.metrics else {})
                break

    sched = [int(round(m["scheduled_ts"] * timing.NS_PER_S)) for m in results if m.get("scheduled_ts")]
    firsts = [int(round(m["first_token_ts"] * timing.NS_PER_S)) for m in results if m.get("first_token_ts")]
    groups: dict[int, int] = {}
    for s in sched:
        groups[s] = groups.get(s, 0) + 1

    # 等 holders 跑完（它们比新批长），好把事件收全
    await asyncio.gather(*htasks, return_exceptions=True)

    lo, hi = (min(sched), max(firsts)) if sched and firsts else (0, 0)
    overlap = [e for e in holder_events if lo <= e["ts_ns"] <= hi and not e["finished"]]
    prefill_ms = [round((f - s) / timing.NS_PER_MS, 3) for s, f in zip(sorted(sched), sorted(firsts))]

    return {
        "tag": tag,
        "holders_n": holders_n,
        "new_n": new_n,
        "total_seqs": holders_n + new_n,
        "unique_steps": len(groups),
        "step_sizes": sorted(groups.values(), reverse=True),
        "spread_ms": round((max(sched) - min(sched)) / timing.NS_PER_MS, 3) if sched else None,
        "submit_delta_ms": round((min(sched) - submit_ns) / timing.NS_PER_MS, 3) if sched else None,
        "barrier": detail,
        "add_batch_ms": round((t_added - t_submit) / timing.NS_PER_MS, 3),
        "new_batch_prefill_ms": prefill_ms,
        "holder_outputs_in_prefill_window": len(overlap),
        "holder_outputs_total": len(holder_events),
        "mixed_prefill_decode": len(overlap) > 0,
        "ok": (len(groups) == 1
               and (max(sched) - min(sched)) / timing.NS_PER_MS < SPREAD_TOL_MS
               and abs(min(sched) - submit_ns) / timing.NS_PER_MS < SUBMIT_TOL_MS) if sched else False,
    }


async def main_async(args: argparse.Namespace) -> int:
    cfg = ServiceConfig.load(args.config)
    tok = load_tokenizer(cfg.model)
    pool = PromptPool.build(tok, tokenizer_id=cfg.model, short_targets=(200,), long_targets=(1000,))
    print(f"[pool] short={pool.short[0].tokens} tok", flush=True)

    svc = await EngineService.create(cfg)
    info = svc.info()
    kv = info.get("kv_cache", {})
    print(f"[engine] ready, kv_cache={kv.get('kv_cache_tokens')} tokens, "
          f"max_num_seqs={info['engine']['max_num_seqs']}", flush=True)

    trials: list[dict[str, Any]] = []
    try:
        # 暖一批（首次大 batch 会触发新 shape 的 CUDA graph 捕获）
        warm_text = ("warm up the engine with a full batch before measuring. " * 10).strip()
        w_ids, _ = svc.tokenize(warm_text)

        class _R:
            pass

        wrecs = []
        for i in range(args.batch):
            r = _R()
            r.request_id = f"ov-warm-{i}"
            r.prompt_ids = w_ids
            r.prompt_text = warm_text
            r.max_tokens = 8
            r.temperature = 0.0
            wrecs.append(r)
        w_cols, _, wdetail = await svc.add_batch(wrecs)
        for c in w_cols:
            while True:
                out = await c.get()
                if out.finished:
                    break
        print(f"[warmup] {args.batch} 条已暖（pause {wdetail['pause_ms']} ms）", flush=True)

        plan = [
            (0, 5, "alone"),        # 对照：引擎空时提交 5 条
            (10, 5, "full15"),      # 10 在飞 + 5 新 = 15，正好顶到 max_num_seqs
            (8, 5, "slack13"),      # 8 在飞 + 5 新 = 13，留 2 个槽
        ]
        for holders, new, tag in plan:
            t = await trial(svc, holders_n=holders, new_n=new,
                            holder_tokens=args.holder_tokens, new_tokens=args.new_tokens, tag=tag)
            trials.append(t)
            print(f"[{tag}] 在飞{holders}+新{new}: steps={t['unique_steps']} "
                  f"sizes={t['step_sizes']} spread={t['spread_ms']} ms "
                  f"submitΔ={t['submit_delta_ms']} ms "
                  f"prefill={t['new_batch_prefill_ms']} "
                  f"混步={'是' if t['mixed_prefill_decode'] else '否'}"
                  f"({t['holder_outputs_in_prefill_window']}/{t['holder_outputs_total']} 个输出落在 prefill 窗内) "
                  f"→ {'PASS' if t['ok'] else 'FAIL'}", flush=True)
    finally:
        await svc.shutdown()

    base = next((t for t in trials if t["tag"] == "alone"), None)
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tolerances": {"spread_ms": SPREAD_TOL_MS, "submit_delta_ms": SUBMIT_TOL_MS},
        "engine": info,
        "trials": trials,
        "summary": {
            "n_trials": len(trials),
            "n_single_step": sum(1 for t in trials if t["unique_steps"] == 1),
            "n_mixed": sum(1 for t in trials if t["mixed_prefill_decode"]),
            "prefill_alone_ms": base["new_batch_prefill_ms"] if base else None,
        },
    }
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = REPO_ROOT / "artifacts/logs/s2" / f"probe_overlap_{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    s = payload["summary"]
    print(f"\n=== 单 step {s['n_single_step']}/{s['n_trials']}，"
          f"prefill 与 decode 混步 {s['n_mixed']}/{s['n_trials']} ===")
    print(f"明细 -> {out}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="S2 探针 2：有在飞请求时的 barrier 边界")
    ap.add_argument("--config", default=None)
    ap.add_argument("--batch", type=int, default=15)
    ap.add_argument("--holder-tokens", type=int, default=150, help="在飞请求的 decode 长度")
    ap.add_argument("--new-tokens", type=int, default=32, help="新批的 decode 长度（短一点更快）")
    args = ap.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
