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
        return {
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

    def trace_path(self) -> Path:
        return _resolve(self.trace_dir)
