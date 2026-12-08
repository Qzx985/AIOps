"""S0 第 4 步：单条 prompt 生成，记录峰值显存与 KV 池容量。

用法（WSL 内）：
  ~/.venvs/p1/bin/python scripts/s0_single_generation.py \
      --model ~/models/Qwen3-8B --out artifacts/logs/<ts>

产出：
  run.log       完整引擎日志（KV cache size / 后端选择都在里面）
  facts.json    结构化事实，供回填 PLAN.md §3

设计约束（AGENT.md）：
  - dtype 固定 bfloat16（A.1），不用量化（A.1）
  - gpu_memory_utilization 实测反推，从 0.85 起（A.2 / PLAN §3）
  - 显存一律以 nvidia-smi 为准，torch 的 mem_get_info 在 WSL 下偏高（ADR 0001 D-4）
  - 采样用 greedy（temperature=0），同输入必须同输出，便于以后当回归基线
"""

import argparse
import json
import os
import subprocess
import sys
import time


def nvsmi_free_mib() -> int:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        text=True,
    )
    return int(out.strip().splitlines()[0])


def nvsmi_used_mib() -> int:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
        text=True,
    )
    return int(out.strip().splitlines()[0])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.path.expanduser("~/models/Qwen3-8B"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--util", type=float, default=0.85)
    ap.add_argument("--max-model-len", type=int, default=2048)
    ap.add_argument("--max-num-seqs", type=int, default=32)
    ap.add_argument("--max-tokens", type=int, default=64)
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    facts_path = os.path.join(args.out, "facts.json")

    import torch
    from vllm import LLM, SamplingParams

    facts = {
        "status": "running",
        "model_path": args.model,
        "config": {
            "dtype": "bfloat16",
            "gpu_memory_utilization": args.util,
            "max_model_len": args.max_model_len,
            "max_num_seqs": args.max_num_seqs,
        },
    }

    def dump():
        with open(facts_path, "w") as f:
            json.dump(facts, f, indent=2, ensure_ascii=False)

    dump()

    facts["before_load"] = {
        "nvsmi_free_MiB": nvsmi_free_mib(),
        "nvsmi_used_MiB": nvsmi_used_mib(),
    }
    print(f"[before] nvsmi free={facts['before_load']['nvsmi_free_MiB']} MiB", flush=True)

    t0 = time.perf_counter()
    llm = LLM(
        model=args.model,
        dtype="bfloat16",
        gpu_memory_utilization=args.util,
        max_model_len=args.max_model_len,
        max_num_seqs=args.max_num_seqs,
        seed=0,
        # 单条生成不需要 speculative / prefix cache，保持默认以免改变测量口径
    )
    load_s = time.perf_counter() - t0
    facts["load_seconds"] = round(load_s, 2)
    facts["after_load"] = {
        "nvsmi_used_MiB": nvsmi_used_mib(),
        "nvsmi_free_MiB": nvsmi_free_mib(),
        "torch_allocated_MiB": round(torch.cuda.memory_allocated() / 1024**2, 1),
        "torch_reserved_MiB": round(torch.cuda.memory_reserved() / 1024**2, 1),
    }
    print(f"[after load] {load_s:.1f}s  {facts['after_load']}", flush=True)

    tok = llm.get_tokenizer()

    prompts = {
        "short": "用一句话解释 KV cache 在推理服务里的作用。",
        "long": (
            "You are reviewing a GPU inference service. "
            + "The scheduler batches incoming requests to raise utilization. " * 40
            + "Summarize the tradeoff between batch size and tail latency in two sentences."
        ),
    }

    facts["generations"] = {}
    for tag, text in prompts.items():
        n_in = len(tok(text)["input_ids"])
        sp = SamplingParams(temperature=0, max_tokens=args.max_tokens)
        t = time.perf_counter()
        out = llm.generate([text], sp)
        dt = time.perf_counter() - t
        o = out[0]
        gen = o.outputs[0]
        rec = {
            "input_tokens": n_in,
            "output_tokens": len(gen.token_ids),
            "elapsed_seconds": round(dt, 3),
            "finish_reason": gen.finish_reason,
            "text": gen.text.strip()[:200],
        }
        facts["generations"][tag] = rec
        print(f"[gen:{tag}] in={n_in} out={rec['output_tokens']} {dt:.2f}s "
              f"finish={gen.finish_reason}", flush=True)
        torch.cuda.synchronize()

    facts["after_generate"] = {
        "nvsmi_used_MiB": nvsmi_used_mib(),
        "torch_peak_allocated_MiB": round(torch.cuda.max_memory_allocated() / 1024**2, 1),
        "torch_peak_reserved_MiB": round(torch.cuda.max_memory_reserved() / 1024**2, 1),
    }

    # 从引擎内部取 KV 池容量（若 API 不存在则靠日志 grep 兜底）
    kv = {}
    try:
        cc = llm.llm_engine.vllm_config.cache_config
        kv["block_size"] = getattr(cc, "block_size", None)
        kv["num_gpu_blocks"] = getattr(cc, "num_gpu_blocks", None)
        if kv["num_gpu_blocks"] and kv["block_size"]:
            kv["kv_cache_tokens"] = kv["num_gpu_blocks"] * kv["block_size"]
    except Exception as e:  # noqa: BLE001
        kv["introspect_error"] = f"{type(e).__name__}: {e}"
    facts["kv_cache"] = kv

    facts["status"] = "ok"
    facts["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    dump()

    print("\n=== FACTS ===")
    print(json.dumps(facts, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
