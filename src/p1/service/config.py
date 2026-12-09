"""读 conf/service/*.yaml 成 dataclass。不做校验魔法，缺项就用这里写的默认值显式补。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def _resolve(p: str) -> Path:
    q = Path(p).expanduser()
    return q if q.is_absolute() else REPO_ROOT / q


@dataclass
class ServiceConfig:
    model: str
    model_revision: str
    dtype: str = "bfloat16"
    gpu_memory_utilization: float = 0.85
    max_model_len: int = 2048
    max_num_batched_tokens: int = 16384
    max_num_seqs: int = 15
    enable_prefix_caching: bool = False
    enable_chunked_prefill: bool = False
    disable_log_stats: bool = False
    seed: int = 0
    trust_remote_code: bool = False
    # S2：组批策略由服务层决定（D6）。passthrough = S1 语义，只用于回归对照。
    policy: str = "passthrough"
    # S2：批未满时最多额外等多久（ms）。0 = 有多少拿多少。
    # 它属于"策略参数"，由 run manifest 的 policy_config 预注册后经
    # `--max-wait-ms` 传进来（不用这里的默认值做实验，默认 0 只服务于 passthrough）。
    max_wait_ms: float = 0.0
    # S2：长请求防饿死的老化计数（连续被跳过多少批就置顶）。同样由 manifest 预注册。
    starvation_n: int = 3
    # S3：攒批目标（条）。1 = S2 行为（有空槽就发，批大小 = 空槽数）；>1 = 等够 N 个
    # 空槽才发车。用来把批做大，让 token 预算真的能咬住（ADR 0004 D-18）。
    # 代价是并发均值低于 max_num_seqs，容量会掉——不是免费的，必须实测。
    batch_target: int = 1
    # S3：budget 策略的 token 预算（服务层）。None = 取引擎单步预算
    # max_num_batched_tokens（S2 行为，等价于"预算不成为约束"）。
    # 解耦出来才能在不改引擎配置、不新开实验组的前提下让预算咬住（ADR 0004 D-19）。
    # 约束：必须 ≤ max_num_batched_tokens，否则一批会超引擎单步预算、被拆成两个 step，
    # G2 的"整批同一 step"当场失效（app.py 里断言）。
    token_budget: int | None = None
    # S2：KV 池钉死。不设时靠 gpu_memory_utilization 反推，run 之间会漂
    # （2026-12-09 实测同一配置两次跑 20,992 vs 5,120 token，差 4 倍），
    # 而"批上限"直接由它决定，所以 S2 起必须钉死（ADR 0001 D-9/D-13）。
    kv_cache_memory_bytes: int | None = None
    host: str = "127.0.0.1"
    port: int = 8000
    trace_dir: str = "artifacts/traces"
    config_path: Path | None = field(default=None, compare=False)

    @classmethod
    def load(cls, path: str | Path | None = None) -> "ServiceConfig":
        p = _resolve(str(path)) if path else REPO_ROOT / "conf/service/default.yaml"
        raw: dict[str, Any] = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        known = {f.name for f in cls.__dataclass_fields__.values()} - {"config_path"}
        unknown = set(raw) - known
        if unknown:
            # 拼错键名是最常见的静默错误来源，直接炸掉而不是忽略
            raise ValueError(f"未知配置项 {sorted(unknown)}（{p}）")
        cfg = cls(**raw)
        cfg.model = str(_resolve(cfg.model))
        cfg.config_path = p
        return cfg

    def engine_kwargs(self) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "model": self.model,
            "dtype": self.dtype,
            "gpu_memory_utilization": self.gpu_memory_utilization,
            "max_model_len": self.max_model_len,
            "max_num_batched_tokens": self.max_num_batched_tokens,
            "max_num_seqs": self.max_num_seqs,
            "enable_prefix_caching": self.enable_prefix_caching,
            "enable_chunked_prefill": self.enable_chunked_prefill,
            "disable_log_stats": self.disable_log_stats,
            "seed": self.seed,
            "trust_remote_code": self.trust_remote_code,
        }
        if self.kv_cache_memory_bytes is not None:
            # 只在显式给了值时才传：None 与"不传"在 vLLM 里等价，
            # 但传 None 会让 /info 里出现一个看似"配置过"的字段。
            kw["kv_cache_memory_bytes"] = self.kv_cache_memory_bytes
        return kw

    def trace_path(self) -> Path:
        return _resolve(self.trace_dir)
