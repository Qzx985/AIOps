#!/usr/bin/env python3
"""S1 第 1 步验收：schema.sql 能否真的挡住不该进库的东西。

不是"建表成功就算过"。逐条验的是 PLAN §7 与 AGENT.md 里那几条硬约束：
  1. 七张表齐、schema 版本 = 1、重复执行幂等
  2. STRICT 生效（字符串塞不进 INTEGER 列）
  3. 外键真的在拦（未知 run / 未知 batch 进不来）
  4. 状态枚举挡住 success_rate 这种自造值（B.9 的四种失败必须分列）
  5. actions / config_changes 只追加：UPDATE / DELETE 报错（B.15）
  6. 人工闸门：approved 无 actor、executed 无目标版本，都进不去
  7. incidents 窗口自洽：detected_at 不许早于窗口结束

用法：
    ~/.venvs/p1/bin/python scripts/s1_verify_schema.py
返回码 0 = 全过。临时库落在 tempdir，跑完即删，不碰 artifacts/。
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

SCHEMA = ROOT / "src/p1/observe/schema.sql"

EXPECTED_TABLES = {
    "runs",
    "batches",
    "requests",
    "config_changes",
    "incidents",
    "diagnoses",
    "actions",
}

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def expect_error(name: str, fn, must_contain: str) -> None:
    """执行 fn，必须抛 sqlite3 错误且信息里含 must_contain。"""
    try:
        fn()
    except sqlite3.Error as e:
        msg = str(e)
        check(name, must_contain.lower() in msg.lower(), f"拦住了：{msg[:90]}")
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了非 sqlite 异常：{type(e).__name__}: {e}")
    else:
        check(name, False, "本该报错，却执行成功了")


def connect(db: Path) -> sqlite3.Connection:
    # 每条连接都要自己开外键，SQLite 的默认是关的（schema 文件管不到别的连接）
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def main() -> int:
    if not SCHEMA.exists():
        print(f"找不到 {SCHEMA}")
        return 2
    sql = SCHEMA.read_text(encoding="utf-8")

    tmpdir = Path(tempfile.mkdtemp(prefix="p1_schema_"))
    db = tmpdir / "verify.db"
    conn = connect(db)

    # ---------------------------------------------------------------- 1 建表
    conn.executescript(sql)
    conn.executescript(sql)  # 幂等：IF NOT EXISTS 全过一遍

    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    check("建出七张表", tables == EXPECTED_TABLES,
          f"多={sorted(tables - EXPECTED_TABLES)} 少={sorted(EXPECTED_TABLES - tables)}")

    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    check("schema 版本 = 2", ver == 2, f"user_version={ver}")

    triggers = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'")}
    check("账本触发器齐（4 个）", len(triggers) == 4, f"{sorted(triggers)}")

    strict_tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND sql LIKE '%STRICT%' AND name NOT LIKE 'sqlite_%'")
    }
    check("七张表全部 STRICT", strict_tables == EXPECTED_TABLES,
          f"非 STRICT={sorted(EXPECTED_TABLES - strict_tables)}")

    # ---------------------------------------------------------------- 版本迁移
    # 把当前库手工退化成 v1（去掉 v2 加的两列），再用 ObsDB 打开：应当自动迁移，
    # 且既有数据不丢。这是 v2 上线后唯一会真实发生的路径（n-s101 就是这么迁的）。
    legacy = tmpdir / "legacy.db"
    c2 = connect(legacy)
    c2.executescript(sql)
    c2.execute("ALTER TABLE runs DROP COLUMN discard_start_s")
    c2.execute("ALTER TABLE runs DROP COLUMN load_t0_ns")
    c2.execute("PRAGMA user_version = 1")
    c2.close()

    from p1.observe import db as obsdb  # noqa: PLC0415

    migrated = obsdb.ObsDB(legacy)
    cols = {row[1] for row in migrated.conn.execute("PRAGMA table_info(runs)")}
    check("v1 库自动迁到 v2（补两列，不重建表）",
          obsdb.schema_version(migrated.conn) == 2
          and {"discard_start_s", "load_t0_ns"} <= cols,
          f"v{obsdb.schema_version(migrated.conn)} cols_ok="
          f"{'discard_start_s' in cols and 'load_t0_ns' in cols}")
    migrated.close()

    # ---------------------------------------------------------------- 2 造基线
    conn.execute(
        """INSERT INTO runs (run_id, started_ns, started_wallclock_s, manifest_path,
                             manifest_sha256, config_sha256, git_commit, git_dirty,
                             policy, arrival_rate_rps, seed, prompt_mix, duration_s,
                             model, model_revision, engine_version, dtype)
           VALUES ('t-run', 1000, 1.7e9, 'conf/runs/t-run.yaml', 'aa', 'bb', 'deadbeef', 0,
                   'fcfs', 3.5, 101, 'short', 60.0,
                   'Qwen3-8B', 'b968826', '0.34.0', 'bfloat16')"""
    )
    conn.execute(
        """INSERT INTO batches (run_id, batch_id, policy, formed_ns, submit_ns,
                                n_seqs, sum_prompt_tokens, max_prompt_tokens,
                                min_prompt_tokens)
           VALUES ('t-run', 'b-0001', 'fcfs', 2000, 2001, 2, 400, 200, 200)"""
    )
    conn.execute(
        """INSERT INTO requests (run_id, request_id, planned_ns, sent_ns, arrived_ns,
                                 enqueued_ns, processing_start_ns, first_token_ns, finish_ns,
                                 prompt_class, prompt_tokens, tokenize_ms, max_tokens,
                                 output_tokens, status, batch_id)
           VALUES ('t-run', 'q-1', 100, 101, 102, 103, 104, 300, 400,
                   'short', 200, 0.2, 64, 64, 'success', 'b-0001')"""
    )
    check("正常一行能进（run/batch/request 三表连通）", True, "3 行插入成功")

    # ---------------------------------------------------------------- 3 STRICT
    # 注意 STRICT 的语义：能"无损转换"的字符串仍会被接受（'2000' -> 2000），
    # 拦的是转不过去的东西（'abc'）。这里测后者；前者是 SQLite 的既有行为，
    # 我们不去改它，但要知道它会静默转换。
    expect_error(
        "STRICT：非数字字符串进不了 INTEGER 列",
        lambda: conn.execute(
            "INSERT INTO batches (run_id, batch_id, policy, formed_ns, submit_ns, n_seqs,"
            " sum_prompt_tokens, max_prompt_tokens, min_prompt_tokens)"
            " VALUES ('t-run','b-9','fcfs','abc',2001,2,400,200,200)"
        ),
        "cannot store TEXT",
    )

    # ---------------------------------------------------------------- 4 外键
    # 带 finish_ns 是为了先过 "success 必须有 arrived+finish" 的 CHECK，
    # 否则拦下来的是 CHECK 而不是外键，测不到想测的东西。
    expect_error(
        "外键：未知 run 的请求进不来",
        lambda: conn.execute(
            "INSERT INTO requests (run_id, request_id, planned_ns, arrived_ns, finish_ns,"
            " prompt_class, max_tokens, status)"
            " VALUES ('no-such-run','q-2',1,2,3,'short',64,'success')"
        ),
        "FOREIGN KEY",
    )
    expect_error(
        "外键：未知 batch 的请求进不来",
        lambda: conn.execute(
            "INSERT INTO requests (run_id, request_id, planned_ns, arrived_ns, finish_ns,"
            " prompt_class, max_tokens, status, batch_id)"
            " VALUES ('t-run','q-3',1,2,3,'short',64,'success','b-9999')"
        ),
        "FOREIGN KEY",
    )

    # ---------------------------------------------------------------- 5 状态枚举
    expect_error(
        "CHECK：自造状态 success_rate 被拒（B.9 四种失败必须分列）",
        lambda: conn.execute(
            "INSERT INTO requests (run_id, request_id, planned_ns, arrived_ns, prompt_class,"
            " max_tokens, status) VALUES ('t-run','q-4',1,2,'short',64,'success_rate')"
        ),
        "CHECK constraint",
    )
    expect_error(
        "CHECK：policy 只认 passthrough/fcfs/budget",
        lambda: conn.execute(
            "INSERT INTO runs (run_id, started_ns, started_wallclock_s, manifest_path,"
            " manifest_sha256, config_sha256, git_commit, git_dirty, policy, arrival_rate_rps,"
            " seed, prompt_mix, duration_s, model, model_revision, engine_version, dtype)"
            " VALUES ('t-run2',1,1.7e9,'m','a','b','c',0,'vllm_default',1.0,1,'short',60,"
            " 'Qwen3-8B','r','0.34.0','bfloat16')"
        ),
        "CHECK constraint",
    )

    # ---------------------------------------------------------------- 6 incidents 窗口
    expect_error(
        "CHECK：detected_at 不许早于窗口结束",
        lambda: conn.execute(
            "INSERT INTO incidents (incident_id, run_id, window_start_ns, window_end_ns,"
            " detected_at_ns, rule_name, metric, comparator, threshold, observed_value,"
            " severity, evidence_json)"
            " VALUES ('i-bad','t-run',1000,2000,1500,'r','m','>',1,2,'warn','{}')"
        ),
        "CHECK constraint",
    )
    conn.execute(
        """INSERT INTO incidents (incident_id, run_id, window_start_ns, window_end_ns,
                                  detected_at_ns, rule_name, metric, comparator, threshold,
                                  observed_value, severity, evidence_json)
           VALUES ('i-1','t-run',1000,2000,2100,'short_ttft_p95_breach',
                   'short.ttft_ms.p95','>',250,563.2,'critical','{"requests":["q-1"]}')"""
    )
    check("正常告警可入（evidence 指到 request_id）", True, "i-1")

    # ---------------------------------------------------------------- 7 人工闸门
    expect_error(
        "actions：approved 必须有 actor（不许系统自动批准）",
        lambda: conn.execute(
            "INSERT INTO actions (action_id, seq, ts_ns, status, action_type)"
            " VALUES ('a-bad',1,10,'approved','restore_config')"
        ),
        "CHECK constraint",
    )
    expect_error(
        "actions：executed 必须带 target_config_version（否则撤销无处可回）",
        lambda: conn.execute(
            "INSERT INTO actions (action_id, seq, ts_ns, status, action_type)"
            " VALUES ('a-bad2',2,10,'executed','restore_config')"
        ),
        "CHECK constraint",
    )
    expect_error(
        "actions：proposed 必须带 proposal_json",
        lambda: conn.execute(
            "INSERT INTO actions (action_id, seq, ts_ns, status, action_type)"
            " VALUES ('a-bad3',0,10,'proposed','restore_config')"
        ),
        "CHECK constraint",
    )
    conn.execute(
        """INSERT INTO actions (action_id, seq, ts_ns, status, action_type, incident_id,
                                proposal_json, expected_effect, rollback_plan)
           VALUES ('a-1',0,100,'proposed','restore_config','i-1',
                   '{"targets":["max_num_seqs"]}','TTFT p95 -20%','restore conf v1')"""
    )
    conn.execute(
        """INSERT INTO actions (action_id, seq, ts_ns, status, action_type, actor,
                                target_config_version, observe_window_s)
           VALUES ('a-1',1,200,'approved','restore_config','human:owner','cfg-2',60)"""
    )
    check("动作链可追加（proposed → approved 两行）", True, "a-1#0 / a-1#1")

    # ---------------------------------------------------------------- 8 只追加
    expect_error(
        "账本：UPDATE actions 被触发器拒绝",
        lambda: conn.execute("UPDATE actions SET status='executed' WHERE action_id='a-1'"),
        "只追加",
    )
    expect_error(
        "账本：DELETE actions 被触发器拒绝",
        lambda: conn.execute("DELETE FROM actions WHERE action_id='a-1'"),
        "只追加",
    )
    conn.execute(
        """INSERT INTO config_changes (change_id, run_id, ts_ns, source, config_key,
                                       new_value, config_version)
           VALUES ('c-1','t-run',300,'manual','max_num_seqs','15','cfg-1')"""
    )
    expect_error(
        "账本：UPDATE config_changes 被触发器拒绝",
        lambda: conn.execute("UPDATE config_changes SET new_value='99' WHERE change_id='c-1'"),
        "只追加",
    )
    expect_error(
        "账本：DELETE config_changes 被触发器拒绝",
        lambda: conn.execute("DELETE FROM config_changes WHERE change_id='c-1'"),
        "只追加",
    )

    conn.commit()
    conn.close()

    # ---------------------------------------------------------------- 汇总
    failed = [n for n, ok, _ in _results if not ok]
    print()
    print(f"共 {len(_results)} 项，PASS {len(_results) - len(failed)}，FAIL {len(failed)}")
    if failed:
        print("失败项：" + "；".join(failed))
        return 1
    print("SCHEMA OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
