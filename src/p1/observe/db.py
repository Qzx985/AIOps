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
SCHEMA_VERSION = 1
DEFAULT_DB_PATH = REPO_ROOT / "artifacts/obs/p1.db"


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
    """建表（幂等）。只应在空库上调用；已有库的版本校验交给 check_version。"""
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))


def check_version(conn: sqlite3.Connection, *, path: str | Path = "") -> None:
    ver = schema_version(conn)
    if ver != SCHEMA_VERSION:
        raise SchemaVersionError(
            f"{path} 的 schema 版本是 {ver}，本代码要求 {SCHEMA_VERSION}。"
            "不做自动迁移：观测库与代码版本错配时继续写等于污染数据。"
        )


# ============================================================================
# 行结构
# ============================================================================


@dataclass(frozen=True)
class RunSpec:
    """一次 run 的身份与实验变量。改任何一项都是新 run_id（AGENT.md B.5）。"""

    run_id: str
    policy: str                      # serial / fcfs / budget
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


REQUEST_INSERT_SQL = _insert_sql("requests", REQUEST_COLUMNS)
BATCH_INSERT_SQL = _insert_sql("batches", BATCH_COLUMNS)


# ============================================================================
# ObsDB
# ============================================================================


class ObsDB:
    """观测库句柄。同步接口；异步调用方自己 to_thread（S1 的写入量是 4 rps 级）。"""

    def __init__(self, path: str | Path | None = None, *, conn: sqlite3.Connection | None = None) -> None:
        self.path = Path(path).expanduser() if path else DEFAULT_DB_PATH
        self._own_conn = conn is None
        self.conn = conn or connect(self.path)
        if schema_version(self.conn) == 0:
            # 空库（或新建文件）：建表并确认落地版本
            apply_schema(self.conn)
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
                                         seed, prompt_mix, duration_s, model, model_revision,
                                         engine_version, dtype, warmup_count, status, notes)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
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
