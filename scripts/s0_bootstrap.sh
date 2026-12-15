#!/usr/bin/env bash
# s0_bootstrap.sh — S0 第 1~3 步：GPU 可见性 -> Python 3.12 venv + vLLM -> torch.cuda 自检
#
# 用法（WSL2 Ubuntu 内，任意目录）：
#   bash /mnt/d/AIOps/scripts/s0_bootstrap.sh
#
# 设计约束（对应 AGENT.md / PLAN.md）：
#   - 每一步都是硬门禁，前一步不过立刻退出，不带着坏环境往后走。
#   - 所有关键数字落到 artifacts/logs/s0_<ts>/facts.json，供回填 PLAN.md §3。
#   - 幂等：uv / venv / vllm 已就绪则复用。
#   - 只做 S0-1~3，不启动服务、不下载模型。
#
# 环境现实（2026-12-08 实测）：
#   - github.com 不可达 -> uv 官方安装脚本与 python-build-standalone 均需走镜像
#   - pypi.org 约 1.4 MB/s，aliyun 约 6.5 MB/s -> 依赖走 aliyun
#   - /mnt/d 是 drvfs，不支持 chmod / 软链可靠落地，且小文件 IO 慢
#     -> venv 放 ext4（默认 $HOME/.venvs/p1），可用 VENV_DIR 覆盖

set -uo pipefail

TS="$(date +%Y%m%d-%H%M%S)"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/artifacts/logs/s0_$TS"
mkdir -p "$OUT"
LOG="$OUT/bootstrap.log"
FACTS="$OUT/facts.json"

exec > >(tee -a "$LOG") 2>&1

VENV="${VENV_DIR:-$HOME/.venvs/p1}"
PY_MIN="3.12"
PIP_INDEX="${PIP_INDEX:-https://mirrors.aliyun.com/pypi/simple}"
PIP_BASE="${PIP_INDEX%/simple}"
PY_MIRROR="${PY_MIRROR:-https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone/}"

export UV_PYTHON_INSTALL_MIRROR="$PY_MIRROR"
export UV_DEFAULT_INDEX="$PIP_INDEX"
export PIP_INDEX_URL="$PIP_INDEX"

TS_LOG() { printf '[%s] ' "$(date +%H:%M:%S)"; }
say() { printf '\n=== %s ===\n' "$*"; }
note() { TS_LOG; printf '%s\n' "$*"; }
die() {
  printf '\n[FAIL] %s\n' "$*"
  cat >"$FACTS" <<JSON
{"status":"fail","timestamp":"$TS","failed_at":"$*"}
JSON
  exit 1
}

note "S0 bootstrap @ $TS"
note "repo root : $ROOT"
note "venv      : $VENV"
note "index     : $PIP_INDEX"
note "py mirror : $PY_MIRROR"
note "log       : $LOG"

# ---------------------------------------------------------------- step 1
say "STEP 1/3  WSL 内 nvidia-smi"
command -v nvidia-smi >/dev/null 2>&1 || die "nvidia-smi 不存在：WSL 未拿到 GPU 直通（检查 Windows 驱动是否支持 WSL CUDA）"

nvidia-smi --query-gpu=name,memory.total,memory.used,memory.free,compute_cap,driver_version \
  --format=csv,noheader,nounits >"$OUT/nvidia_smi_query.csv" || die "nvidia-smi 查询失败"
nvidia-smi >"$OUT/nvidia_smi_full.txt" 2>&1

IFS=',' read -r GPU_NAME MEM_TOTAL MEM_USED MEM_FREE CC DRV < <(
  tr -d '\r' <"$OUT/nvidia_smi_query.csv" | sed 's/^ *//; s/ *$//; s/ *, */,/g'
)
[ -n "${MEM_TOTAL:-}" ] || die "解析 nvidia-smi 输出失败"
note "GPU=$GPU_NAME total=${MEM_TOTAL}MiB used=${MEM_USED}MiB free=${MEM_FREE}MiB cc=$CC driver=$DRV"

awk -v cc="$CC" 'BEGIN{ if (cc+0 < 8.0) exit 1 }' \
  || die "compute_cap=$CC < 8.0，与 AGENT.md A1 锁定的 8.6 不符"

# ---------------------------------------------------------------- step 2
say "STEP 2/3  uv + Python $PY_MIN venv + vLLM"

ensure_uv() {
  command -v uv >/dev/null 2>&1 && { note "uv 已安装: $(uv --version)"; return 0; }

  note "uv 未安装，从 $PIP_INDEX 取 wheel（github.com 不可达，官方安装脚本不可用）"
  local index_html href ver whl tmp bindir
  index_html="$(curl -sS --max-time 60 "$PIP_INDEX/uv/")" || return 1
  href="$(printf '%s' "$index_html" \
    | grep -o 'href="[^"#]*uv-[0-9.]*-py3-none-manylinux_2_17_x86_64[^"#]*\.whl' \
    | sed 's/^href="//' \
    | sed 's#^\.\./\.\./#'"$PIP_BASE"'/#' \
    | while read -r u; do printf '%s %s\n' "$(basename "$u" | sed 's/^uv-//;s/-py3.*//')" "$u"; done \
    | sort -V | tail -1 | awk '{print $2}')"
  [ -n "$href" ] || { note "未在索引里找到 uv 的 linux wheel"; return 1; }
  note "wheel: $(basename "$href")"

  tmp="$(mktemp -d)"
  bindir="$HOME/.local/bin"
  mkdir -p "$bindir"
  curl -sS --max-time 300 -o "$tmp/uv.whl" "$href" || { note "uv wheel 下载失败"; return 1; }

  python3 - "$tmp/uv.whl" "$bindir" <<'PY' || return 1
import os, sys, zipfile, stat
whl, bindir = sys.argv[1], sys.argv[2]
cand = None
with zipfile.ZipFile(whl) as z:
    for n in z.namelist():
        if os.path.basename(n) == "uv" and not n.endswith(".py"):
            cand = n
    if cand is None:
        sys.exit("wheel 内未找到 uv 二进制")
    data = z.read(cand)
dst = os.path.join(bindir, "uv")
with open(dst, "wb") as f:
    f.write(data)
os.chmod(dst, 0o755)
print("installed", dst, len(data), "bytes")
PY
  hash -r
  export PATH="$bindir:$PATH"
  command -v uv >/dev/null 2>&1 || { note "uv 仍不可用"; return 1; }
  note "uv: $(uv --version)"
}

ensure_uv || die "uv 安装失败"
UV_VER="$(uv --version 2>/dev/null | awk '{print $2}')"

mkdir -p "$(dirname "$VENV")"
if [ ! -x "$VENV/bin/python" ]; then
  note "创建 venv（Python $PY_MIN 若无则从镜像拉取 standalone）"
  uv venv --python "$PY_MIN" "$VENV" || die "venv 创建失败（Python $PY_MIN 拉取失败？）"
else
  note "复用已存在 venv: $VENV"
fi
# shellcheck disable=SC1091
source "$VENV/bin/activate"

PYV="$("$VENV/bin/python" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])')"
note "venv python: $PYV ($VENV)"
case "$PYV" in 3.12.*) ;; *) die "venv Python 版本为 $PYV，要求 3.12.x" ;; esac

say "STEP 2b  编译工具链检查（vLLM 默认走 torch.compile/inductor，必须有 C 编译器）"
if command -v cc >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1; then
  note "cc: $(command -v cc || command -v gcc)  $(cc --version 2>/dev/null | head -1)"
  CC_VER="$(cc --version 2>/dev/null | head -1)"
else
  note "缺 C 编译器。Ubuntu 26.04 WSL 镜像默认不带，vLLM 会在 EngineCore 初始化时报"
  note "  torch._inductor.exc.InductorError: Failed to find C compiler"
  note "修法（需 root）：把 /etc/apt/sources.list.d/ubuntu.sources 的 URI 换成国内镜像后"
  note "  apt-get update && apt-get install -y build-essential"
  die "缺 C 编译器（见上）"
fi

say "STEP 2c  安装 vLLM（首次约 2~4 GB，耗时可能 10 分钟以上）"
if "$VENV/bin/python" -c 'import vllm' >/dev/null 2>&1; then
  note "vllm 已安装，跳过"
else
  note "开始安装于 $(date +%H:%M:%S)"
  if [ -f "$ROOT/requirements.txt" ]; then
    note "使用固定依赖清单 requirements.txt"
    uv pip install --python "$VENV/bin/python" --index-url "$PIP_INDEX" \
      -r "$ROOT/requirements.txt" || die "依赖安装失败（requirements.txt）"
  else
    uv pip install --python "$VENV/bin/python" --index-url "$PIP_INDEX" vllm \
      || die "vLLM 安装失败"
  fi
  note "安装结束于 $(date +%H:%M:%S)"
fi

"$VENV/bin/python" - <<'PY' >"$OUT/vllm_version.txt" 2>&1 || die "import vllm 失败"
import vllm, torch
print("vllm", vllm.__version__)
print("torch", torch.__version__)
print("torch_cuda", torch.version.cuda)
print("arch_list", torch.cuda.get_arch_list())
PY
cat "$OUT/vllm_version.txt"
grep -q '^vllm ' "$OUT/vllm_version.txt" || die "import vllm 失败（详见 vllm_version.txt）"
VLLM_VER="$(awk '/^vllm /{print $2}' "$OUT/vllm_version.txt")"
TORCH_VER="$(awk '/^torch [0-9]/{print $2}' "$OUT/vllm_version.txt")"
CUDA_VER="$(awk '/^torch_cuda/{print $2}' "$OUT/vllm_version.txt")"

# ---------------------------------------------------------------- step 3
say "STEP 3/3  torch.cuda 自检 + bf16 可用性"

"$VENV/bin/python" - <<'PY' >"$OUT/torch_cuda_check.json" 2>&1
import json, torch
info = {"is_available": bool(torch.cuda.is_available())}
if info["is_available"]:
    p = torch.cuda.get_device_properties(0)
    info.update({
        "device_name": p.name,
        "capability": f"{p.major}.{p.minor}",
        "total_mem_GiB": round(p.total_memory / 1024**3, 2),
        "multi_processor_count": p.multi_processor_count,
        "cuda_runtime": torch.version.cuda,
        "torch_cuda_arch_list": torch.cuda.get_arch_list(),
        "bf16_supported": bool(torch.cuda.is_bf16_supported()),
    })
    a = torch.randn(2048, 2048, device="cuda", dtype=torch.bfloat16)
    b = torch.randn(2048, 2048, device="cuda", dtype=torch.bfloat16)
    c = a @ b
    torch.cuda.synchronize()
    info["bf16_matmul_ok"] = bool(torch.isfinite(c).all().item())
    info["mem_allocated_MiB"] = round(torch.cuda.memory_allocated() / 1024**2, 1)
    info["mem_reserved_MiB"] = round(torch.cuda.memory_reserved() / 1024**2, 1)
print(json.dumps(info, indent=2, ensure_ascii=False))
PY
cat "$OUT/torch_cuda_check.json"

grep -q '"is_available": true' "$OUT/torch_cuda_check.json" || die "torch.cuda.is_available() 为 False"
grep -q '"bf16_matmul_ok": true' "$OUT/torch_cuda_check.json" \
  || die "bf16 matmul 结果非有限值，dtype 路线与 AGENT.md A1 冲突"

BF16_OK="$(sed -n 's/.*"bf16_matmul_ok": \(true\|false\).*/\1/p' "$OUT/torch_cuda_check.json")"
RESERVED_MIB="$(sed -n 's/.*"mem_reserved_MiB": \([0-9.]*\).*/\1/p' "$OUT/torch_cuda_check.json")"

# ---------------------------------------------------------------- step 3b
say "STEP 3b  vLLM 平台自检（不下载模型，只验证它能认这张卡）"

"$VENV/bin/python" - <<'PY' >"$OUT/vllm_platform.json" 2>&1 || die "vLLM 平台自检异常"
import json, torch
from vllm.platforms import current_platform
cap = current_platform.get_device_capability()
info = {
    "platform_cls": type(current_platform).__name__,
    "device_name": current_platform.device_name,
    "device_type": current_platform.device_type,
    "capability": None if cap is None else f"{cap.major}.{cap.minor}",
    "device_count": torch.cuda.device_count(),
}
try:
    from vllm.config import VllmConfig  # noqa: F401
    info["vllm_config_import"] = True
except Exception as e:
    info["vllm_config_import"] = f"{type(e).__name__}: {e}"
print(json.dumps(info, indent=2, ensure_ascii=False))
PY
cat "$OUT/vllm_platform.json"
grep -q '"platform_cls": "[A-Za-z]*Platform"' "$OUT/vllm_platform.json" \
  || die "vLLM 未识别出 CUDA 平台（详见 vllm_platform.json）"
PLATFORM_CLS="$(sed -n 's/.*"platform_cls": "\([A-Za-z]*\)".*/\1/p' "$OUT/vllm_platform.json")"

# ---------------------------------------------------------------- summary
cat >"$FACTS" <<JSON
{
  "status": "ok",
  "timestamp": "$TS",
  "gpu": {
    "name": "$GPU_NAME",
    "memory_total_MiB": $MEM_TOTAL,
    "memory_used_MiB": $MEM_USED,
    "memory_free_MiB": $MEM_FREE,
    "compute_cap": "$CC",
    "driver_version": "$DRV",
    "source": "nvidia-smi (WSL2, 与 Windows 桌面共享显存)"
  },
  "stack": {
    "python": "$PYV",
    "uv": "$UV_VER",
    "vllm": "$VLLM_VER",
    "torch": "$TORCH_VER",
    "torch_cuda": "$CUDA_VER",
    "cc": "${CC_VER:-unknown}",
    "venv": "$VENV",
    "venv_fs": "ext4 (WSL 虚拟盘)，非 /mnt/d drvfs"
  },
  "packages": {
    "pypi_index": "$PIP_INDEX",
    "python_standalone_mirror": "$PY_MIRROR",
    "note": "github.com / archive.ubuntu.com 在本机不可达，全部走国内镜像"
  },
  "checks": {
    "nvidia_smi_ok": true,
    "bf16_matmul_ok": ${BF16_OK:-false},
    "torch_ctx_reserved_MiB": ${RESERVED_MIB:-0},
    "vllm_platform": "${PLATFORM_CLS:-unknown}"
  },
  "notes": [
    "memory_free 为 nvidia-smi 采样瞬间值，含 Windows 桌面/WSLg 占用，仅作 gpu_memory_utilization 起点参考",
    "gpu_memory_utilization 仍需从 0.85 起实测，见 PLAN.md §3",
    "venv 放 ext4：/mnt/d 为 drvfs，chmod/软链不可靠且小文件 IO 慢，会污染后续 tokenize 耗时口径",
    "vLLM 默认 gpu_memory_utilization=0.9 会按 total(24GB) 算 21.6GB，与桌面已占后的 free 冲突；必须显式给值"
  ]
}
JSON

say "DONE"
note "facts.json -> $FACTS"
cat "$FACTS"
