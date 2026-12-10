"""观测库：连接、schema 落地、版本闸、写入原语。

设计取舍：

1) **一个库，按 run_id 分区。** 单文件 `artifacts/obs/p1.db`，不按 run 拆库。
   好处是跨 run 对比、混叠实验、holdout 评分都只是一条 WHERE；
   代价是单库会变大——35 个 run × ~500 条请求量级，SQLite 完全不在乎。

2) **不在这里定义任何指标。** 本模块只负责把原始列搬进表。
   queue_wait / ttft / client_lag 的公式只存在 `p1.metrics.timing`（AGENT.md B.8），
   连"顺便算个平均值"都不做——一开这个口子就有第二处定义。

3) **版本闸是硬的。** `PRAGMA user_version` 与 `SCHEMA_VERSION` 不一致直接抛
   `SchemaVersionError`，不"自动迁移"也不"尽力而为"：观测数据和代码版本错配时，
   最危险的行为是继续写。

4) **写入即事务。** executemany 全成或全不成；半截写入会让 run 的统计分母
   （提交数）失真，而分母错了后面所有率都不对（B.9）。

时钟口径：库里所有 *_ns 都是 `time.perf_counter_ns()`（CLOCK_MONOTONIC），
wall clock 只在 runs.started_wallclock_s 一列，不参与差值（B.6 / ADR 0001 D-8）。
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 2
DEFAULT_DB_PATH = REPO_ROOT / "artifacts/obs/p1.db"

# v1 -> v2 的加法迁移：稳态窗口规则要记在 runs 上，否则窗口无法从库复算。
# 只加列，不改既有行；老的 run 迁移后 discard_start_s=0（它们当时没启用窗口）。
MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        "ALTER TABLE runs ADD COLUMN discard_start_s REAL NOT NULL DEFAULT 0",
        "ALTER TABLE runs ADD COLUMN load_t0_ns INTEGER",
    ),
}


class SchemaVersionError(RuntimeError):
    """库里的 schema 版本与本代码期望的不一致。不自动迁移，直接停。"""


class RunExistsError(RuntimeError):
    """run_id 已存在。一个 run 只允许一条 runs 记录。"""


def now_ns() -> int:
    return time.perf_counter_ns()


def connect(path: str | Path, *, timeout_s: float = 10.0) -> sqlite3.Connection:
    """开一条连接。外键/ WAL / busy_timeout 都是逐连接设置，必须每次设。"""
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=timeout_s, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL：服务端写、分析端读可以并行，不用互相等
    conn.execute("PRAGMA journal_mode = WAL")
    # 掉电风险换吞吐：观测数据可重跑，不值得为 fsync 每行多等几毫秒
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def apply_schema(conn: sqlite3.Connection) -> None:
    """建表（幂等）。只允许在空库或已是当前版本的库上调用。

    这个文件末尾会写 `PRAGMA user_version`，所以对旧库直接跑它等于"谎报版本"——
    旧库必须先走 migrate。
    """
    ver = schema_version(conn)
    if ver not in (0, SCHEMA_VERSION):
        raise SchemaVersionError(
            f"库版本 {ver} 需要先迁移到 {SCHEMA_VERSION}，不能直接重建 schema")
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))


def check_version(conn: sqlite3.Connection, *, path: str | Path = "") -> None:
    ver = schema_version(conn)
    if ver != SCHEMA_VERSION:
        raise SchemaVersionError(
            f"{path} 的 schema 版本是 {ver}，本代码要求 {SCHEMA_VERSION}。"
            "不做自动迁移：观测库与代码版本错配时继续写等于污染数据。"
        )


def migrate(conn: sqlite3.Connection) -> tuple[int, int]:
    """把库从旧版本升到 SCHEMA_VERSION（只走已知的加法迁移）。

    反过来（库比代码新）一律拒绝：那是代码落后于数据，猜字段名比报错危险。
    返回 (旧版本, 新版本)。
    """
    start = schema_version(conn)
    ver = start
    while ver < SCHEMA_VERSION:
        steps = MIGRATIONS.get(ver)
        if steps is None:
            raise SchemaVersionError(
                f"没有 v{ver} → v{ver + 1} 的迁移路径，拒绝打开（不猜结构）")
        for sql in steps:
            conn.execute(sql)
        ver += 1
        conn.execute(f"PRAGMA user_version = {ver}")
    if start != ver:
        apply_schema(conn)  # 补齐旧库里缺的索引/触发器（IF NOT EXISTS，幂等）
    return start, ver


# ============================================================================
# 行结构
# ============================================================================


@dataclass(frozen=True)
class RunSpec:
    """一次 run 的身份与实验变量。改任何一项都是新 run_id（AGENT.md B.5）。"""

    run_id: str
    policy: str                      # passthrough / fcfs / budget
    arrival_rate_rps: float
    seed: int
    prompt_mix: str                  # short / mixed / long
    duration_s: float
    manifest_path: str
    manifest_sha256: str
    config_sha256: str
    git_commit: str
    git_dirty: int                   # 0/1；1 表示仓库不干净，这次 run 要打问号
    model: str
    model_revision: str
    engine_version: str
    dtype: str
    # 稳态窗口（v2）：丢多少秒是预注册参数；t0 在负载开始时才知道，故可后补
    discard_start_s: float = 0.0
    load_t0_ns: int | None = None
    warmup_count: int = 0
    notes: str | None = None
    started_ns: int | None = None
    started_wallclock_s: float | None = None

    def params(self) -> tuple[Any, ...]:
        return (
            self.run_id,
            self.started_ns if self.started_ns is not None else now_ns(),
            None,
            self.started_wallclock_s if self.started_wallclock_s is not None else time.time(),
            self.manifest_path,
            self.manifest_sha256,
            self.config_sha256,
            self.git_commit,
            self.git_dirty,
            self.policy,
            self.arrival_rate_rps,
            self.seed,
            self.prompt_mix,
            self.duration_s,
            self.discard_start_s,
            self.load_t0_ns,
            self.model,
            self.model_revision,
            self.engine_version,
            self.dtype,
            self.warmup_count,
            "running",
            self.notes,
        )


# requests 的列顺序，只写这一份，插入语句由它生成
REQUEST_COLUMNS: tuple[str, ...] = (
    "run_id",
    "request_id",
    "planned_ns",
    "sent_ns",
    "arrived_ns",
    "enqueued_ns",
    "processing_start_ns",
    "first_token_ns",
    "finish_ns",
    "prompt_class",
    "prompt_tokens",
    "tokenize_ms",
    "max_tokens",
    "output_tokens",
    "finish_reason",
    "batch_id",
    "status",
    "error",
    "is_warmup",
    "engine_metrics_json",
)

BATCH_COLUMNS: tuple[str, ...] = (
    "run_id",
    "batch_id",
    "policy",
    "formed_ns",
    "submit_ns",
    "n_seqs",
    "sum_prompt_tokens",
    "max_prompt_tokens",
    "min_prompt_tokens",
    "max_wait_ms",
    "oldest_request_id",
    "notes",
)


def _insert_sql(table: str, columns: Sequence[str]) -> str:
    cols = ", ".join(columns)
    marks = ", ".join("?" * len(columns))
    return f"INSERT INTO {table} ({cols}) VALUES ({marks})"


# incidents 的列顺序（S4）。与 schema.sql 的表定义同序，读的人不用来回对。
# 注意 evidence_json 在最后：它是唯一一个"结构自由"的列，放前面会让 diff 很难读。
INCIDENT_COLUMNS: tuple[str, ...] = (
    "incident_id",
    "run_id",
    "window_start_ns",
    "window_end_ns",
    "detected_at_ns",
    "rule_name",
    "metric",
    "comparator",
    "threshold",
    "observed_value",
    "severity",
    "event_key",
    "merged_into",
    "evidence_json",
)

# diagnoses 的列顺序（S4 本期只建表与写入接口，不产诊断结论；S5 才填内容）
DIAGNOSIS_COLUMNS: tuple[str, ...] = (
    "diagnosis_id",
    "incident_id",
    "created_at_ns",
    "engine_version",
    "primary_cause",
    "confidence",
    "ranked_json",
    "evidence_json",
    "notes",
)

# config_changes 的列顺序（S4：run 中途执行的配置变更要留痕）
CONFIG_CHANGE_COLUMNS: tuple[str, ...] = (
    "change_id",
    "run_id",
    "ts_ns",
    "source",
    "config_key",
    "old_value",
    "new_value",
    "config_version",
    "action_id",
    "note",
)

# actions 的列顺序（S6）。与 schema.sql 的表定义同序。
# 账本是**只追加**的多行状态机：一行一次状态迁移，当前状态 = seq 最大那一行。
ACTION_COLUMNS: tuple[str, ...] = (
    "action_id",
    "seq",
    "ts_ns",
    "status",
    "actor",
    "action_type",
    "incident_id",
    "proposal_json",
    "expected_effect",
    "rollback_plan",
    "target_config_version",
    "observe_window_s",
    "observe_start_ns",
    "observe_end_ns",
    "undo_of_action_id",
    "result_json",
)

# 状态机。只有这里允许的迁移才写得进库；其余一律在 append_action 里当场拒。
# 为什么把它写成表而不是"靠自觉"：账本一旦允许"从 proposed 直接跳 executed"，
# B.15 的人工闸门就形同虚设——那正是 C 红线要禁的事。
ACTION_TRANSITIONS: dict[str, set[str]] = {
    "proposed": {"approved", "rejected", "expired", "failed"},
    "approved": {"executed", "failed", "expired"},
    "executed": {"observed", "undone", "failed"},
    "observed": {"undone"},
    "undone": set(),
    "rejected": set(),
    "failed": set(),
    "expired": set(),
}


REQUEST_INSERT_SQL = _insert_sql("requests", REQUEST_COLUMNS)
BATCH_INSERT_SQL = _insert_sql("batches", BATCH_COLUMNS)
INCIDENT_INSERT_SQL = _insert_sql("incidents", INCIDENT_COLUMNS)
DIAGNOSIS_INSERT_SQL = _insert_sql("diagnoses", DIAGNOSIS_COLUMNS)
CONFIG_CHANGE_INSERT_SQL = _insert_sql("config_changes", CONFIG_CHANGE_COLUMNS)
ACTION_INSERT_SQL = _insert_sql("actions", ACTION_COLUMNS)


# ============================================================================
# ObsDB
# ============================================================================


class ObsDB:
    """观测库句柄。同步接口；异步调用方自己 to_thread（S1 的写入量是 4 rps 级）。"""

    def __init__(self, path: str | Path | None = None, *, conn: sqlite3.Connection | None = None) -> None:
        self.path = Path(path).expanduser() if path else DEFAULT_DB_PATH
        self._own_conn = conn is None
        self.conn = conn or connect(self.path)
        ver = schema_version(self.conn)
        if ver == 0:
            # 空库（或新建文件）：建表并确认落地版本
            apply_schema(self.conn)
        elif ver < SCHEMA_VERSION:
            # 旧库：只走已知的加法迁移，迁移完再验版本
            migrate(self.conn)
        check_version(self.conn, path=self.path)

    # ---------------------------------------------------------------- 生命周期
    def close(self) -> None:
        if self._own_conn:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass  # 只读库或并发读者在场时 checkpoint 可能失败，不影响数据
            self.conn.close()

    def __enter__(self) -> "ObsDB":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """写事务。异常一律回滚，不留半截。"""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # ---------------------------------------------------------------- runs
    def start_run(self, spec: RunSpec) -> None:
        try:
            with self.tx() as c:
                c.execute(
                    """INSERT INTO runs (run_id, started_ns, finished_ns, started_wallclock_s,
                                         manifest_path, manifest_sha256, config_sha256,
                                         git_commit, git_dirty, policy, arrival_rate_rps,
                                         seed, prompt_mix, duration_s, discard_start_s,
                                         load_t0_ns, model, model_revision,
                                         engine_version, dtype, warmup_count, status, notes)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    spec.params(),
                )
        except sqlite3.IntegrityError as e:
            if "UNIQUE" in str(e).upper():
                raise RunExistsError(
                    f"run_id={spec.run_id} 已存在。一个 run 只允许跑一次；"
                    "要重跑请换 run_id（AGENT.md B.5：改参数=新 run_id）。"
                ) from e
            raise

    def finish_run(self, run_id: str, *, status: str = "finished", finished_ns: int | None = None) -> None:
        if status not in ("finished", "aborted"):
            raise ValueError(f"status 只能是 finished/aborted，收到 {status!r}")
        with self.tx() as c:
            cur = c.execute(
                "UPDATE runs SET status = ?, finished_ns = ? WHERE run_id = ?",
                (status, finished_ns if finished_ns is not None else now_ns(), run_id),
            )
            if cur.rowcount != 1:
                raise KeyError(f"没有 run_id={run_id}")

    def run_status(self, run_id: str) -> str | None:
        row = self.conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else str(row["status"])

    def set_load_t0(self, run_id: str, t0_ns: int) -> None:
        """记下负载器实际起跑时刻（稳态窗口的起点）。

        start_run 发生在服务启动之前，那时还不知道 t0，所以单独补一条 UPDATE。
        runs 不是账本，允许更新；但只允许改这一列（其余是预注册的物证）。
        """
        with self.tx() as c:
            cur = c.execute(
                "UPDATE runs SET load_t0_ns = ? WHERE run_id = ?", (t0_ns, run_id))
            if cur.rowcount != 1:
                raise KeyError(f"没有 run_id={run_id}")

    # ---------------------------------------------------------------- requests / batches
    def insert_batches(self, rows: Iterable[Sequence[Any]]) -> int:
        rows = list(rows)
        if not rows:
            return 0
        with self.tx() as c:
            c.executemany(BATCH_INSERT_SQL, rows)
        return len(rows)

    def insert_requests(self, rows: Iterable[Sequence[Any]]) -> int:
        """整批写入。任何一行违反约束 -> 整批回滚。"""
        rows = list(rows)
        if not rows:
            return 0
        with self.tx() as c:
            c.executemany(REQUEST_INSERT_SQL, rows)
        return len(rows)

    # ---------------------------------------------------------------- incidents / diagnoses
    def insert_incidents(self, rows: Iterable[Sequence[Any]]) -> int:
        """写入告警。整批事务，任何一行坏了整批回滚。

        `merged_into` 有外键指向 incidents 自己，所以**首条必须排在引用它的行之前**；
        `diag.rules.merge_events` 的输出已经按 (event_key, window_start) 排序，
        首条天然在前。这里仍显式挡一次：顺序错了会得到一条难以理解的
        FOREIGN KEY constraint failed，而不是"你排错序了"。
        """
        rows = list(rows)
        if not rows:
            return 0
        seen: set[str] = set()
        for r in rows:
            iid, merged = r[0], r[12]
            if merged is not None and merged not in seen:
                raise ValueError(
                    f"{iid}: merged_into={merged} 尚未写入——"
                    f"incidents 的行必须按事件首条在前的顺序排")
            seen.add(iid)
        with self.tx() as c:
            c.executemany(INCIDENT_INSERT_SQL, rows)
        return len(rows)

    def clear_incidents(self, run_id: str) -> int:
        """删掉某 run 的告警，供"规则改版后重跑诊断"用。

        为什么允许删除 incidents 而不是像 actions 那样只能追加：
        incidents 是**对已有数据的再解释**，不是发生过的事情本身。
        重跑诊断 = 用新规则重读同一份请求记录，删掉旧解释是对的。
        actions 那种账本才必须只追加（B.15）。

        **必须两步删**：`merged_into` 是自引用外键且 ON DELETE RESTRICT，
        直接 `DELETE ... WHERE run_id=?` 会撞 FOREIGN KEY（先删事件头时，
        指向它的被合并行还在）。所以先删被合并的行，再删事件头。
        """
        with self.tx() as c:
            n_merged = c.execute(
                "DELETE FROM incidents WHERE run_id = ? AND merged_into IS NOT NULL",
                (run_id,)).rowcount
            n_head = c.execute(
                "DELETE FROM incidents WHERE run_id = ?", (run_id,)).rowcount
            return n_merged + n_head

    def insert_diagnoses(self, rows: Iterable[Sequence[Any]]) -> int:
        rows = list(rows)
        if not rows:
            return 0
        with self.tx() as c:
            c.executemany(DIAGNOSIS_INSERT_SQL, rows)
        return len(rows)

    def clear_diagnoses(self, run_id: str) -> int:
        """删掉某 run 的所有诊断，供"归因规则改版后重跑"用。

        与 `clear_incidents` 同一性质：诊断是对已有数据的再解释，不是发生过的事情本身。
        diagnoses → incidents 是 ON DELETE RESTRICT，所以**清告警之前必须先清诊断**，
        否则 `clear_incidents` 会被外键挡住（S4 踩过自引用那一次，这里是第二处）。
        """
        with self.tx() as c:
            return c.execute(
                "DELETE FROM diagnoses WHERE incident_id IN "
                "(SELECT incident_id FROM incidents WHERE run_id = ?)",
                (run_id,)).rowcount

    # ---------------------------------------------------------------- actions（S6）
    def current_action_state(self, action_id: str) -> sqlite3.Row | None:
        """账本当前状态 = 该 action_id 里 seq 最大的那一行。没有行就是 None。

        "当前状态"不做成一个可 UPDATE 的列（B.15）：那样会把"谁在什么时候批准"
        覆盖掉，而那份覆盖痕迹恰恰是处置实验最需要的证据。
        """
        return self.conn.execute(
            "SELECT * FROM actions WHERE action_id = ? ORDER BY seq DESC LIMIT 1",
            (action_id,),
        ).fetchone()

    def append_action(self, row: Sequence[Any]) -> None:
        """追加一行状态迁移，并在事务里检查 seq 连续与状态迁移合法性。

        为什么是"追加一行"而不是"插入一条记录"：账本记的是**状态迁移**。
        同一个 action_id 的 seq 必须从 0 开始逐 1 递增；seq=0 必须是 proposed；
        之后每一步都必须在 `ACTION_TRANSITIONS` 允许的集合里。

        **执行闸门的检查不在这里**：这里只保证"账本自身自洽"。
        "没 approved 就不许执行"由调用方（run.py / s6_act）在动手之前查
        `current_action_state`，并把拒绝写进 `failed` 行（见 conf/s6.yaml::ledger）。
        """
        vals = list(row)
        if len(vals) != len(ACTION_COLUMNS):
            raise ValueError(f"actions 行字段数 {len(vals)} != {len(ACTION_COLUMNS)}")
        rec = dict(zip(ACTION_COLUMNS, vals, strict=True))
        action_id, seq, status = rec["action_id"], int(rec["seq"]), rec["status"]

        with self.tx() as c:
            cur = c.execute(
                "SELECT seq, status FROM actions WHERE action_id = ? "
                "ORDER BY seq DESC LIMIT 1", (action_id,)).fetchone()
            if cur is None:
                if seq != 0:
                    raise ValueError(f"{action_id}: 首行 seq 必须是 0，收到 {seq}")
                if status != "proposed":
                    raise ValueError(f"{action_id}: 首行必须是 proposed，收到 {status}")
            else:
                if seq != int(cur["seq"]) + 1:
                    raise ValueError(
                        f"{action_id}: seq 必须连续递增（当前 {cur['seq']}，收到 {seq}）")
                allowed = ACTION_TRANSITIONS[str(cur["status"])]
                if status not in allowed:
                    raise ValueError(
                        f"{action_id}: 不允许 {cur['status']} → {status}；"
                        f"只允许 {sorted(allowed)}（人工闸门靠这条兜住）")
            c.execute(ACTION_INSERT_SQL, vals)

    def insert_config_changes(self, rows: Iterable[Sequence[Any]]) -> int:
        rows = list(rows)
        if not rows:
            return 0
        with self.tx() as c:
            c.executemany(CONFIG_CHANGE_INSERT_SQL, rows)
        return len(rows)

    # ---------------------------------------------------------------- 读回原始行
    def raw_requests(self, run_id: str, *, include_warmup: bool = False) -> list[sqlite3.Row]:
        """按 run 取原始行（默认剔除 warmup，ADR 0001 D-10）。

        派生量由调用方交给 p1.metrics.timing 现算，这里不做任何减法。
        """
        sql = "SELECT * FROM requests WHERE run_id = ?"
        if not include_warmup:
            sql += " AND is_warmup = 0"
        sql += " ORDER BY arrived_ns"
        return list(self.conn.execute(sql, (run_id,)))
