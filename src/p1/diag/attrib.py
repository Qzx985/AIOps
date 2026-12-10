"""S5 归因第一层：把一个 run 的观测变成"每个窗的协变量表"。

## 这一层做什么、不做什么

做：按 `rules.build_windows` 的同一套窗口切分 → 从 `requests` / `batches` /
    `config_changes` 里算出 `conf/s5.yaml::attribution.covariates` 列出的那些量
    → 每个量都带能 join 回 `requests` / `batches` 的 id。

不做：
  - **不读 ground truth**（B.12）。本模块不知道哪一类故障被注入，也不知道 onset。
  - **不读 manifest 的 phases**。`phases[i].start_s` 就是 onset（PLAN §7 把它定义为
    根因标签），读它等于读答案。只读 `runs` 的静态列（policy / duration /
    discard / load_t0 / prompt_mix / arrival_rate_rps 基座值）。
  - **不按 run_id 分支**。`f-arrival-*` 前缀泄漏类别（S4 §8 第 5 条），
    本模块对 run_id 的唯一用途是 `WHERE run_id = ?`。
  - 不打分、不排序、不落库。那是 `rank.py` 与 `writer.diagnosis_row` 的事。

## 基线为什么是固定的 w0/w1

`conf/s5.yaml::attribution.baseline`：基线 = 稳态窗起点的前两个整窗，固定锚点。
用滑动窗（"前 2 窗"）会让 w3 的基线里含已故障的 w2 —— 症状被跟着走的基线吃掉，
第二、三个窗反而判不出来。固定锚点的前提（w0/w1 正常）由预注册的
`discard_start_s` 保证：丢弃 6 s 就是丢弃冷启动堆积段。

代价写在 ADR 0006 §3：若某个 run 的 w0/w1 本身偏热（`f-len-s102` 的 w0 就是），
基线会把"热"当正常。这个代价在 S5 数据里真实出现过，报告里不许藏。

w0/w1 自身没有更早的窗 → 退化为"与自身比"，比值恒 1.0（`fallback: self`）。
宁可在那两窗说"证据不足"，也不许拿一个不存在的基线造出根因。

## 为什么"拿不到"是 None 而不是 0

B.13：拿不到的量写进 `known_gaps`，不估算、不补 0。协变量为 None 时，
打分层（`rank.py`）不计该项分，而不是把它当成"处于正常水平"——
后者会让"没数据"伪装成"有反证"。
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from p1.diag import rules as dg
from p1.metrics import timing
from p1.observe import db as obsdb

SPEC_PATH_NAME = "conf/s5.yaml"

# 每个窗在证据里最多带多少个 id。理由同 rules.MAX_EVIDENCE_IDS：
# 列 3,000 个 id 等于没给证据；这里更小，因为协变量证据是"举几条给人看"，
# 不是"列出全部受影响请求"（后者已经在 incidents.evidence_json 里了）。
MAX_IDS = 8


# ============================================================================
# 预注册规格
# ============================================================================


def load_spec(path: str | Path | None = None) -> dict[str, Any]:
    """读 `conf/s5.yaml`，并挡掉"拿未预注册的文件当判据"这种错误（B.10）。"""
    import yaml  # noqa: PLC0415

    p = Path(path) if path is not None else obsdb.REPO_ROOT / SPEC_PATH_NAME
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not raw.get("preregistered"):
        raise ValueError(f"{p} 未标 preregistered: true，不许当判据来源（B.10）")
    att = raw.get("attribution") or {}
    causes = [c["key"] for c in att.get("cause_vocabulary") or []]
    if not causes:
        raise ValueError(f"{p} 没有 cause_vocabulary")
    scoring = att.get("scoring") or {}
    terms, weights = scoring.get("terms") or {}, scoring.get("weights") or {}
    if not terms or not weights:
        raise ValueError(f"{p} 缺 scoring.terms / scoring.weights")
    used: set[str] = set()
    for cause, w in weights.items():
        if cause not in causes:
            raise ValueError(f"{p}: 权重表里的 {cause!r} 不在词表里")
        used |= set(w)
    undefined = used - set(terms)
    if undefined:
        raise ValueError(f"{p}: 权重引用了未定义的 term {sorted(undefined)}")
    declared = {c["key"] for c in att.get("covariates") or []}
    missing = {t["covariate"] for t in terms.values()} - declared
    if missing:
        raise ValueError(f"{p}: term 引用了未登记的协变量 {sorted(missing)}")
    return raw


# ============================================================================
# 窗口特征
# ============================================================================


@dataclass
class WindowFeatures:
    """一个窗的协变量 + 能指回原始行的 id。

    `cov` 的键就是 `conf/s5.yaml::attribution.covariates[*].key`，值可能是 None
    （拿不到，B.13）。`ids` 按"这个量由哪些行算出来的"组织，供 C 红线追溯。
    """

    index: int
    start_ns: int
    end_ns: int
    partial: bool
    n_planned: int
    n_submitted: int
    cov: dict[str, Any] = field(default_factory=dict)
    ids: dict[str, list[str]] = field(default_factory=dict)

    @property
    def length_s(self) -> float:
        return (self.end_ns - self.start_ns) / timing.NS_PER_S

    def to_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "partial": self.partial,
            "length_s": round(self.length_s, 3),
            "n_planned": self.n_planned,
            "n_submitted": self.n_submitted,
            "cov": {k: (None if v is None else round(v, 6) if isinstance(v, float) else v)
                    for k, v in self.cov.items()},
            "ids": self.ids,
        }


@dataclass
class RunFeatures:
    run_id: str
    policy: str
    prompt_mix: str
    arrival_rate_rps: float          # manifest 顶层的基座值，不含相位（见模块开头）
    baseline_windows: list[int]
    windows: list[WindowFeatures]
    baseline_stats: dict[str, Any] = field(default_factory=dict)

    def window(self, index: int) -> WindowFeatures:
        for w in self.windows:
            if w.index == index:
                return w
        raise KeyError(f"{self.run_id} 没有 w{index:03d}")

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id_sha": None,      # 故意不填：盲化由 eval/ 做（conf/s5.yaml::blinding）
            "policy": self.policy,
            "prompt_mix": self.prompt_mix,
            "baseline_windows": self.baseline_windows,
            "windows": [w.to_json() for w in self.windows],
        }


# ============================================================================
# 抽取
# ============================================================================


def _median(vals: Sequence[float | None]) -> float | None:
    clean = [v for v in vals if v is not None]
    return statistics.median(clean) if clean else None


def _batches_in_window(conn: Any, run_id: str, lo: int, hi: int) -> list[Any]:
    return conn.execute(
        """SELECT batch_id, submit_ns, n_seqs, sum_prompt_tokens, max_prompt_tokens
             FROM batches WHERE run_id = ? AND submit_ns >= ? AND submit_ns < ?
         ORDER BY submit_ns""",
        (run_id, lo, hi),
    ).fetchall()


def _config_changes(conn: Any, run_id: str) -> list[Any]:
    return conn.execute(
        """SELECT ts_ns, config_key, old_value, new_value FROM config_changes
            WHERE run_id = ? ORDER BY ts_ns""",
        (run_id,),
    ).fetchall()


def _lowered_max_seqs(changes: Sequence[Any], lo: int, hi: int) -> list[Any]:
    """落在 [lo, hi) 内的 `max_num_seqs` 下调记录。

    `old_value` / `new_value` 在库里是 TEXT（不同键类型不同，schema 注释已说明），
    这里按数值比：解析失败就跳过——不猜。
    """
    out = []
    for c in changes:
        if str(c["config_key"]) != "max_num_seqs":
            continue
        if not (lo <= int(c["ts_ns"]) < hi):
            continue
        try:
            old, new = int(c["old_value"]), int(c["new_value"])
        except (TypeError, ValueError):
            continue
        if new < old:
            out.append(c)
    return out


def extract_run(store: obsdb.ObsDB, run_id: str,
                spec: dict[str, Any] | None = None) -> RunFeatures:
    """一个 run → 每窗协变量。纯读，不写库。

    窗口与样本收集**复用 `rules` 的实现**，不另写一套：窗口边界、`planned_ns` 归窗、
    B.9 的提交口径、`timing.derive` 的派生量，全部只有一个定义处（B.8）。
    这里的唯一新增是"跨窗的基线比较"与"批 / 配置维度"。
    """
    spec = spec or load_spec()
    att = spec["attribution"]
    # 窗口长度只从 slo_v3 的检测口径读（B.8：窗口边界只有一处定义）。
    # s5.yaml 不重定义窗口，它定义的是"在窗上算哪些协变量"。
    _rules, det = dg.load_rules()

    run = store.conn.execute(
        """SELECT run_id, load_t0_ns, discard_start_s, duration_s, policy,
                  prompt_mix, arrival_rate_rps
             FROM runs WHERE run_id = ?""",
        (run_id,),
    ).fetchone()
    if run is None:
        raise KeyError(f"库里没有 run_id={run_id}")
    if run["load_t0_ns"] is None:
        raise ValueError(f"{run_id} 缺 load_t0_ns，窗口无从起算")

    window_s = float(det.get("window_s", 15))
    windows = dg.build_windows(int(run["load_t0_ns"]), float(run["discard_start_s"] or 0.0),
                               float(run["duration_s"]), window_s)
    samples = dg.collect_samples(store.conn, run_id)
    changes = _config_changes(store.conn, run_id)

    prompt_rows = store.conn.execute(
        """SELECT request_id, planned_ns, prompt_class, prompt_tokens
             FROM requests
            WHERE run_id = ? AND is_warmup = 0 AND planned_ns IS NOT NULL
         ORDER BY planned_ns""",
        (run_id,),
    ).fetchall()
    prompt_by_window: dict[int, list[Any]] = {w.index: [] for w in windows}
    long_flags: dict[int, list[int]] = {w.index: [] for w in windows}
    for r in prompt_rows:
        pn = int(r["planned_ns"])
        for w in windows:
            if w.start_ns <= pn < w.end_ns:
                long_flags[w.index].append(1 if r["prompt_class"] == "long" else 0)
                prompt_by_window[w.index].append(r)
                break

    raw: dict[int, dict[str, Any]] = {}
    for w in windows:
        bucket = [s for planned_ns, s in samples if w.start_ns <= planned_ns < w.end_ns]
        submitted = [s for s in bucket if s.submitted]
        rows = prompt_by_window[w.index]
        toks = [int(r["prompt_tokens"]) for r in rows if r["prompt_tokens"] is not None]
        longs = [f for f in long_flags[w.index]]

        batches = _batches_in_window(store.conn, run_id, w.start_ns, w.end_ns)
        n_seqs = [int(b["n_seqs"]) for b in batches]
        btok = [int(b["sum_prompt_tokens"]) for b in batches]

        queue_p95, n_q = dg.window_metric(
            "service.queue_wait_ms.p95", bucket)

        lowered = _lowered_max_seqs(changes, w.start_ns - int(15 * timing.NS_PER_S), w.end_ns)
        in_window = [c for c in changes if w.start_ns <= int(c["ts_ns"]) < w.end_ns]

        raw[w.index] = {
            "rps": len(bucket) / w.length_s if w.length_s > 0 else None,
            "submitted_rps": len(submitted) / w.length_s if w.length_s > 0 else None,
            "long_share_pp": (100.0 * sum(longs) / len(longs)) if longs else None,
            "prompt_p95": timing.pct([float(t) for t in toks], 0.95),
            "batch_mean_n": (sum(n_seqs) / len(n_seqs)) if n_seqs else None,
            "batch_token_p95": timing.pct([float(t) for t in btok], 0.95),
            "queue_p95": queue_p95,
            "n_queue": n_q,
            "lowered": lowered,
            "in_window_changes": in_window,
            "_bucket": bucket,
            "_batches": batches,
            "_rows": rows,
        }

    baseline = [int(i) for i in att.get("baseline", {}).get("windows", [0, 1])]
    base_stats = {
        "rps": _median([raw[i]["rps"] for i in baseline if i in raw]),
        "submitted_rps": _median([raw[i]["submitted_rps"] for i in baseline if i in raw]),
        "long_share_pp": _median([raw[i]["long_share_pp"] for i in baseline if i in raw]),
        "prompt_p95": _median([raw[i]["prompt_p95"] for i in baseline if i in raw]),
        "batch_mean_n": _median([raw[i]["batch_mean_n"] for i in baseline if i in raw]),
        "batch_token_p95": _median([raw[i]["batch_token_p95"] for i in baseline if i in raw]),
    }

    def ratio(x: float | None, b: float | None) -> float | None:
        if x is None or b is None or b == 0:
            return None
        return x / b

    out: list[WindowFeatures] = []
    prev_queue: float | None = None
    for w in windows:
        r = raw[w.index]
        is_base = w.index in baseline
        # fallback: self → 与自身比，比值恒 1.0（见模块开头）
        cov = {
            "rps_ratio": 1.0 if is_base else ratio(r["rps"], base_stats["rps"]),
            "submitted_ratio": 1.0 if is_base else ratio(
                r["submitted_rps"], base_stats["submitted_rps"]),
            "long_share_delta_pp": (0.0 if is_base else
                                    None if (r["long_share_pp"] is None
                                             or base_stats["long_share_pp"] is None)
                                    else r["long_share_pp"] - base_stats["long_share_pp"]),
            "prompt_p95_ratio": 1.0 if is_base else ratio(
                r["prompt_p95"], base_stats["prompt_p95"]),
            "batch_size_ratio": 1.0 if is_base else ratio(
                r["batch_mean_n"], base_stats["batch_mean_n"]),
            "batch_token_p95": r["batch_token_p95"],
            "batch_token_p95_ratio": 1.0 if is_base else ratio(
                r["batch_token_p95"], base_stats["batch_token_p95"]),
            "queue_p95": r["queue_p95"],
            "queue_monotonic": (None if prev_queue is None or r["queue_p95"] is None
                                else bool(r["queue_p95"] > prev_queue)),
            "config_lowered_recent": bool(r["lowered"]),
            "config_flat": not r["in_window_changes"],
            "error_rate": _error_rate(r["_bucket"]),
        }
        prev_queue = r["queue_p95"]

        ids = {
            "planned_request_ids": [str(x["request_id"]) for x in r["_rows"]][:MAX_IDS],
            "slowest_queue_ids": [s.request_id for s in sorted(
                [s for s in r["_bucket"] if s.queue_wait_ms is not None],
                key=lambda s: -s.queue_wait_ms)[:MAX_IDS]],
            "slowest_ttft_ids": [s.request_id for s in sorted(
                [s for s in r["_bucket"] if s.ttft_ms is not None],
                key=lambda s: -s.ttft_ms)[:MAX_IDS]],
            "batch_ids": [str(b["batch_id"]) for b in r["_batches"][:MAX_IDS]],
            "long_request_ids": [str(x["request_id"]) for x in r["_rows"]
                                 if x["prompt_class"] == "long"][:MAX_IDS],
            "config_change_keys": [str(c["config_key"]) for c in r["in_window_changes"]],
        }
        out.append(WindowFeatures(
            index=w.index, start_ns=w.start_ns, end_ns=w.end_ns, partial=w.partial,
            n_planned=len(r["_bucket"]), n_submitted=sum(1 for s in r["_bucket"] if s.submitted),
            cov=cov, ids=ids))

    return RunFeatures(
        run_id=run_id, policy=str(run["policy"]), prompt_mix=str(run["prompt_mix"]),
        arrival_rate_rps=float(run["arrival_rate_rps"]),
        baseline_windows=baseline, windows=out,
        baseline_stats={k: v for k, v in base_stats.items()})


def _error_rate(bucket: Sequence[dg.Sample]) -> float | None:
    """失败数 / 提交数（B.9：client_overflow 不算提交）。

    S4 九组零失败 → 本轮恒 0，不携带信息（conf/s5.yaml::known_limits 第 1 条）。
    """
    submitted = [s for s in bucket if s.submitted]
    if not submitted:
        return None
    return sum(1 for s in submitted if s.status != "success") / len(submitted)


# ============================================================================
# 落盘（给人看的协变量表，不是指标库）
# ============================================================================


def features_to_json(feats: RunFeatures) -> str:
    return json.dumps(feats.to_json(), ensure_ascii=False, indent=2)
