"""扫 max_num_batched_tokens：找 token 预算上限，同时验长输入安不安全。

背景（ADR 0001 D-11）：`enable_chunked_prefill=False` 时 vLLM 把
max_num_batched_tokens 取为 max(max_model_len, 2048)，我们这组配置就是 2048。
单步只能调度 2048 token，装不下 15 条 × 200 token 的批，批会被拆到多个 step，
D6 的"整批同时 prefill"与 G2 的边界验证都失效。

这个脚本要回答三件事：
  1. 预算抬到多少，15 条目标批能落在同一个 engine step（用 scheduled_ts 离散度判）
  2. 预算抬上去之后 KV 池剩多少 token（此消彼长）
  3. 1200 token 长输入在 chunked prefill 关闭时会不会顶爆显存

用法（WSL 内，仓库根）：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s0_sweep_token_budget.py
每组预算跑在独立子进程里，避免上一组的显存碎片影响下一组的 KV 池大小。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time

NVSMI = "nvidia-smi"


def _nvsmi2() -> tuple[int, int]:
    """一次调用同时取 used/free。分两次调用会把 WSL 的子进程开销翻倍。"""
    out = subprocess.check_output(
        [NVSMI, "--query-gpu=memory.used,memory.free", "--format=csv,noheader,nounits"],
        text=True,
    )
    used, free = (int(x) for x in out.strip().splitlines()[0].split(","))
    return used, free


class MemSampler(threading.Thread):
    """后台按 500 ms 采样 nvidia-smi，取峰值。torch 计数在 EngineCore 独立进程里恒 0。"""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.peak_used = 0
        self.min_free = 10**9
        self._halt = threading.Event()

    def run(self) -> None:
        while not self._halt.is_set():
            used, free = _nvsmi2()
            self.peak_used = max(self.peak_used, used)
            self.min_free = min(self.min_free, free)
            self._halt.wait(0.5)

    def stop(self) -> None:
        self._halt.set()
        self.join(timeout=3)


def _mk_prompt(tok, target_tokens: int, tag: str) -> str:
    """造一条恰好 target_tokens 的 prompt。加 tag 保证各条前缀不同。

    第一版写成 while 循环"重复到够长"，实际每次只增约 12 token，
    在 1200 目标下转了几分钟（py-spy 看到主线程 95% CPU 卡在 encode）。
    改成解析式：先算一个 unit 的 token 数，再直接算出要重复几次。
    """
    unit = "The scheduler batches incoming requests to raise GPU utilization. "
    n_unit = max(1, len(tok.encode(unit)))
    reps = max(1, target_tokens // n_unit + 2)  # +2 保证够长，后面截断
    ids = tok.encode(f"[{tag}] " + unit * reps)[:target_tokens]
    return tok.decode(ids)


def run_one(budget: int, args) -> dict:
    from vllm import LLM, SamplingParams

    res: dict = {"budget": budget, "status": "running"}
    sampler = MemSampler()
    sampler.start()
    try:
        before_used, _ = _nvsmi2()
        print(f"[{budget}] loading ...", flush=True)
        t0 = time.perf_counter()
        llm = LLM(
            model=args.model,
            dtype="bfloat16",
            gpu_memory_utilization=args.util,
            max_model_len=args.max_model_len,
            max_num_seqs=args.max_num_seqs,
            max_num_batched_tokens=budget,
            enable_prefix_caching=False,
            enable_chunked_prefill=False,
            disable_log_stats=False,   # 关了就取不到 RequestOutput.metrics
            seed=0,
        )
        res["load_seconds"] = round(time.perf_counter() - t0, 2)
        res["gpu_used_before_MiB"] = before_used
        res["gpu_used_after_load_MiB"] = _nvsmi2()[0]
        print(f"[{budget}] loaded in {res['load_seconds']}s, used={res['gpu_used_after_load_MiB']}MiB",
              flush=True)

        sc = llm.llm_engine.vllm_config.scheduler_config
        res["scheduler"] = {
            "max_num_batched_tokens": getattr(sc, "max_num_batched_tokens", None),
            "max_num_scheduled_tokens": getattr(sc, "max_num_scheduled_tokens", None),
            "max_num_seqs": getattr(sc, "max_num_seqs", None),
            "enable_chunked_prefill": getattr(sc, "enable_chunked_prefill", None),
            "long_prefill_token_threshold": getattr(sc, "long_prefill_token_threshold", None),
        }
        cc = llm.llm_engine.vllm_config.cache_config
        blocks, bs = getattr(cc, "num_gpu_blocks", None), getattr(cc, "block_size", None)
        res["kv"] = {
            "num_gpu_blocks": blocks,
            "block_size": bs,
            "kv_cache_tokens": blocks * bs if (blocks and bs) else None,
        }

        tok = llm.get_tokenizer()
        sp = SamplingParams(temperature=0, max_tokens=8, seed=0)

        # --- 长输入单条：chunked prefill 关掉后会不会顶爆
        print(f"[{budget}] long-input test ({args.long_tokens} tok) ...", flush=True)
        long_prompt = _mk_prompt(tok, args.long_tokens, "long")
        res["long_input"] = {"tokens": len(tok.encode(long_prompt))}
        try:
            t = time.perf_counter()
            out = llm.generate([long_prompt], sp)
            m = out[0].metrics
            res["long_input"].update({
                "ok": True,
                "wall_ms": round((time.perf_counter() - t) * 1000, 1),
                "prefill_ms": round((m.first_token_ts - m.scheduled_ts) * 1000, 1) if m else None,
                "gpu_used_MiB": _nvsmi2()[0],
            })
        except Exception as e:  # noqa: BLE001
            res["long_input"].update({"ok": False, "error": f"{type(e).__name__}: {e}"[:300]})

        # --- 目标批：max_num_seqs 条 × short_tokens，看是否落在一个 step
        print(f"[{budget}] batch test ({args.max_num_seqs} x {args.short_tokens} tok) ...", flush=True)
        prompts = [_mk_prompt(tok, args.short_tokens, f"b{i:02d}") for i in range(args.max_num_seqs)]
        n_tok = [len(tok.encode(p)) for p in prompts]
        res["batch"] = {"n_requests": len(prompts), "tokens_each": n_tok[:3],
                        "total_tokens": sum(n_tok)}
        try:
            t = time.perf_counter()
            outs = llm.generate(prompts, sp)
            res["batch"]["wall_ms"] = round((time.perf_counter() - t) * 1000, 1)
            sched = [(o.metrics.scheduled_ts if o.metrics else None) for o in outs]
            ft = [(o.metrics.first_token_ts if o.metrics else None) for o in outs]
            sched = [s for s in sched if s]
            ft = [f for f in ft if f]
            if sched:
                base = min(sched)
                # 按 first_token_ts 聚类：同一 prefill step 的请求会同刻出首 token。
                # 不用 scheduled_ts 判，因为客户端逐条 add_request，
                # 第一条会单独落一步，那是提交方式造成的，不是引擎拆批。
                ft_sorted = sorted(ft)
                groups: list[int] = []
                cur = 1
                for a, b in zip(ft_sorted, ft_sorted[1:]):
                    if (b - a) * 1000 < 1.0:
                        cur += 1
                    else:
                        groups.append(cur)
                        cur = 1
                groups.append(cur)
                res["batch"].update({
                    "scheduled_spread_ms": round((max(sched) - base) * 1000, 3),
                    "prefill_groups": groups,
                    "max_group": max(groups),
                    "n_requests": len(prompts),
                    "prefill_ms": sorted(round((f - base) * 1000, 1) for f in ft),
                })
            else:
                res["batch"]["max_group"] = 0
        except Exception as e:  # noqa: BLE001
            res["batch"].update({"can_fit": False, "error": f"{type(e).__name__}: {e}"[:300]})

        res["status"] = "ok"
    except Exception as e:  # noqa: BLE001
        res["status"] = "fail"
        res["error"] = f"{type(e).__name__}: {e}"[:500]
    finally:
        time.sleep(0.3)
        sampler.stop()
        res["peak_gpu_used_MiB"] = sampler.peak_used
        res["min_gpu_free_MiB"] = sampler.min_free
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--one", type=int, default=None, help="内部用：只跑一个预算并打印 JSON")
    ap.add_argument("--model", default=os.path.expanduser("~/models/Qwen3-8B"))
    ap.add_argument("--util", type=float, default=0.85)
    ap.add_argument("--max-model-len", type=int, default=2048)
    ap.add_argument("--max-num-seqs", type=int, default=15)
    ap.add_argument("--short-tokens", type=int, default=200)
    ap.add_argument("--long-tokens", type=int, default=1200)
    ap.add_argument("--budgets", default="2048,4096,8192,16384")
    ap.add_argument("--out", default="artifacts/logs/s0_budget_sweep")
    args = ap.parse_args()

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

    if args.one is not None:
        res = run_one(args.one, args)
        print("RESULT_JSON " + json.dumps(res, ensure_ascii=False), flush=True)
        return 0

    budgets = [int(x) for x in args.budgets.split(",") if x.strip()]
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    results = []

    for b in budgets:
        print(f"\n=== budget {b} ===", flush=True)
        cmd = [sys.executable, __file__, "--one", str(b),
               "--model", args.model, "--util", str(args.util),
               "--max-model-len", str(args.max_model_len),
               "--max-num-seqs", str(args.max_num_seqs),
               "--short-tokens", str(args.short_tokens),
               "--long-tokens", str(args.long_tokens)]
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
            payload = None
            for line in proc.stdout.splitlines():
                if line.startswith("RESULT_JSON "):
                    payload = json.loads(line[len("RESULT_JSON "):])
            if payload is None:
                payload = {"budget": b, "status": "fail",
                           "error": "no RESULT_JSON", "stderr": proc.stderr[-800:]}
        except subprocess.TimeoutExpired:
            payload = {"budget": b, "status": "fail", "error": "timeout 900s"}
        payload["wall_seconds"] = round(time.perf_counter() - t0, 1)
        results.append(payload)
        print(json.dumps({k: payload.get(k) for k in
                          ("budget", "status", "kv", "peak_gpu_used_MiB",
                           "min_gpu_free_MiB", "error", "wall_seconds")},
                         ensure_ascii=False), flush=True)
        if payload.get("batch"):
            print("  batch:", json.dumps(payload["batch"], ensure_ascii=False)[:300], flush=True)
        if payload.get("long_input"):
            print("  long :", json.dumps(payload["long_input"], ensure_ascii=False)[:200], flush=True)

    with open(os.path.join(out_dir, "sweep.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    print(f"\n写入 {out_dir}/sweep.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
