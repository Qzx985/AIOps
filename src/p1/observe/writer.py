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
