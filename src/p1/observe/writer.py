"""把"一次观测"变成库里的行：provenance、行构造、契约校验。

分两层：
  - `db.py`  负责连接、schema、事务（怎么进库）
  - 本模块   负责"这一行该写什么"（进什么）

刻意不做的事：
  - 不算任何指标（公式在 p1.metrics.timing，B.8）
  - 不给缺失的量补默认值（B.7 / C 红线：不补 0、不估算）
  - 不在这里决定 run_id（由 manifest 决定，B.5）

关于 `done` 事件要带哪些字段：S1 第 2 步给服务端的 done 事件加了五个原始 ns
（arrived/enqueued/processing_start/first_token/finish）与 engine_metrics_s。
只加不改，S0 的验收脚本读的是派生 ms，不受影响。理由很直接：
B.7 要求五段真实落库，而 SSE 原先只回派生 ms —— 从派生值反推原始点是不可能的。
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from p1.observe.db import INCIDENT_COLUMNS, REPO_ROOT, REQUEST_COLUMNS, RunSpec

NS = ("arrived_ns", "enqueued_ns", "processing_start_ns", "first_token_ns", "finish_ns")


# ============================================================================
# provenance：这次 run 到底跑的是哪份代码 + 哪份配置
# ============================================================================


@dataclass(frozen=True)
class Provenance:
    git_commit: str
    git_dirty: int          # 0/1
    config_sha256: str
    dirty_files: tuple[str, ...] = ()


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return out.stdout.strip()


def config_sha256(repo: Path = REPO_ROOT) -> str:
    """conf/ 下所有文件的内容哈希（按相对路径排序，带路径名，防挪名相同内容）。

    为什么不用 git 的 blob 哈希：这个值要能回答"两次 run 的配置是不是同一份"，
    而答案不能依赖仓库状态（比如未提交的临时改动）。
    """
    h = hashlib.sha256()
    files = sorted(p for p in (repo / "conf").rglob("*") if p.is_file())
    for p in files:
        rel = p.relative_to(repo).as_posix().encode("utf-8")
        data = p.read_bytes()
        h.update(rel + b"\0" + str(len(data)).encode() + b"\0" + data + b"\0")
    return h.hexdigest()


def provenance(repo: Path = REPO_ROOT) -> Provenance:
    """取 git 提交号、脏标记、conf 哈希。

    仓库不干净时**不抛异常**，只把 git_dirty=1 记下来。理由：脏状态下的 run
    有时是必要的（调试），但必须留痕——报告里出现"来源不明的数字"才是灾难。
    真正拦人的闸门在 `make run`（B.11：conf/ 必须干净）。

    脏 = **已跟踪文件有改动**（`--untracked-files=no`）。未跟踪文件不算：
    跑完一个 run 会写出 results/<run_id>/summary.json，如果它让仓库变"脏"，
    下一个 run 就永远跑不动了。conf/ 下的未跟踪文件另有闸门单独挡
    （未入库的 manifest 等于没有预注册物证，见 p1.run.conf_dirty_files）。
    """
    commit = _git(repo, "rev-parse", "HEAD")
    status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    dirty_files = tuple(ln for ln in status.splitlines() if ln.strip())
    return Provenance(
        git_commit=commit,
        git_dirty=1 if dirty_files else 0,
        config_sha256=config_sha256(repo),
        dirty_files=dirty_files,
    )


def engine_version() -> str:
    """引擎版本进 runs 表（AGENT.md A.3：换版本即新的实验组）。"""
    try:
        import vllm  # noqa: PLC0415  —— 只有真正跑 GPU 的进程才需要

        return f"vllm {vllm.__version__}"
    except Exception:  # noqa: BLE001
        return "unknown"


def build_run_spec(
    *,
    run_id: str,
    policy: str,
    arrival_rate_rps: float,
    seed: int,
    prompt_mix: str,
    duration_s: float,
    manifest_path: str,
    model: str,
    model_revision: str,
    dtype: str,
    discard_start_s: float = 0.0,
    warmup_count: int = 0,
    notes: str | None = None,
    repo: Path = REPO_ROOT,
) -> RunSpec:
    prov = provenance(repo)
    mf = Path(manifest_path)
    if not mf.is_absolute():
        mf = repo / mf
    if not mf.exists():
        # 没有 manifest 的 run 不允许存在（B.5 一 run 一 manifest）
        raise FileNotFoundError(f"manifest 不存在：{mf}")
    return RunSpec(
        run_id=run_id,
        policy=policy,
        arrival_rate_rps=arrival_rate_rps,
        seed=seed,
        prompt_mix=prompt_mix,
        duration_s=duration_s,
        manifest_path=mf.relative_to(repo).as_posix() if mf.is_relative_to(repo) else str(mf),
        manifest_sha256=hashlib.sha256(mf.read_bytes()).hexdigest(),
        config_sha256=prov.config_sha256,
        git_commit=prov.git_commit,
        git_dirty=prov.git_dirty,
        model=model,
        model_revision=model_revision,
        engine_version=engine_version(),
        dtype=dtype,
        discard_start_s=discard_start_s,
        warmup_count=warmup_count,
        notes=notes,
    )


# ============================================================================
# 请求行
# ============================================================================


@dataclass(frozen=True)
class RequestRow:
    run_id: str
    request_id: str
    arrived_ns: int | None
    prompt_class: str
    max_tokens: int
    status: str
    planned_ns: int | None = None
    sent_ns: int | None = None
    enqueued_ns: int | None = None
    processing_start_ns: int | None = None
    first_token_ns: int | None = None
    finish_ns: int | None = None
    prompt_tokens: int | None = None
    tokenize_ms: float | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None
    batch_id: str | None = None
    error: str | None = None
    is_warmup: int = 0
    engine_metrics_json: str | None = None

    def params(self) -> tuple[Any, ...]:
        return tuple(getattr(self, c) for c in REQUEST_COLUMNS)


def _opt_int(v: Any) -> int | None:
    return None if v is None else int(v)


def request_row(
    *,
    run_id: str,
    request_id: str,
    prompt_class: str,
    max_tokens: int,
    planned_ns: int | None = None,
    sent_ns: int | None = None,
    done: dict[str, Any] | None = None,
    status: str | None = None,
    error: str | None = None,
    batch_id: str | None = None,
    is_warmup: bool = False,
) -> RequestRow:
    """从"客户端计划时刻 + 服务端 done 事件"拼一行。

    `done` 为 None 时（请求没拿到服务端结果：被拒 / 超时 / 仍在排队），
    五个 ns 全部留空——不反推、不用 sent_ns 顶替 arrived_ns。
    """
    if prompt_class not in ("short", "long"):
        raise ValueError(f"prompt_class 只能是 short/long，收到 {prompt_class!r}")
    if sent_ns is not None and planned_ns is None:
        raise ValueError(f"{request_id}: 有 sent_ns 却没有 planned_ns，client_lag 无从定义")
    if planned_ns is not None and sent_ns is not None and sent_ns < planned_ns:
        # 计划时刻晚于实际发出，说明这两个数不是同一个钟或算错了
        raise ValueError(f"{request_id}: sent_ns < planned_ns（{sent_ns} < {planned_ns}）")

    if status is None:
        if done is None:
            raise ValueError(f"{request_id}: 没有 done 事件时必须显式给 status")
        status = "error" if done.get("error") else "success"

    points = {k: None for k in NS}
    prompt_tokens = tokenize_ms = output_tokens = None
    finish_reason = None
    engine_json = None

    if done is not None:
        missing = [k for k in NS if k not in done]
        if missing:
            # 契约破坏要当场炸，不能写一条"五段缺一半"的行然后让 S3 去查为什么
            raise KeyError(
                f"{request_id}: done 事件缺原始时间点 {missing}。"
                "SSE 契约被改坏了？（S1 第 2 步起 done 必须回带五个 ns）"
            )
        points = {k: _opt_int(done.get(k)) for k in NS}
        prompt_tokens = _opt_int(done.get("prompt_tokens"))
        tokenize_ms = done.get("tokenize_ms")
        output_tokens = _opt_int(done.get("output_tokens"))
        finish_reason = done.get("finish_reason")
        if done.get("engine_metrics_s") is not None:
            engine_json = json.dumps(done["engine_metrics_s"], ensure_ascii=False, sort_keys=True)

    if status == "success":
        if points["arrived_ns"] is None or points["finish_ns"] is None:
            raise ValueError(f"{request_id}: status=success 但缺 arrived/finish，不许当成功记")

    return RequestRow(
        run_id=run_id,
        request_id=request_id,
        planned_ns=planned_ns,
        sent_ns=sent_ns,
        arrived_ns=points["arrived_ns"],
        enqueued_ns=points["enqueued_ns"],
        processing_start_ns=points["processing_start_ns"],
        first_token_ns=points["first_token_ns"],
        finish_ns=points["finish_ns"],
        prompt_class=prompt_class,
        prompt_tokens=prompt_tokens,
        tokenize_ms=tokenize_ms,
        max_tokens=max_tokens,
        output_tokens=output_tokens,
        finish_reason=finish_reason,
        batch_id=batch_id,
        status=status,
        error=error,
        is_warmup=1 if is_warmup else 0,
        engine_metrics_json=engine_json,
    )


def rows_from_pairs(pairs: Iterable[RequestRow]) -> list[tuple[Any, ...]]:
    return [r.params() for r in pairs]


def check_row_order() -> Sequence[str]:
    """给验收脚本用：确保 REQUEST_COLUMNS 与 RequestRow 字段一致。"""
    return REQUEST_COLUMNS


# ============================================================================
# 告警行（S4）
# ============================================================================

COMPARATORS = ("<", "<=", ">", ">=")
SEVERITIES = ("info", "warn", "critical")


@dataclass(frozen=True)
class IncidentRow:
    """一条告警。字段与 `incidents` 表一一对应（顺序由 INCIDENT_COLUMNS 定）。

    **不含根因**（PLAN §7 / B.12）：这张表只存外部可观测信息——
    哪个窗口、哪条规则、测得多少、哪些请求受影响。
    "为什么会这样"是 `diagnoses` 与 `eval/ground_truth/` 的事，不是这张表的事。
    """
    incident_id: str
    run_id: str
    window_start_ns: int
    window_end_ns: int
    detected_at_ns: int
    rule_name: str
    metric: str
    comparator: str
    threshold: float
    observed_value: float
    severity: str
    evidence_json: str
    event_key: str | None = None
    merged_into: str | None = None

    def params(self) -> tuple[Any, ...]:
        return tuple(getattr(self, c) for c in INCIDENT_COLUMNS)


def incident_row(
    *,
    incident_id: str,
    run_id: str,
    window_start_ns: int,
    window_end_ns: int,
    detected_at_ns: int,
    rule_name: str,
    metric: str,
    comparator: str,
    threshold: float,
    observed_value: float,
    severity: str,
    evidence: dict[str, Any],
    event_key: str | None = None,
    merged_into: str | None = None,
) -> IncidentRow:
    """拼一行告警，并在写库前把四类错误挡掉。

    这里的校验与 schema 的 CHECK 是**两层**，不是重复：schema 挡的是"库里有坏数据"，
    这里挡的是"坏数据根本没机会进库，且错误信息说清是哪一条、为什么"。
    S4 之后 `incidents` 会被 eval 大量读，进去一条自相矛盾的行，后面所有统计都脏。
    """
    if not incident_id or not run_id:
        raise ValueError("incident_id 与 run_id 都必须非空")
    if comparator not in COMPARATORS:
        raise ValueError(f"{incident_id}: 非法比较符 {comparator!r}")
    if severity not in SEVERITIES:
        raise ValueError(f"{incident_id}: 非法 severity {severity!r}")
    if window_end_ns < window_start_ns:
        raise ValueError(f"{incident_id}: 窗口结束早于开始（{window_end_ns} < {window_start_ns}）")
    if detected_at_ns < window_end_ns:
        # 早于窗口结束就"检测到"了，说明检测器读了未来数据
        raise ValueError(
            f"{incident_id}: detected_at_ns 早于窗口结束（{detected_at_ns} < {window_end_ns}）")

    ids = evidence.get("affected_request_ids")
    if not ids:
        # C 红线：报告里出现追不回 request_id 的数字就等于作废。
        # 一条指不到任何请求的告警，只能说明"有这个数，但不知道是谁贡献的"。
        raise ValueError(
            f"{incident_id}: evidence 缺 affected_request_ids——告警必须能指到请求（C 红线）")
    if evidence.get("truncated") and len(ids) >= 200:
        # 截断必须自洽：说截断了就说明确实还有更多
        if int(evidence.get("n_affected", 0)) <= len(ids):
            raise ValueError(
                f"{incident_id}: 标了 truncated 但 n_affected={evidence.get('n_affected')} "
                f"不大于列出的 {len(ids)} 条，自相矛盾")

    return IncidentRow(
        incident_id=incident_id, run_id=run_id,
        window_start_ns=int(window_start_ns), window_end_ns=int(window_end_ns),
        detected_at_ns=int(detected_at_ns), rule_name=rule_name, metric=metric,
        comparator=comparator, threshold=float(threshold),
        observed_value=float(observed_value), severity=severity,
        evidence_json=json.dumps(evidence, ensure_ascii=False, sort_keys=True),
        event_key=event_key, merged_into=merged_into,
    )


# ============================================================================
# 配置变更行（S4）
# ============================================================================

CHANGE_SOURCES = ("manifest", "action", "manual", "engine")


def config_change_row(
    *,
    change_id: str,
    run_id: str,
    ts_ns: int,
    source: str,
    config_key: str,
    new_value: Any,
    config_version: str,
    old_value: Any = None,
    action_id: str | None = None,
    note: str | None = None,
) -> tuple[Any, ...]:
    """一行配置变更。**值统一存文本**：schema 里是 TEXT，因为不同键的类型不同
    （并发上限是整数、抵达率是浮点、策略是字符串），存成文本才能共用一张表。

    `ts_ns` 必须是**实际生效时刻**，不是计划时刻。计划时刻在 manifest 里（at_s），
    两者之差就是执行抖动——把它抹平等于谎报"我们严格准时"。
    """
    if source not in CHANGE_SOURCES:
        raise ValueError(f"{change_id}: 非法 source {source!r}，只支持 {CHANGE_SOURCES}")
    if not change_id or not run_id or not config_key:
        raise ValueError("change_id / run_id / config_key 都必须非空")
    if not config_version:
        # 变更后的配置版本必须留痕，否则"撤销回到哪个版本"无从谈起（B.15 的同一条精神）
        raise ValueError(f"{change_id}: 缺 config_version——变更后回不到任何确定状态")
    if ts_ns <= 0:
        raise ValueError(f"{change_id}: ts_ns 必须是正的单调钟纳秒")
    if new_value is None:
        raise ValueError(f"{change_id}: new_value 不能为空")
    return (
        change_id, run_id, int(ts_ns), source, config_key,
        None if old_value is None else str(old_value),
        str(new_value), config_version, action_id, note,
    )


# ============================================================================
# diagnoses（S5）：一次诊断 = 一个事件头的候选根因排序 + 证据
# ============================================================================

# primary_cause 允许为 None：G5 明确要求一个"证据不足，排不出首位"的真实案例，
# 表结构注释也是为它准备的。任何"为了有答案而降低门槛"的做法都会被下面挡住。
DIAGNOSIS_ALLOWED_CAUSES: tuple[str, ...] = (
    "arrival_surge", "input_length_shift", "concurrency_limit_drop", "batch_tail_effect")


@dataclass
class DiagnosisRow:
    """一条诊断。字段与 `diagnoses` 表一一对应（顺序由 DIAGNOSIS_COLUMNS 定）。

    与 `IncidentRow` 的分工：incidents 只存"外部可观测"（哪个窗、哪条规则、多少），
    diagnoses 存"对它的再解释"（候选根因、分数、证据）。**两张表都不许存真值**
    ——真值只在 `eval/ground_truth/`（B.12）。
    """

    diagnosis_id: str
    incident_id: str
    created_at_ns: int
    engine_version: str
    primary_cause: str | None
    confidence: float | None
    ranked_json: str
    evidence_json: str
    notes: str | None = None

    def params(self) -> tuple[Any, ...]:
        # 列顺序必须与 db.DIAGNOSIS_COLUMNS 一致；这里显式列出，改一处就要改两处——
        # 靠 tuple 顺序隐式对齐在 S5 已经踩过一次（keys 与列名不同名）。
        return (self.diagnosis_id, self.incident_id, self.created_at_ns,
                self.engine_version, self.primary_cause, self.confidence,
                self.ranked_json, self.evidence_json, self.notes)


def diagnosis_row(
    *,
    diagnosis_id: str,
    incident_id: str,
    created_at_ns: int,
    engine_version: str,
    primary_cause: str | None,
    confidence: float | None,
    ranked: Sequence[dict[str, Any]],
    evidence: dict[str, Any],
    notes: str | None = None,
    causes: Sequence[str] = DIAGNOSIS_ALLOWED_CAUSES,
) -> DiagnosisRow:
    """拼一行诊断，并在写库前挡掉四类"看起来有结论、其实追不回"的行。

    为什么这层校验不是 schema 的重复：schema 只能表达"类型对不对"，
    表达不了"这个结论自不自洽"——比如 primary_cause 是第一名的 cause、
    confidence 与第一名分数一致、证据里真的有一个能 join 的 request_id。
    这些是 C 红线（追不回 request_id 的数字等于作废）在归因层的执行点。
    """
    if not diagnosis_id or not incident_id or not engine_version:
        raise ValueError("diagnosis_id / incident_id / engine_version 都必须非空")
    if created_at_ns <= 0:
        raise ValueError(f"{diagnosis_id}: created_at_ns 必须是正的单调钟纳秒")

    ranked_list = list(ranked)
    if not ranked_list:
        raise ValueError(f"{diagnosis_id}: ranked 不能为空——没有候选就不叫排序")
    scores: list[float] = []
    for item in ranked_list:
        cause = item.get("cause")
        score = item.get("score")
        if cause not in causes:
            raise ValueError(f"{diagnosis_id}: 候选根因 {cause!r} 不在词表里（不许临时发明）")
        if not isinstance(score, (int, float)) or not (0.0 <= float(score) <= 1.0):
            raise ValueError(f"{diagnosis_id}: {cause} 的 score={score!r} 不在 [0,1]")
        scores.append(float(score))
    if scores != sorted(scores, reverse=True):
        # 表注释承诺"按 score 降序"，写反了会让所有下游排序静默出错
        raise ValueError(f"{diagnosis_id}: ranked 未按 score 降序：{scores}")

    top = ranked_list[0]
    if primary_cause is None:
        if confidence is not None:
            raise ValueError(f"{diagnosis_id}: primary_cause 为空时必须把 confidence 也留空")
    else:
        if primary_cause not in causes:
            raise ValueError(f"{diagnosis_id}: primary_cause {primary_cause!r} 不在词表里")
        if primary_cause != top.get("cause"):
            raise ValueError(
                f"{diagnosis_id}: primary_cause={primary_cause!r} 与 ranked 第一名 "
                f"{top.get('cause')!r} 不一致——结论与排序打架")
        if confidence is None:
            raise ValueError(f"{diagnosis_id}: 有 primary_cause 就必须给 confidence")
        if not (0.0 <= float(confidence) <= 1.0):
            raise ValueError(f"{diagnosis_id}: confidence={confidence!r} 不在 [0,1]")

    pointers = evidence.get("pointers") or {}
    req_ids = [x for x in pointers.get("request_ids") or [] if str(x).strip()]
    batch_ids = [x for x in pointers.get("batch_ids") or [] if str(x).strip()]
    if not req_ids:
        # C 红线：一条指不到任何请求的诊断，等于"有这个结论，但不知道是谁贡献的"
        raise ValueError(f"{diagnosis_id}: evidence.pointers.request_ids 为空——"
                         "诊断必须能指到请求（C 红线）")
    if primary_cause == "batch_tail_effect" and not batch_ids:
        # 关于"批"的结论必须能指到批，否则它就是一个追不回的数字
        raise ValueError(f"{diagnosis_id}: 判成 batch_tail_effect 却没有 batch_id")
    if "covariates" not in evidence:
        raise ValueError(f"{diagnosis_id}: evidence 缺 covariates——判定过程不可复核")

    return DiagnosisRow(
        diagnosis_id=diagnosis_id,
        incident_id=incident_id,
        created_at_ns=int(created_at_ns),
        engine_version=engine_version,
        primary_cause=primary_cause,
        confidence=None if confidence is None else round(float(confidence), 6),
        ranked_json=json.dumps(ranked_list, ensure_ascii=False, sort_keys=True),
        evidence_json=json.dumps(evidence, ensure_ascii=False, sort_keys=True),
        notes=notes,
    )


# ============================================================================
# actions（S6）：处置账本，一行 = 一次状态迁移
# ============================================================================

ACTION_STATUSES: tuple[str, ...] = (
    "proposed", "approved", "rejected", "executed", "observed", "undone",
    "failed", "expired")
ACTION_TYPES: tuple[str, ...] = (
    "restore_config", "isolate_long", "resize_capacity", "noop")
# 提议三件套。缺任何一件都不许进库：没有影响面就无法判断该不该批，
# 没有回滚方案就无法保证"变更即事务"（B.15）。
PROPOSAL_KEYS = ("impact", "expected_gain", "rollback")


@dataclass
class ActionRow:
    """一行状态迁移。字段与 `actions` 表一一对应（顺序由 db.ACTION_COLUMNS 定）。"""

    action_id: str
    seq: int
    ts_ns: int
    status: str
    actor: str | None
    action_type: str
    incident_id: str | None
    proposal_json: str | None
    expected_effect: str | None
    rollback_plan: str | None
    target_config_version: str | None
    observe_window_s: float | None
    observe_start_ns: int | None
    observe_end_ns: int | None
    undo_of_action_id: str | None
    result_json: str | None

    def params(self) -> tuple[Any, ...]:
        return (self.action_id, self.seq, self.ts_ns, self.status, self.actor,
                self.action_type, self.incident_id, self.proposal_json,
                self.expected_effect, self.rollback_plan, self.target_config_version,
                self.observe_window_s, self.observe_start_ns, self.observe_end_ns,
                self.undo_of_action_id, self.result_json)


def action_row(
    *,
    action_id: str,
    seq: int,
    ts_ns: int,
    status: str,
    action_type: str,
    actor: str | None = None,
    incident_id: str | None = None,
    proposal: dict[str, Any] | None = None,
    target_config_version: str | None = None,
    observe_window_s: float | None = None,
    observe_start_ns: int | None = None,
    observe_end_ns: int | None = None,
    undo_of_action_id: str | None = None,
    result: dict[str, Any] | None = None,
) -> ActionRow:
    """拼一行状态迁移，并在写库前挡掉四类"看起来动过、其实没证据"的行。

    与 schema 的 CHECK 是两层（同 incident_row / diagnosis_row）：schema 管"库里的
    结构对不对"，这里管"这一行说不说得通，且错误信息说清是哪一条"。

    尤其这三条，是 B.15 与 C 红线的执行点：

    - **approved / rejected 的 actor 必须是 `human:*`**：脚本自批等于没有闸门。
    - **executed 必须带目标配置版本与观察窗**：没有版本就不知道撤销回哪一版，
      没有观察窗就无法证明"处置有效"。
    - **undone 必须指回被撤销的动作**：否则撤销变成一次无出处的改动。

    关于 `undo_of_action_id` 的方向：本项目的约定是**记"由哪个动作撤销"**
    （该行属于被撤销的动作，指向自身没有信息量）。schema 注释写的是"指回被撤销的
    动作"，两种读法都能自洽，但只有这一种同时满足"当前状态 = seq 最大行"。
    """
    if not action_id:
        raise ValueError("action_id 非空")
    if int(seq) < 0:
        raise ValueError(f"{action_id}: seq 必须 >= 0")
    if int(ts_ns) <= 0:
        raise ValueError(f"{action_id}: ts_ns 必须是正的单调钟纳秒")
    if status not in ACTION_STATUSES:
        raise ValueError(f"{action_id}: 非法 status {status!r}")
    if action_type not in ACTION_TYPES:
        raise ValueError(f"{action_id}: 非法 action_type {action_type!r}")

    prop_json = None
    if status == "proposed":
        if not proposal:
            raise ValueError(f"{action_id}: 提议行必须带 proposal（影响面/预期收益/回滚）")
        missing = [k for k in PROPOSAL_KEYS if not str(proposal.get(k) or "").strip()]
        if missing:
            raise ValueError(f"{action_id}: proposal 缺 {missing}（三件套不齐不许提）")
        prop_json = json.dumps(proposal, ensure_ascii=False, sort_keys=True)

    if status in ("approved", "rejected"):
        if not actor or not str(actor).startswith("human:"):
            # 这一条是 C 红线"未经人工 approve 直接执行即作废"的落地点
            raise ValueError(
                f"{action_id}: {status} 的 actor 必须是 human:<name>，收到 {actor!r}")
    if status == "approved" and not target_config_version:
        # 批准的对象是"切到哪一版"，不是一个抽象动作。不带目标版本的批准，
        # 执行时只能靠猜，撤销时更回不去（B.15 的 undo 指针就断了）。
        raise ValueError(
            f"{action_id}: 批准行必须写明 target_config_version（批准的是切到哪一版）")
    if status == "approved" and (observe_window_s is None or float(observe_window_s) <= 0):
        # 同理：观察窗是方案的一部分。等执行时才定多长，等于"先干再想怎么验收"。
        raise ValueError(f"{action_id}: 批准行必须写明 observe_window_s（观察窗是方案的一部分）")

    if status == "executed":
        if not target_config_version:
            raise ValueError(f"{action_id}: 执行行必须带 target_config_version（否则撤销回不去）")
        if observe_window_s is None or float(observe_window_s) <= 0:
            raise ValueError(f"{action_id}: 执行行必须带正的 observe_window_s")
        if observe_start_ns is None or int(observe_start_ns) <= 0:
            raise ValueError(f"{action_id}: 执行行必须带 observe_start_ns")

    if status == "observed":
        if observe_end_ns is None or observe_start_ns is None:
            raise ValueError(f"{action_id}: 观察结束行必须带起止时刻")
        if int(observe_end_ns) <= int(observe_start_ns):
            raise ValueError(f"{action_id}: 观察窗结束早于开始")

    if status == "undone":
        if not undo_of_action_id:
            raise ValueError(f"{action_id}: 撤销行必须指回撤销它的动作")
        if undo_of_action_id == action_id:
            raise ValueError(f"{action_id}: 撤销行不能指向自己")

    if status in ("failed", "expired") and not result:
        raise ValueError(f"{action_id}: {status} 必须写 result（为什么失败/过期）")

    return ActionRow(
        action_id=action_id,
        seq=int(seq),
        ts_ns=int(ts_ns),
        status=status,
        actor=actor,
        action_type=action_type,
        incident_id=incident_id,
        proposal_json=prop_json,
        expected_effect=(proposal or {}).get("expected_gain"),
        rollback_plan=(proposal or {}).get("rollback"),
        target_config_version=target_config_version,
        observe_window_s=None if observe_window_s is None else float(observe_window_s),
        observe_start_ns=None if observe_start_ns is None else int(observe_start_ns),
        observe_end_ns=None if observe_end_ns is None else int(observe_end_ns),
        undo_of_action_id=undo_of_action_id,
        result_json=None if result is None else json.dumps(
            result, ensure_ascii=False, sort_keys=True),
    )
