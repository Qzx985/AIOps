"""模型落地校验：分片大小对账、safetensors 头解析、index 一致性、tokenizer 实转。

用法：python scripts/verify_model.py [model_dir]
默认 model_dir = ~/models/Qwen3-8B（WSL ext4），可在 WSL 内直接跑。

EXPECT 里的分片字节数是 HF 元数据快照，对应 revision
b968826d9c46dd6066d109eabc6255188de91218（见 PLAN.md §3）。
换 revision 必须同步改这里，否则校验会以"文件大小不符"报错——这是设计意图。

只做只读校验，不下载、不改文件。
"""
import json
import os
import sys
import time

m = sys.argv[1] if len(sys.argv) > 1 else "/home/administrator/models/Qwen3-8B"

EXPECT = {
    "model-00001-of-00005.safetensors": 3996250744,
    "model-00002-of-00005.safetensors": 3993160032,
    "model-00003-of-00005.safetensors": 3959604768,
    "model-00004-of-00005.safetensors": 3187841392,
    "model-00005-of-00005.safetensors": 1244659840,
}

print("== 1. 文件对账 ==")
ok = True
total = 0
for name, want in EXPECT.items():
    p = os.path.join(m, name)
    if not os.path.exists(p):
        print(f"  MISSING {name}")
        ok = False
        continue
    got = os.path.getsize(p)
    total += got
    mark = "OK " if got == want else "BAD"
    if got != want:
        ok = False
    print(f"  {mark} {name:40s} {got:>13,} / {want:>13,}")
print(f"  权重合计 {total:,} B = {total / 1024**3:.2f} GiB")

print("== 2. 附属文件 ==")
for f in ("config.json", "tokenizer.json", "tokenizer_config.json",
          "vocab.json", "merges.txt", "model.safetensors.index.json",
          "generation_config.json"):
    p = os.path.join(m, f)
    s = os.path.getsize(p) if os.path.exists(p) else -1
    print(f"  {'OK ' if s > 0 else 'MISSING'} {f:34s} {s:>10,}")
    if s <= 0:
        ok = False

print("== 3. safetensors 头解析 ==")
for name in EXPECT:
    p = os.path.join(m, name)
    if not os.path.exists(p):
        continue
    try:
        with open(p, "rb") as fh:
            n = int.from_bytes(fh.read(8), "little")
            hdr = json.loads(fh.read(n))
        ntensor = len([k for k in hdr if k != "__metadata__"])
        print(f"  OK  {name:40s} header={n:,}B tensors={ntensor}")
    except Exception as e:
        print(f"  BAD {name} -> {type(e).__name__}: {e}")
        ok = False

print("== 4. index 与分片映射一致 ==")
idx = json.load(open(os.path.join(m, "model.safetensors.index.json")))
files_in_idx = sorted(set(idx["weight_map"].values()))
print("  index 声明的分片:", files_in_idx)
print("  权重张量数:", len(idx["weight_map"]))
if files_in_idx != sorted(EXPECT):
    print("  BAD index 与本地分片不匹配")
    ok = False

print("== 5. tokenizer 实转 ==")
from transformers import AutoTokenizer
t0 = time.perf_counter()
tok = AutoTokenizer.from_pretrained(m)
t_load = time.perf_counter() - t0
print(f"  tokenizer 类: {type(tok).__name__}  加载 {t_load * 1e3:.1f} ms")

samples = {
    "短": "Explain KV cache in one sentence.",
    "中": " ".join(["The scheduler batches requests to raise GPU utilization."] * 8),
    "长": " ".join(["Token budget controls how many tokens a batch may contain."] * 60),
}
for tag, s in samples.items():
    t0 = time.perf_counter()
    ids = tok(s)["input_ids"]
    dt = (time.perf_counter() - t0) * 1e3
    print(f"  {tag}: chars={len(s):5d} tokens={len(ids):5d}  encode={dt:6.2f} ms")
    assert len(ids) > 0

# 往返
back = tok.decode(tok(samples["短"])["input_ids"])
print("  往返解码一致:", back.strip() == samples["短"])

print()
print("RESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
