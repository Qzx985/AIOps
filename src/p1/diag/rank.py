"""S5 归因第二层：窗级协变量 → 候选根因排序 → 一条 `diagnoses` 行。

## 这一层做什么、不做什么

做：读 `conf/s5.yaml::attribution.scoring` 的 term 与权重 → 对每个**事件头**算四个候选
    根因的分数 → 取最高分（>= 0.50）作为 `primary_cause` → 拼出能把每个判定追回
    `request_id` / `batch_id` 的证据。

不做：
  - 不发明权重。所有权重与阈值只从 yaml 读；本模块一个魔数都不留（B.10）。
  - 不读标签。看不到哪一类故障被注入，也看不到 onset（B.12）。
  - 不按 run_id 分支（`f-arrival-*` 前缀泄漏类别，S4 §8 第 5 条）。
  - 不做处置。那是 S6 的事。

## 三个刻意的口径

**1) 打分是加性的，不是拟合的。**
每条 cause 的分数 = 触发 term 的带符号权重之和，clamp 到 [0,1]。`ranked_json` 里
逐条列出"哪个 term 触发了、值是多少、加了多少分"，所以"为什么判成 arrival"
永远能回答成一句可核对的话，而不是一个概率。

**2) 拿不到的协变量不计分，也不当成"正常"。**
`cov` 里为 None 的项记进 `unavailable_terms`。把它当成"没触发"等于把"没数据"
说成"有反证"，那是 B.13 禁止的那类假装。

**3) `primary_cause` 允许为空，且这不是失败。**
最高分 < 0.50 就写 NULL。G5 明确要求一个"证据不足排不出首位"的真实案例；
表结构注释也是为它准备的。为了凑一个答案而降低门槛，等于把诚实结论换成假结论。

## 关于 created_at_ns

写 `window_end_ns`，不是 `now_ns()`。理由：同一份输入重跑必须得到**逐字相同**的行
（`engine_version` 也是为此存在）。`perf_counter_ns()` 是 per-VM 单调钟，WSL 重启归零
（交接单陷阱 3），拿它当"创建时刻"会让同一份数据两次落库的 diagnosis_id 相同、
内容却因为时间戳不同而不等——那 `--replace` 就失去意义。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Sequence

from p1.diag import attrib
from p1.observe.writer import DiagnosisRow, diagnosis_row

# 归因规则版本。改规则 = 改版本号；diagnosis_id 含它，所以旧行不会被静默覆盖。
ENGINE_VERSION = "s5-rules-1"


# ============================================================================
# term 判定
# ============================================================================


def eval_term(term: dict[str, Any], cov: dict[str, Any]) -> bool | None:
    """term 是否触发。返回 None = 该协变量拿不到（不计分，见模块开头第 2 条）。"""
    v = cov.get(term["covariate"])
    if v is None:
        return None
    op, val = term["op"], term.get("value")
    if op == "is_true":
        return bool(v)
    if op == "is_false":
        return not bool(v)
    if op == "between":
        lo, hi = val
        return lo <= float(v) <= hi
    if op == "abs_lt":
        return abs(float(v)) < float(val)
    if op == ">=":
        return float(v) >= float(val)
    if op == ">":
        return float(v) > float(val)
    if op == "<=":
        return float(v) <= float(val)
    if op == "<":
        return float(v) < float(val)
    raise ValueError(f"未知比较符 {op!r}（conf/s5.yaml::scoring.terms）")


@dataclass
class CauseScore:
    cause: str
    score: float
    fired: list[dict[str, Any]] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"cause": self.cause, "score": round(self.score, 6),
                "fired_terms": self.fired, "unavailable_terms": self.unavailable}


@dataclass
class WindowVerdict:
    window_index: int
    ranked: list[CauseScore]
    primary: str | None
    confidence: float | None
    min_score: float

    def to_json(self) -> dict[str, Any]:
        return {"window_index": self.window_index,
                "primary_cause": self.primary,
                "confidence": None if self.confidence is None else round(self.confidence, 6),
                "min_score": self.min_score,
                "ranked": [c.to_json() for c in self.ranked]}


def score_window(feats: attrib.RunFeatures, window_index: int,
                 spec: dict[str, Any]) -> WindowVerdict:
    """一个窗 → 四类根因的分数与判定。纯计算，不写库。"""
    scoring = spec["attribution"]["scoring"]
    terms = scoring["terms"]
    order = list(scoring["decision"]["tie_break_order"])
    min_score = float(scoring["decision"]["primary_cause_min_score"])
    cov = feats.window(window_index).cov

    scores: list[CauseScore] = []
    for cause in order:
        weights = scoring["weights"][cause]
        total = 0.0
        cs = CauseScore(cause=cause, score=0.0)
        for term_key, weight in weights.items():
            hit = eval_term(terms[term_key], cov)
            if hit is None:
                cs.unavailable.append(term_key)
                continue
            if hit:
                total += float(weight)
                cs.fired.append({"term": term_key, "weight": float(weight),
                                 "value": cov.get(terms[term_key]["covariate"])})
        cs.score = min(1.0, max(0.0, total))
        scores.append(cs)

    # 按分数降序，同分按预注册顺序（稳定，不靠 dict 顺序）
    scores.sort(key=lambda c: (-c.score, order.index(c.cause)))
    top = scores[0]
    primary = top.cause if top.score >= min_score else None
    return WindowVerdict(window_index=window_index, ranked=scores, primary=primary,
                         confidence=top.score if primary else None, min_score=min_score)


# ============================================================================
# 诊断行
# ============================================================================


def diagnose_window(feats: attrib.RunFeatures, window_index: int, spec: dict[str, Any],
                    *, incident_id: str, rule_name: str, observed: float) -> DiagnosisRow:
    """一个事件头 → 一条 `diagnoses` 行。

    `incident_id` 由调用方给：诊断的对象是"事件"，同一事件里被合并的行不重复出诊断。
    """
    w = feats.window(window_index)
    verdict = score_window(feats, window_index, spec)
    top = verdict.ranked[0]

    # 归因到"并发下调"时，必须指名是哪个键；其余情况不指名任何键。
    attributed = ["max_num_seqs"] if verdict.primary == "concurrency_limit_drop" else []
    observed_keys = list(w.ids.get("config_change_keys") or [])
    if feats.policy != "budget" and "token_budget" in attributed:
        # conf/s5.yaml::ablation.unrelated_change.guard：fcfs 路径上它不参与决策，
        # 把它当根因就是"窗口里有变更 → 归因到变更"的陷阱。
        raise AssertionError(
            f"{feats.run_id} w{window_index:03d}: fcfs 路径上不许把 token_budget 当归因对象")

    evidence = {
        "engine_version": ENGINE_VERSION,
        "rule_name": rule_name,
        "observed_value": round(float(observed), 6),
        "window": w.to_json(),
        "baseline": {"windows": feats.baseline_windows, "stats": feats.baseline_stats},
        "covariates": w.cov,
        "decided_by": {
            "primary_cause": verdict.primary,
            "min_score": verdict.min_score,
            "top_score": round(top.score, 6),
            "tie_break_order": [c.cause for c in verdict.ranked],
            "unavailable_terms": top.unavailable,
        },
        "attributed_config_keys": attributed,
        "observed_config_keys": observed_keys,
        # C 红线：证据必须能指回原始行
        "pointers": {
            "request_ids": _dedup(
                w.ids.get("slowest_queue_ids", []) + w.ids.get("slowest_ttft_ids", [])
                + w.ids.get("planned_request_ids", []) + w.ids.get("long_request_ids", [])),
            "batch_ids": _dedup(w.ids.get("batch_ids", [])),
        },
    }
    ranked = [c.to_json() for c in verdict.ranked]
    notes = _notes(feats, verdict, window_index)

    return diagnosis_row(
        diagnosis_id=f"{incident_id}|{ENGINE_VERSION}",
        incident_id=incident_id,
        created_at_ns=w.end_ns,          # 语义时刻 = 窗口关闭（见模块开头）
        engine_version=ENGINE_VERSION,
        primary_cause=verdict.primary,
        confidence=verdict.confidence,
        ranked=ranked,
        evidence=evidence,
        notes=notes,
        causes=[c.cause for c in verdict.ranked],
    )


def _dedup(seq: Sequence[str]) -> list[str]:
    seen: dict[str, None] = {}
    for x in seq:
        seen.setdefault(str(x), None)
    return list(seen)


def _notes(feats: attrib.RunFeatures, verdict: WindowVerdict, window_index: int) -> str:
    if verdict.primary is None:
        top = verdict.ranked[0]
        return (f"证据不足：最高分 {top.score:.2f}（{top.cause}）< "
                f"{verdict.min_score:.2f}，排不出首位。")
    top = verdict.ranked[0]
    second = verdict.ranked[1]
    return (f"{verdict.primary} 得分 {top.score:.2f}，次高 {second.cause} "
            f"{second.score:.2f}（差 {top.score - second.score:.2f}）；"
            f"触发 {len(top.fired)} 个 term。")


# ============================================================================
# 批量
# ============================================================================


def head_incidents(conn: Any, run_id: str) -> list[Any]:
    """一个 run 的**事件头**告警（`merged_into IS NULL`）。

    同一事件里被合并的行不重复诊断：诊断的对象是"一件事"，不是"每个窗口一条"。
    窗口号仍然进证据——它是这条判定看到的那 15 s。
    """
    return conn.execute(
        """SELECT incident_id, rule_name, observed_value, window_start_ns,
                  window_end_ns, severity
             FROM incidents
            WHERE run_id = ? AND merged_into IS NULL
         ORDER BY window_start_ns, incident_id""",
        (run_id,),
    ).fetchall()


def window_index_of(feats: attrib.RunFeatures, window_end_ns: int) -> int:
    for w in feats.windows:
        if w.end_ns == window_end_ns:
            return w.index
    raise KeyError(f"{feats.run_id}: 没有以 {window_end_ns} 结束的窗")


def diagnose_run(store: Any, run_id: str, spec: dict[str, Any] | None = None) -> list[DiagnosisRow]:
    spec = spec or attrib.load_spec()
    feats = attrib.extract_run(store, run_id, spec)
    out: list[DiagnosisRow] = []
    for inc in head_incidents(store.conn, run_id):
        idx = window_index_of(feats, int(inc["window_end_ns"]))
        out.append(diagnose_window(
            feats, idx, spec, incident_id=str(inc["incident_id"]),
            rule_name=str(inc["rule_name"]), observed=float(inc["observed_value"])))
    return out
