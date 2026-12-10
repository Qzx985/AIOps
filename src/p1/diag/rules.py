"""S4 阈值规则诊断：把"一个 run 的请求记录"变成"若干条告警"。

## 这一层做什么、不做什么

做：按预注册的窗口切分 → 在每个窗里算三条判据的值 → 超阈就产一条 incident 候选
    → 同一规则的连续窗口合并成一个事件 → 每条 incident 带能 join 回 `requests` 的 request_id。

不做：
  - 不定阈值。阈值只从 `conf/slo_v3.yaml::alerts` 读（B.10 预注册，看过数据不许改）。
  - 不算指标。派生量一律走 `p1.metrics.timing`（B.8，公式只有一处）。
  - 不读根因。本文件不知道也不许知道某次变更是不是故障（B.12）；
    它只看得见 `requests` 表里发生了什么，以及 `config_changes` 这种真实运维也看得见的东西。

## 三个刻意的口径选择

**1) 窗口非重叠，从稳态窗起点起算，残窗不评。**
   边界只有一处定义（`timing.steady_window_start_ns`），不另起一套。
   末窗通常是残窗（90 s 的 run 扣掉 discard 后剩 84 s → 5 个整窗 + 1 个 9 s 残窗），
   它的样本按比例就少、p95 方差与整窗不同，**不评、也不进误报率分母**。
   这不是挑数据：残窗里到底有没有故障，代码同样不知道；排除规则在跑数据前就写在
   `conf/slo_v3.yaml::detection` 里（15 s / non_overlapping / 窗内样本 < 20 判"判不了"）。

**2) 窗口归属看 `planned_ns`，不看 `arrived_ns`。**
   窗口是"负载计划"的属性（PLAN §7 v2 同一条理由）。用实际到达会让 client_lag 的
   抖动把请求挪到隔壁窗。没有 planned_ns 的行（warmup、手工请求）直接不入窗。

**3) `client_overflow` 不进分母。**
   B.9：它是负载器自己的在飞上限丢了请求，请求根本没发出去，谈不上"提交"。
   把它算进 error_rate 会把"测量工具撑不住"记成"服务不行"——正是 C 红线想避免的误判。

## 关于 detected_at_ns

schema 的 `CHECK (detected_at_ns >= window_end_ns)` 强制它不早于窗口结束。
本实现按**"窗口关闭即评估"**落：`detected_at_ns = window_end_ns`。
理由与代价都写在这里，不许含糊：

- 这是本项目的**真实检测形态**——每个窗口关闭后跑一次批量评估，不是流式。
  所以检测延迟在这一层恒为 0，`detector_lag` 这个数没有信息量（ADR 0005 D-26 已说明）。
- 真正有意义的 MTTD 是 `onset_to_detect = detected_at - fault_onset`，
  而 `fault_onset` 只存在 `eval/ground_truth/`，由 `eval/` 下程序 join 现算。
- 不写 `now_ns()`：`perf_counter_ns()` 是 per-VM 单调钟，WSL 重启会归零（陷阱 3）。
  拿评估时刻当 detected_at，会得到一个与 run 时刻不可比的数，比"等于窗口结束"更假。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from p1.metrics import timing
from p1.observe import db as obsdb
from p1.observe.writer import IncidentRow, incident_row

# 一条 incident 的 evidence 里最多列多少个 request_id。
# 上限存在的理由不是省空间，是"证据要能被人读"：列 3,000 个 id 等于没给证据。
MAX_EVIDENCE_IDS = 200


@dataclass(frozen=True)
class Rule:
    name: str
    metric: str
    comparator: str
    threshold: float
    window_s: float
    severity: str
    note: str = ""

    def breached(self, value: float) -> bool:
        return _compare(value, self.comparator, self.threshold)


def _compare(value: float, op: str, thr: float) -> bool:
    if op == ">":
        return value > thr
    if op == ">=":
        return value >= thr
    if op == "<":
        return value < thr
    if op == "<=":
        return value <= thr
    raise ValueError(f"未知比较符 {op!r}")


def load_rules(path: Any = None) -> tuple[list[Rule], dict[str, Any]]:
    """从 conf/slo_v*.yaml 读规则与检测口径。

    只认 `preregistered: true` 的文件。**默认读当前版本 v3**：
    - v1 有一条是死规则（引擎侧 queue_wait 实测 p95 ≤1.5 ms，阈值 50 ms），
      照 v1 跑会一条告警都产不出来，然后被误当成"代码写错了"（交接单 §5 第 1 条）；
    - v2 的 short.ttft 阈值 250 ms 是拿**整段 run** 的 p95 定标，却被用在 **15 s 窗**上，
      口径不对，pilot 里 4/4 个 run 都在故障前误报（slo_v3.yaml 的 alerts[0].note）。
    v1/v2 都保留作历史物证，不删、不改。
    """
    import yaml  # noqa: PLC0415

    from pathlib import Path

    if path is None:
        path = obsdb.REPO_ROOT / "conf/slo_v3.yaml"
    p = Path(path)
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not raw.get("preregistered"):
        raise ValueError(f"{p} 未标 preregistered: true，不许拿它当判据来源（B.10）")
    det = raw.get("detection") or {}
    rules = [
        Rule(name=a["name"], metric=a["metric"], comparator=a["comparator"],
             threshold=float(a["threshold"]),
             window_s=float(a.get("window_s", det.get("window_s", 15))),
             severity=a.get("severity", "warn"), note=" ".join((a.get("note") or "").split()))
        for a in raw.get("alerts", [])
    ]
    if not rules:
        raise ValueError(f"{p} 里没有 alerts")
    return rules, det


# ============================================================================
# 窗口与指标
# ============================================================================


@dataclass
class Window:
    index: int
    start_ns: int
    end_ns: int
    partial: bool

    @property
    def length_s(self) -> float:
        return (self.end_ns - self.start_ns) / timing.NS_PER_S


def build_windows(run_t0_ns: int | None, discard_start_s: float, duration_s: float,
                  window_s: float) -> list[Window]:
    """非重叠窗。起点 = 稳态窗起点（PLAN §7 v2），末窗若不是整窗则标 partial。"""
    start = timing.steady_window_start_ns(run_t0_ns, discard_start_s)
    if start is None:
        raise ValueError("run 没有 load_t0_ns，无法定稳态窗起点（历史 v1 run 才会这样）")
    end_limit = run_t0_ns + int(round(duration_s * timing.NS_PER_S))
    span = int(round(window_s * timing.NS_PER_S))
    out: list[Window] = []
    i = 0
    while start + i * span < end_limit:
        lo = start + i * span
        hi = min(lo + span, end_limit)
        out.append(Window(index=i, start_ns=lo, end_ns=hi,
                          partial=(hi - lo) < 0.9 * span))
        i += 1
    return out


@dataclass
class Sample:
    """一条请求在该窗里的可用观测。字段全部来自 timing.derive，不另算。"""
    request_id: str
    prompt_class: str
    status: str
    ttft_ms: float | None
    queue_wait_ms: float | None
    submitted: bool


def collect_samples(conn: Any, run_id: str) -> list[tuple[int, Sample]]:
    """读一个 run 的全部非 warmup 请求 → (planned_ns, Sample)。

    planned_ns 为 None 的行（不经负载器的请求）在这里就被丢掉：窗口是负载的属性，
    没有计划时刻的请求无法归窗，硬塞进某个窗等于编造它属于哪一段。
    """
    rows = conn.execute(
        """SELECT request_id, planned_ns, arrived_ns, enqueued_ns, processing_start_ns,
                  first_token_ns, finish_ns, prompt_class, output_tokens, status
             FROM requests
            WHERE run_id = ? AND is_warmup = 0 AND planned_ns IS NOT NULL""",
        (run_id,),
    ).fetchall()
    out: list[tuple[int, Sample]] = []
    for r in rows:
        d = timing.derive(dict(r))
        out.append((int(r["planned_ns"]), Sample(
            request_id=str(r["request_id"]),
            prompt_class=str(r["prompt_class"]),
            status=str(r["status"]),
            ttft_ms=d["ttft_ms"],
            queue_wait_ms=d["queue_wait_ms"],
            # B.9：client_overflow 不算提交（请求根本没发出去）
            submitted=str(r["status"]) != "client_overflow",
        )))
    out.sort(key=lambda kv: kv[0])
    return out


def _values_for(metric: str, samples: Sequence[Sample]) -> list[tuple[str, float]]:
    """某个判据在窗内的 (request_id, 值) 列表。拿不到值的行不参与（不补 0）。"""
    if metric == "short.ttft_ms.p95":
        return [(s.request_id, s.ttft_ms) for s in samples
                if s.prompt_class == "short" and s.status == "success"
                and s.ttft_ms is not None]
    if metric == "service.queue_wait_ms.p95":
        return [(s.request_id, s.queue_wait_ms) for s in samples
                if s.status == "success" and s.queue_wait_ms is not None]
    if metric == "requests.error_rate":
        # 误差率不是"每条一个值"，是窗内的一个比例。用 0/1 标记参与，便于复用同一条路径。
        submitted = [s for s in samples if s.submitted]
        return [(s.request_id, 0.0 if s.status == "success" else 1.0) for s in submitted]
    raise ValueError(f"未知 metric {metric!r}（只支持 slo_v3.yaml 里那三个）")


def window_metric(metric: str, samples: Sequence[Sample]) -> tuple[float | None, int]:
    """窗内判据值 + 参与样本数。

    `requests.error_rate` 是比例（失败数 / 提交数，B.9 分母 = 提交数）；
    其余两个是 p95（`timing.pct`，最近秩法，不插值）。
    """
    pairs = _values_for(metric, samples)
    if not pairs:
        return None, 0
    vals = [v for _, v in pairs]
    if metric == "requests.error_rate":
        return round(sum(vals) / len(vals), 6), len(vals)
    return timing.pct(vals, 0.95), len(vals)


# ============================================================================
# 诊断
# ============================================================================


@dataclass
class WindowReport:
    """一个窗的全部判据值。给 CLI 打表，也给"判不了"留痕。"""
    window: Window
    n_submitted: int
    metrics: dict[str, dict[str, Any]] = field(default_factory=dict)


def evaluate_run(store: obsdb.ObsDB, run_id: str, rules: Sequence[Rule],
                 det: dict[str, Any]) -> tuple[list[WindowReport], list[IncidentRow]]:
    """核心：一个 run → 窗报表 + incident 行（已做事件合并）。

    返回值都是"待落库"的纯数据，本函数不写库——写库由调用方决定，
    这样 `--dry-run` 与真写走同一条计算路径，不会出现"看到的和写进去的不一样"。
    """
    run = store.conn.execute(
        "SELECT run_id, load_t0_ns, discard_start_s, duration_s FROM runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if run is None:
        raise KeyError(f"库里没有 run_id={run_id}")
    if run["load_t0_ns"] is None:
        raise ValueError(f"{run_id} 缺 load_t0_ns，窗口无从起算")

    window_s = float(det.get("window_s", 15))
    min_n = int(det.get("min_samples_per_window", 1))
    windows = build_windows(int(run["load_t0_ns"]), float(run["discard_start_s"] or 0.0),
                            float(run["duration_s"]), window_s)
    samples = collect_samples(store.conn, run_id)

    # 按窗分桶（一次遍历，samples 已按 planned_ns 升序）
    buckets: dict[int, list[Sample]] = {w.index: [] for w in windows}
    for planned_ns, s in samples:
        for w in windows:
            if w.start_ns <= planned_ns < w.end_ns:
                buckets[w.index].append(s)
                break

    reports: list[WindowReport] = []
    incidents: list[IncidentRow] = []
    for w in windows:
        bucket = buckets[w.index]
        rep = WindowReport(window=w,
                           n_submitted=sum(1 for s in bucket if s.submitted))
        for rule in rules:
            value, n = window_metric(rule.metric, bucket)
            verdict = "判不了" if (value is None or n < min_n) else (
                "越线" if rule.breached(value) else "正常")
            rep.metrics[rule.name] = {"value": value, "n": n, "verdict": verdict,
                                      "threshold": rule.threshold,
                                      "min_n": min_n}
            if verdict != "越线":
                continue
            if w.partial:
                # 残窗能算出值，但不进判定：它的样本数按比例就少，
                # 拿它和整窗的 p95 并列会得到一个不可比的数字（见模块开头第 1 条）。
                rep.metrics[rule.name]["verdict"] = "残窗不评"
                continue
            incidents.append(_make_incident(
                run_id, w, rule, value=float(value), n=n, bucket=bucket, det=det))
        reports.append(rep)

    merged = merge_events(incidents)
    return reports, merged


def _make_incident(run_id: str, w: Window, rule: Rule, *, value: float, n: int,
                   bucket: Sequence[Sample], det: dict[str, Any]) -> IncidentRow:
    """一条告警 + 能 join 回 requests 的证据。

    `affected_request_ids` 取**窗内越过阈值的那部分请求**：
    p95 类取"值 > 阈值"的（它们就是拖高 p95 的那几条），
    error_rate 类取所有非 success 的。上限 MAX_EVIDENCE_IDS，超了标明截断——
    截断要写出来，否则"证据只有 200 条"会被误读成"只有 200 条受影响"。
    """
    pairs = _values_for(rule.metric, bucket)
    if rule.metric == "requests.error_rate":
        hit = [(rid, v) for rid, v in pairs if v > 0]
        key = lambda kv: kv[0]  # noqa: E731  按 id 稳定排序，便于逐位复核
    else:
        hit = [(rid, v) for rid, v in pairs if rule.breached(v)]
        key = lambda kv: (-kv[1], kv[0])  # noqa: E731  最差的在前
    hit.sort(key=key)
    truncated = len(hit) > MAX_EVIDENCE_IDS
    shown = hit[:MAX_EVIDENCE_IDS]

    evidence = {
        "window_index": w.index,
        "window_s": round(w.length_s, 3),
        "n_submitted": sum(1 for s in bucket if s.submitted),
        "n_samples": n,
        "metric": rule.metric,
        "comparator": rule.comparator,
        "threshold": rule.threshold,
        "observed": round(value, 6),
        # 证据主体：必须能在 requests 表里按 (run_id, request_id) join 到（C 红线）
        "affected_request_ids": [rid for rid, _ in shown],
        "affected_values": [round(v, 3) for _, v in shown],
        "n_affected": len(hit),
        "truncated": truncated,
        "threshold_source": "conf/slo_v3.yaml#alerts",
        # 检测形态：窗口关闭即评估，不是流式。detector_lag 恒为 0，没有信息量。
        "detector": "window_close",
        "rule_note": rule.note[:400],
    }
    return incident_row(
        incident_id=f"{run_id}:{rule.name}:w{w.index:03d}",
        run_id=run_id,
        window_start_ns=w.start_ns,
        window_end_ns=w.end_ns,
        detected_at_ns=w.end_ns,          # 见模块开头；CHECK 要求 >= window_end
        rule_name=rule.name,
        metric=rule.metric,
        comparator=rule.comparator,
        threshold=rule.threshold,
        observed_value=round(value, 6),
        severity=rule.severity,
        event_key=event_key(run_id, rule.name),
        evidence=evidence,
    )


def event_key(run_id: str, rule_name: str) -> str:
    """同一 run 同一规则的连续告警 = 一个事件。

    不含窗口号：窗口号进 key 就永远合并不了。
    不含类别/根因：本层不知道那是故障（B.12）。
    """
    return f"{run_id}|{rule_name}"


def merge_events(incidents: Sequence[IncidentRow]) -> list[IncidentRow]:
    """把同一 event_key 且窗口相邻的告警并成一个事件：后续行 `merged_into` 指首条。

    为什么仍然全部写进库而不是只留首条：每一条对应一个窗口的证据（request_id 列表）。
    只留首条会丢掉"事件持续了几个窗、每个窗谁受影响"。合并的语义是
    "这几行是同一个事件"，不是"这几行作废"。
    """
    ordered = sorted(incidents, key=lambda r: (r.event_key or "", r.window_start_ns))
    out: list[IncidentRow] = []
    head_by_key: dict[str, IncidentRow] = {}
    last_end: dict[str, int] = {}

    for row in ordered:
        key = row.event_key or ""
        head = head_by_key.get(key)
        adjacent = last_end.get(key) is not None and row.window_start_ns == last_end[key]
        if head is not None and adjacent:
            out.append(_with_merged(row, head.incident_id))
        else:
            head_by_key[key] = row
            out.append(row)
        last_end[key] = row.window_end_ns
    return out


def _with_merged(row: IncidentRow, head_id: str) -> IncidentRow:
    ev = json.loads(row.evidence_json)
    ev["merged_from_window"] = ev.get("window_index")
    return incident_row(
        incident_id=row.incident_id, run_id=row.run_id,
        window_start_ns=row.window_start_ns, window_end_ns=row.window_end_ns,
        detected_at_ns=row.detected_at_ns, rule_name=row.rule_name,
        metric=row.metric, comparator=row.comparator, threshold=row.threshold,
        observed_value=row.observed_value, severity=row.severity,
        event_key=row.event_key, merged_into=head_id, evidence=ev,
    )


# ============================================================================
# 落库后的自检
# ============================================================================


def verify_evidence_joinable(conn: Any, run_id: str) -> dict[str, Any]:
    """G4 判据"告警能指到 request_id"的机器检查（C 红线：追不回的数字不许写）。

    逐条 incident 把 evidence 里的 request_id 拿到 requests 表里 join，
    任何一条 join 不到就算失败——不是警告，是失败。
    """
    rows = conn.execute(
        "SELECT incident_id, evidence_json FROM incidents WHERE run_id=?", (run_id,)
    ).fetchall()
    checked = missing = total_ids = 0
    bad: list[str] = []
    for r in rows:
        ev = json.loads(r["evidence_json"])
        ids: Iterable[str] = ev.get("affected_request_ids", [])
        for rid in ids:
            total_ids += 1
            hit = conn.execute(
                "SELECT 1 FROM requests WHERE run_id=? AND request_id=?",
                (run_id, rid)).fetchone()
            if hit is None:
                missing += 1
                if len(bad) < 10:
                    bad.append(f"{r['incident_id']} -> {rid}")
        checked += 1
    return {"incidents": checked, "request_ids": total_ids,
            "missing": missing, "examples": bad}
