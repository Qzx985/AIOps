"""S2 探针：`asyncio.gather(add_request...)` 是否真的把整批落进同一个引擎 step。

为什么先写这个再写组批器（S2-handoff §5 / §7 第 1 项）：
barrier 组批的全部前提是"服务层决定的批次边界 = 引擎侧执行的批次边界"（AGENT.md B.16）。
如果 gather 之后引擎仍把 15 条拆到两个 step，那组批器写得再对，G2 也过不了，
而且"填充/等待"的归因会整体失效。所以边界这件事必须先用探针拿到数。

判据（G2 口径，交接单 §8 已定，不许跑完再改）：
    1) 同批 `scheduled_ts` 极差 < 2 ms
    2) |`scheduled_ts` − 我们记的 `submit_ns`| < 5 ms

比判据更强的观测（本次查源码得到的事实，见下）：
`vllm/v1/core/sched/scheduler.py:760` 里 `scheduled_timestamp = time.monotonic()`
**每个 step 只取一次**，同 step 的所有请求共用同一个浮点值。
所以"同 step"应当表现为 `scheduled_ts` **逐位相等**，而不是"2 ms 以内"。
探针因此同时报"批内唯一 step 数"：等于 1 才算真同 step，极差只是兜底。

时钟域：`scheduled_ts` 是 `time.monotonic()`，与本进程 `perf_counter_ns()` 同域
（同机 CLOCK_MONOTONIC），可直接相减；`arrival_time` 是 wall clock，绝不参与减法
（AGENT.md B.6，S0 踩过 -1.79e12 ms）。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_probe_barrier.py
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_probe_barrier.py --repeats 5 --batch 15

产物：artifacts/logs/s2/probe_barrier.json（artifacts/ 已被 git 忽略）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from vllm.sampling_params import SamplingParams

from p1.loadgen.open import PromptPool, load_tokenizer
from p1.metrics import timing
from p1.service.config import REPO_ROOT, ServiceConfig
from p1.service.engine import EngineService

# G2 容差：预注册值，改这里必须同时改 manifest 与文档
SPREAD_TOL_MS = 2.0
SUBMIT_TOL_MS = 5.0


def now_ns() -> int:
    return time.perf_counter_ns()


def check_gpu(min_free_gib: float) -> dict[str, Any]:
    """跑批前先看显存（交接单陷阱 8：桌面涨到 3.7 GB 时 KV 只剩 0.22 GiB）。

    显存不够就不启动引擎——启动失败会花 40 s 并留下一堆无用的错误日志。
    """
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"nvidia-smi 不可用：{type(e).__name__}: {e}") from e

    used, total = (int(x) for x in out.splitlines()[0].split(","))
    free_gib = (total - used) / 1024
    if free_gib < min_free_gib:
        raise SystemExit(
            f"可用显存 {free_gib:.2f} GiB < 门槛 {min_free_gib} GiB"
            f"（已用 {used} / 总 {total} MiB）。先关掉占显存的桌面程序再跑。"
        )
    return {"used_mib": used, "total_mib": total, "free_gib": round(free_gib, 2)}


async def _drain(collector: Any) -> dict[str, Any]:
    """读一条请求到 finished，返回它的引擎侧时间点。"""
    last = None
    while True:
        out = await collector.get()
        if out.finished:
            last = out
            break
    m = asdict(last.metrics) if getattr(last, "metrics", None) is not None else {}
    return {
        "metrics": m,
        "output_tokens": len(last.outputs[0].token_ids) if last.outputs else 0,
        "finish_reason": last.outputs[0].finish_reason if last.outputs else None,
    }


async def _submit_batch(
    svc: EngineService,
    items: list[dict[str, Any]],
    max_tokens: int,
    tag: str,
    mode: str = "gather",
) -> dict[str, Any]:
    """一次提交整批，记录 submit_ns，再把整批读干。

    submit_ns 取"开始提交"的同一时刻，对整批共用：
    这就是组批器将来要写进 batch ledger 的 `submit_ns`，一个批只有一个值。

    两种提交方式（第一轮探针证明二者不等价，见 --modes）：
      gather：只做 `asyncio.gather(add_request...)`。**不能保证同 step**——
              引擎 core 的 `_process_input_queue` 收到第一条就退出阻塞等待，
              随后只排空"那一刻已在队列里"的消息（core.py:1820-1852），
              而我们的 15 次 add 是逐条流进去的，引擎会在中间就 step。
      pause ：先 `pause_generation(mode="keep")` 冻结调度（PAUSED_ALL，
              step() 被跳过、新请求仍可入队），add 完再 resume，
              让下一次 step 一次性把整批取走。
      pause_fast：同上，但绕开 `AsyncLLM.pause_generation` 里那句固定的
              `await asyncio.sleep(0.02)`（为让输出排空而加的，实测占 21 ms 的
              95%），直接调 engine_core 的 pause/resume 协程。代价是用了内部接口。
    """
    engine = svc.engine
    t_pause0 = t_paused = t_resumed = None
    if mode in ("pause", "pause_fast"):
        t_pause0 = now_ns()
        if mode == "pause":
            await engine.pause_generation(mode="keep", clear_cache=False)
        else:
            await engine.engine_core.pause_generation_async(mode="keep", clear_cache=False)
        t_paused = now_ns()

    t_submit = now_ns()
    collectors = await asyncio.gather(*[
        engine.add_request(
            it["rid"],
            it["ids"],
            SamplingParams(temperature=0.0, max_tokens=max_tokens, seed=svc.cfg.seed),
            prompt_text=it["text"],
        )
        for it in items
    ])
    t_added = now_ns()

    if mode in ("pause", "pause_fast"):
        if mode == "pause":
            await engine.resume_generation()
        else:
            await engine.engine_core.resume_scheduler_async()
        t_resumed = now_ns()

    results = await asyncio.gather(*[_drain(c) for c in collectors])

    rows: list[dict[str, Any]] = []
    for it, res in zip(items, results):
        m = res["metrics"]
        sched_ns = None if not m.get("scheduled_ts") else int(round(m["scheduled_ts"] * timing.NS_PER_S))
        first_ns = None if not m.get("first_token_ts") else int(round(m["first_token_ts"] * timing.NS_PER_S))
        rows.append({
            "request_id": it["rid"],
            "prompt_tokens": it["tokens"],
            "output_tokens": res["output_tokens"],
            "finish_reason": res["finish_reason"],
            "scheduled_ns": sched_ns,
            "first_token_ns": first_ns,
            "scheduled_ts_raw": m.get("scheduled_ts"),
            # 引擎侧 prefill（我们无法单独观测的段，只能用第二路）
            "engine_prefill_ms": None if not (sched_ns and first_ns) else round((first_ns - sched_ns) / timing.NS_PER_MS, 3),
            # submit 是"我们记的"，scheduled 是"引擎记的"——G2 比的就是这一对
            "submit_to_scheduled_ms": None if sched_ns is None else round((sched_ns - t_submit) / timing.NS_PER_MS, 3),
        })

    return {
        "tag": tag,
        "mode": mode,
        "n_seqs": len(items),
        "max_tokens": max_tokens,
        "submit_ns": t_submit,
        "added_ns": t_added,
        "gather_cost_ms": round((t_added - t_submit) / timing.NS_PER_MS, 3),
        # pause 自身的开销单列：它进不了请求的五段，但不能假装不存在
        "pause_overhead_ms": None if t_paused is None else round((t_paused - t_pause0) / timing.NS_PER_MS, 3),
        "resume_overhead_ms": None if t_resumed is None else round((t_resumed - t_added) / timing.NS_PER_MS, 3),
        "rows": rows,
    }


def analyse(trial: dict[str, Any]) -> dict[str, Any]:
    """按 G2 口径判定：批内唯一 step 数、极差、与 submit_ns 的偏差。"""
    rows = trial["rows"]
    sched = [r["scheduled_ns"] for r in rows if r["scheduled_ns"] is not None]
    if len(sched) != len(rows):
        return {"ok": False, "reason": "有请求缺 scheduled_ts（metrics 没开？）", "n_missing": len(rows) - len(sched)}

    groups: dict[int, int] = {}
    for s in sched:
        groups[s] = groups.get(s, 0) + 1

    spread_ms = round((max(sched) - min(sched)) / timing.NS_PER_MS, 3)
    deltas = [r["submit_to_scheduled_ms"] for r in rows if r["submit_to_scheduled_ms"] is not None]
    max_abs_delta = round(max(abs(d) for d in deltas), 3)
    prefill = [r["engine_prefill_ms"] for r in rows if r["engine_prefill_ms"] is not None]

    ok_spread = spread_ms < SPREAD_TOL_MS
    ok_submit = max_abs_delta < SUBMIT_TOL_MS
    ok_one_step = len(groups) == 1
    return {
        "ok": ok_spread and ok_submit and ok_one_step,
        "n_seqs": len(rows),
        "unique_steps": len(groups),
        "step_sizes": sorted(groups.values(), reverse=True),
        "spread_ms": spread_ms,
        "submit_delta_ms_min": round(min(deltas), 3),
        "submit_delta_ms_max": round(max(deltas), 3),
        "submit_delta_max_abs_ms": max_abs_delta,
        "gather_cost_ms": trial["gather_cost_ms"],
        "pause_overhead_ms": trial.get("pause_overhead_ms"),
        "resume_overhead_ms": trial.get("resume_overhead_ms"),
        "engine_prefill_ms_min": round(min(prefill), 3) if prefill else None,
        "engine_prefill_ms_max": round(max(prefill), 3) if prefill else None,
        "checks": {
            f"批内 scheduled_ts 极差 < {SPREAD_TOL_MS} ms": ok_spread,
            f"|scheduled − submit| < {SUBMIT_TOL_MS} ms": ok_submit,
            "整批落在同一个 step（唯一值数 == 1）": ok_one_step,
        },
    }


async def main_async(args: argparse.Namespace) -> int:
    cfg = ServiceConfig.load(args.config)
    gpu = check_gpu(args.min_free_gib)
    print(f"[gpu] 已用 {gpu['used_mib']} / {gpu['total_mib']} MiB，可用 {gpu['free_gib']} GiB", flush=True)

    tok = load_tokenizer(cfg.model)
    pool = PromptPool.build(tok, tokenizer_id=cfg.model, short_targets=(200,), long_targets=(1000,))
    short = pool.short[0]
    long_ = pool.long[0]
    print(f"[pool] short={short.tokens} tok, long={long_.tokens} tok", flush=True)

    t0 = time.perf_counter()
    svc = await EngineService.create(cfg)
    print(f"[engine] ready in {time.perf_counter() - t0:.1f}s", flush=True)
    info = svc.info()
    kv = info.get("kv_cache", {})
    print(f"[engine] kv_cache={kv.get('kv_cache_tokens')} tokens, "
          f"max_num_seqs={info['engine']['max_num_seqs']}, "
          f"max_num_batched_tokens={info['engine']['max_num_batched_tokens']}", flush=True)

    def items(spec, n: int, tag: str) -> list[dict[str, Any]]:
        ids, _ = svc.tokenize(spec.text)
        return [{"rid": f"probe-{tag}-{i}", "ids": ids, "text": spec.text, "tokens": len(ids)}
                for i in range(n)]

    trials: list[dict[str, Any]] = []
    try:
        # ---- warmup：按 S2 决定填满一批（barrier 首次大 batch 会触发新 shape 的
        # CUDA graph 捕获，1 条 warmup 只暖了 batch=1 的路径）
        wu = await _submit_batch(svc, items(short, args.batch, "warmup"), args.max_tokens, "warmup")
        print(f"[warmup] {args.batch} 条整批已暖（gather {wu['gather_cost_ms']} ms，不计入判据）", flush=True)

        # ---- 主判据：两种提交方式各重复 N 次短批。
        # 每次都等上一批完全结束再提交，避免"上一批还在 decode、下一批排队"污染 scheduled_ts。
        for mode in args.modes:
            for k in range(args.repeats):
                trial = await _submit_batch(svc, items(short, args.batch, f"{mode}{k}"),
                                            args.max_tokens, f"{mode}-{k + 1}", mode=mode)
                trial["verdict"] = analyse(trial)
                trials.append(trial)
                v = trial["verdict"]
                print(f"[{mode}-{k + 1}] steps={v['unique_steps']} sizes={v['step_sizes']} "
                      f"spread={v['spread_ms']} ms submitΔ=[{v['submit_delta_ms_min']}, "
                      f"{v['submit_delta_ms_max']}] ms "
                      f"pause={trial['pause_overhead_ms']} resume={trial['resume_overhead_ms']} ms "
                      f"→ {'PASS' if v['ok'] else 'FAIL'}", flush=True)

        # ---- 长输入批：15×1000 tok = 15,000 token，逼近 KV 池 20,992，
        # 这是"边界会不会被 KV 卡住而拆步"的关键一档
        for mode in args.modes:
            trial = await _submit_batch(svc, items(long_, args.batch, f"long{mode}"),
                                        args.max_tokens, f"long-15-{mode}", mode=mode)
            trial["verdict"] = analyse(trial)
            trials.append(trial)
            v = trial["verdict"]
            print(f"[long-15-{mode}] steps={v['unique_steps']} sizes={v['step_sizes']} "
                  f"spread={v['spread_ms']} ms → {'PASS' if v['ok'] else 'FAIL'}", flush=True)

        # ---- 对照（不参与判据，只报事实）：两次 gather 背靠背提交，
        # 看引擎会不会把它们并进同一个 step——这决定组批器能否"上一批没排完就交下一批"
        a = items(short, args.batch // 2, "ctrlA")
        b = items(short, args.batch - args.batch // 2, "ctrlB")
        merged = await _submit_two(svc, a, b, args.max_tokens)
        print(f"[对照 背靠背] 两批 {len(a)}+{len(b)} → steps={merged['unique_steps']} "
              f"sizes={merged['step_sizes']}（只报事实，不判定）", flush=True)

    finally:
        await svc.shutdown()

    passed = [t for t in trials if t["verdict"]["ok"]]
    by_mode: dict[str, Any] = {}
    for mode in args.modes:
        ts = [t for t in trials if t["mode"] == mode]
        if ts:
            by_mode[mode] = {
                "n_trials": len(ts),
                "n_pass": sum(1 for t in ts if t["verdict"]["ok"]),
                "max_unique_steps": max(t["verdict"]["unique_steps"] for t in ts),
                "max_spread_ms": max(t["verdict"]["spread_ms"] for t in ts),
            }
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "config": str(cfg.config_path),
        "tolerances": {"spread_ms": SPREAD_TOL_MS, "submit_delta_ms": SUBMIT_TOL_MS},
        "gpu": gpu,
        "engine": info,
        "pool": {"short_tokens": short.tokens, "long_tokens": long_.tokens},
        "trials": trials,
        "control_back_to_back": merged,
        "summary": {
            "n_trials": len(trials),
            "n_pass": len(passed),
            "all_pass": len(passed) == len(trials),
            "by_mode": by_mode,
        },
    }
    # 带时间戳另存一份：KV 池跨 run 会漂（本次实测 20,992 → 5,120，差 4 倍），
    # 每次探针的容量前提必须留在盘上，否则事后无法判断"拆步"是屏障问题还是显存问题
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = REPO_ROOT / "artifacts/logs/s2" / f"probe_barrier_{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (out.parent / "probe_barrier.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    s = payload["summary"]
    print(f"\n=== 探针结论：{s['n_pass']}/{s['n_trials']} PASS ===")
    for mode, m in s["by_mode"].items():
        print(f"  {mode:7s} {m['n_pass']}/{m['n_trials']} PASS，"
              f"最多 {m['max_unique_steps']} 个 step，最大极差 {m['max_spread_ms']} ms")
    print(f"明细 -> {out}")
    return 0 if s["all_pass"] else 1


async def _submit_two(svc: EngineService, a: list[dict[str, Any]], b: list[dict[str, Any]],
                      max_tokens: int) -> dict[str, Any]:
    """两次 gather 背靠背（中间不 await 结果），看引擎是否把两批并进同一 step。"""
    engine = svc.engine

    def mk(items: list[dict[str, Any]]):
        return [engine.add_request(
            it["rid"], it["ids"],
            SamplingParams(temperature=0.0, max_tokens=max_tokens, seed=svc.cfg.seed),
            prompt_text=it["text"],
        ) for it in items]

    t_submit = now_ns()
    ca = await asyncio.gather(*mk(a))
    cb = await asyncio.gather(*mk(b))
    t_added = now_ns()
    results = await asyncio.gather(*[_drain(c) for c in (*ca, *cb)])

    sched = [int(round(r["metrics"]["scheduled_ts"] * timing.NS_PER_S))
             for r in results if r["metrics"].get("scheduled_ts")]
    groups: dict[int, int] = {}
    for s in sched:
        groups[s] = groups.get(s, 0) + 1
    return {
        "n_seqs": len(a) + len(b),
        "submit_ns": t_submit,
        "gather_cost_ms": round((t_added - t_submit) / timing.NS_PER_MS, 3),
        "unique_steps": len(groups),
        "step_sizes": sorted(groups.values(), reverse=True),
        "spread_ms": round((max(sched) - min(sched)) / timing.NS_PER_MS, 3) if sched else None,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="S2 barrier 提交探针（G2 判据原型）")
    ap.add_argument("--config", default=None)
    ap.add_argument("--batch", type=int, default=15, help="每批条数，默认 = max_num_seqs")
    ap.add_argument("--repeats", type=int, default=3, help="每种提交方式的重复次数")
    ap.add_argument("--modes", default="gather,pause,pause_fast",
                    help="提交方式，逗号分隔：gather / pause / pause_fast")
    ap.add_argument("--max-tokens", type=int, default=64)
    ap.add_argument("--min-free-gib", type=float, default=12.0)
    args = ap.parse_args()
    args.modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    bad = [m for m in args.modes if m not in ("gather", "pause", "pause_fast")]
    if bad:
        raise SystemExit(f"未知提交方式 {bad}，只支持 gather / pause / pause_fast")
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
