#!/usr/bin/env python3
"""S1 第 2 步验收：writer 能不能"把观测无损搬进库"，以及不该进的东西拦不拦。

验的不是"insert 不报错"，是这几条：
  1. 空库自动建表；schema 版本不符直接拒绝（不自动迁移）
  2. run 生命周期：start / 重复 start / finish / finish 未知 run
  3. 库里的五个原始 ns 与写入值**逐位相等**（不许丢精度、不许四舍五入）
  4. 从库读回的行交给 p1.metrics.timing 重算，与同一份原始值在内存里算的一致
  5. 缺 done 事件的失败请求留 NULL，不补 0；warmup 单独标记且默认不入统计
  6. 整批写入要么全成要么全不成（半截写入会让 B.9 的分母失真）
  7. 脏数据（自造状态、success 缺时间点、sent 无 planned）进不来
  8. 关库重开数据还在

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s1_verify_writer.py
返回码 0 = 全过。临时库在 tempdir，跑完删除。
"""

from __future__ import annotations

import dataclasses
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import (  # noqa: E402
    REQUEST_COLUMNS,
    RequestRow,
    build_run_spec,
    request_row,
)

POINTS = ("arrived_ns", "enqueued_ns", "processing_start_ns", "first_token_ns", "finish_ns")

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def expect(name: str, exc: type[BaseException], fn, must_contain: str = "") -> None:
    try:
        fn()
    except exc as e:
        ok = must_contain.lower() in str(e).lower()
        check(name, ok, f"{type(e).__name__}: {str(e)[:100]}")
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}（期望 {exc.__name__}）：{e}")
    else:
        check(name, False, "本该报错，却成功了")


def fake_done(base: int, *, out_tokens: int = 64, error: str | None = None) -> dict:
    """造一份形状与 SSE done 一致的记录。时间点都是单调递增的 ns。

    注意：这是**管道测试的夹具**，不是实验数据。数值只为验"存进去=读出来"，
    不许出现在任何报告里。
    """
    arrived = base
    return {
        "type": "done",
        "request_id": "x",
        "arrived_ns": arrived,
        "enqueued_ns": arrived + 200_000,
        "processing_start_ns": arrived + 260_000,
        "first_token_ns": arrived + 112_000_000,
        "finish_ns": arrived + 1_800_000_000,
        "prompt_tokens": 201,
        "tokenize_ms": 0.618,
        "output_tokens": out_tokens,
        "finish_reason": "length",
        "timings_ms": {},
        "engine_segments_ms": {},
        "engine_metrics_s": {"queued_ts": 1.234, "arrival_time": 1.767e9},
        "align_ms": {},
        "points_align_ms": {},
        "error": error,
    }


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="p1_writer_"))
    dbfile = tmp / "obs.db"

    # ---------------------------------------------------------------- 1 建库与版本闸
    store = obsdb.ObsDB(dbfile)
    check("空库自动建表，user_version=当前版本",
          obsdb.schema_version(store.conn) == obsdb.SCHEMA_VERSION,
          f"v{obsdb.schema_version(store.conn)}")
    check("连接是 WAL 模式",
          store.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal")
    check("外键是打开的",
          int(store.conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1)

    bad = tmp / "badver.db"
    bconn = obsdb.connect(bad)
    obsdb.apply_schema(bconn)
    bconn.execute("PRAGMA user_version = 99")
    bconn.close()
    expect("版本不符拒绝打开（不自动迁移）", obsdb.SchemaVersionError,
           lambda: obsdb.ObsDB(bad), "schema 版本")

    # ---------------------------------------------------------------- 2 run 生命周期
    manifest = tmp / "selftest-manifest.yaml"
    manifest.write_text(
        "run_id: t-writer\nseed: 101\narrival_rate_rps: 3.5\n"
        "# 自检用假 manifest，不代表任何实验\n", encoding="utf-8")
    spec = build_run_spec(
        run_id="t-writer", policy="passthrough", arrival_rate_rps=3.5, seed=101,
        prompt_mix="short", duration_s=60.0, manifest_path=str(manifest),
        model="Qwen3-8B", model_revision="b968826", dtype="bfloat16",
        warmup_count=1,
    )
    check("manifest 哈希与 conf 哈希都取到了",
          len(spec.manifest_sha256) == 64 and len(spec.config_sha256) == 64,
          f"manifest={spec.manifest_sha256[:8]}… conf={spec.config_sha256[:8]}…")
    check("git 提交号非空（可追溯）", len(spec.git_commit) >= 7, spec.git_commit[:8])
    store.start_run(spec)
    expect("同一 run_id 不许重复 start", obsdb.RunExistsError,
           lambda: store.start_run(spec), "已存在")
    check("run 初始状态 running", store.run_status("t-writer") == "running")

    # ---------------------------------------------------------------- 3 行构造契约
    expect("done 缺原始 ns 直接报错（契约破坏要当场炸）", KeyError,
           lambda: request_row(run_id="t-writer", request_id="q-bad", prompt_class="short",
                               max_tokens=64, done={"output_tokens": 64}),
           "缺原始时间点")
    expect("有 sent 没 planned 不许写", ValueError,
           lambda: request_row(run_id="t-writer", request_id="q-bad2", prompt_class="short",
                               max_tokens=64, sent_ns=10, status="timeout"),
           "planned_ns")
    expect("planned 晚于 sent 不许写（不是同一个钟）", ValueError,
           lambda: request_row(run_id="t-writer", request_id="q-bad3", prompt_class="short",
                               max_tokens=64, planned_ns=200, sent_ns=100, status="timeout"),
           "sent_ns < planned_ns")
    expect("没有 done 又没给 status 不许写", ValueError,
           lambda: request_row(run_id="t-writer", request_id="q-bad4", prompt_class="short",
                               max_tokens=64),
           "status")

    # ---------------------------------------------------------------- 4 写真实形状的行
    base = 10_000_000_000
    rows = []
    expected = {}
    for i in range(3):
        rid = f"q-{i}"
        done = fake_done(base + i * 2_000_000_000)
        r = request_row(
            run_id="t-writer", request_id=rid, prompt_class="short", max_tokens=64,
            planned_ns=base + i * 2_000_000_000 - 500_000,
            sent_ns=base + i * 2_000_000_000 - 300_000,
            done=done,
        )
        rows.append(r)
        expected[rid] = done

    # warmup：不经负载器，planned/sent 都是 NULL
    warm_done = fake_done(base - 5_000_000_000)
    rows.append(request_row(run_id="t-writer", request_id="warm-0", prompt_class="short",
                            max_tokens=64, done=warm_done, is_warmup=True))
    # 超时：客户端放弃，没有 done
    rows.append(request_row(run_id="t-writer", request_id="q-timeout", prompt_class="short",
                            max_tokens=64, planned_ns=base, sent_ns=base + 1000,
                            status="timeout", error="read timeout"))

    n = store.insert_requests([r.params() for r in rows])
    check("5 条写入成功（3 success + 1 warmup + 1 timeout）", n == 5, f"n={n}")

    # ---------------------------------------------------------------- 5 无损性
    got = {r["request_id"]: r for r in store.raw_requests("t-writer", include_warmup=True)}
    check("读回条数一致", len(got) == 5, f"{len(got)}")
    same = True
    for rid, done in expected.items():
        for k in ("arrived_ns", "enqueued_ns", "processing_start_ns",
                  "first_token_ns", "finish_ns"):
            if got[rid][k] != done[k]:
                same = False
                print(f"    {rid}.{k}: 库 {got[rid][k]} != 源 {done[k]}")
    check("五个原始 ns 逐位相等（无精度损失）", same)

    check("timeout 行的服务端时间点全为 NULL（不补 0）",
          all(got["q-timeout"][k] is None for k in
              ("arrived_ns", "enqueued_ns", "processing_start_ns",
               "first_token_ns", "finish_ns")))
    check("warmup 行的 planned/sent 为 NULL 且 is_warmup=1",
          got["warm-0"]["planned_ns"] is None and got["warm-0"]["is_warmup"] == 1)
    check("engine_metrics_json 原样落库",
          '"queued_ts"' in (got["q-0"]["engine_metrics_json"] or ""))

    # ---------------------------------------------------------------- 6 从库重算 == 源数据重算
    diff = []
    for rid in ("q-0", "q-1", "q-2"):
        row = got[rid]
        src = {k: expected[rid][k] for k in POINTS}
        src["output_tokens"] = expected[rid]["output_tokens"]
        src["planned_ns"] = row["planned_ns"]
        src["sent_ns"] = row["sent_ns"]
        db_raw = {k: row[k] for k in (*POINTS, "output_tokens", "planned_ns", "sent_ns")}
        if timing.derive(src) != timing.derive(db_raw):
            diff.append((rid, timing.derive(db_raw), timing.derive(src)))
        # 再核一遍硬定义：ttft = first_token - arrived
        hard = round((row["first_token_ns"] - row["arrived_ns"]) / 1e6, 3)
        if timing.derive(db_raw)["ttft_ms"] != hard:
            diff.append((rid, "ttft", timing.derive(db_raw)["ttft_ms"], hard))
    check("库里重算 == 源数据重算（ttft 硬核）", not diff, str(diff[:2]))

    lag = timing.client_lag_ms(got["q-0"]["planned_ns"], got["q-0"]["sent_ns"])
    check("client_lag = sent - planned（0.2 ms）", lag == 0.2, f"{lag} ms")
    check("warmup 的 client_lag 是 None（没有计划时刻，不编）",
          timing.client_lag_ms(got["warm-0"]["planned_ns"], got["warm-0"]["sent_ns"]) is None)

    # ---------------------------------------------------------------- 7 统计口径
    check("默认查询剔除 warmup（4 条）",
          len(store.raw_requests("t-writer")) == 4,
          f"{len(store.raw_requests('t-writer'))}")
    cnt = store.conn.execute(
        """SELECT
             SUM(CASE WHEN status <> 'client_overflow' THEN 1 ELSE 0 END) AS submitted,
             SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS ok,
             SUM(CASE WHEN status = 'timeout' THEN 1 ELSE 0 END) AS timeout
           FROM requests WHERE run_id = ? AND is_warmup = 0""", ("t-writer",)
    ).fetchone()
    check("B.9 口径可从库直接聚合（分母=提交数，失败分列）",
          (cnt["submitted"], cnt["ok"], cnt["timeout"]) == (4, 3, 1),
          f"submitted={cnt['submitted']} success={cnt['ok']} timeout={cnt['timeout']}")

    # ---------------------------------------------------------------- 8 事务原子性
    before = store.conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    bad_rows = [
        request_row(run_id="t-writer", request_id="q-tx-0", prompt_class="short",
                    max_tokens=64, done=fake_done(base + 9_000_000_000)).params(),
        request_row(run_id="t-writer", request_id="q-tx-1", prompt_class="short",
                    max_tokens=64, done=fake_done(base + 9_100_000_000)).params(),
    ]
    # 第三条把 status 改成库里没有的枚举值
    bad = list(RequestRow(run_id="t-writer", request_id="q-tx-2", arrived_ns=base,
                          prompt_class="short", max_tokens=64, status="success_rate").params())
    bad_rows.append(tuple(bad))
    expect("整批含坏行 -> 抛 IntegrityError", sqlite3.IntegrityError,
           lambda: store.insert_requests(bad_rows), "CHECK")
    after = store.conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    check("坏批回滚干净（一行都没留下）", before == after, f"{before} -> {after}")

    expect("success 但缺 arrived 被库挡住", sqlite3.IntegrityError,
           lambda: store.insert_requests([RequestRow(
               run_id="t-writer", request_id="q-null", arrived_ns=None,
               prompt_class="short", max_tokens=64, status="success").params()]),
           "CHECK")
    expect("未知 run 的行进不来（外键）", sqlite3.IntegrityError,
           lambda: store.insert_requests([RequestRow(
               run_id="no-such-run", request_id="q-x", arrived_ns=1,
               prompt_class="short", max_tokens=64, status="success",
               finish_ns=2).params()]),
           "FOREIGN KEY")

    # ---------------------------------------------------------------- 9 收尾与重开
    store.finish_run("t-writer")
    row = store.conn.execute(
        "SELECT status, finished_ns FROM runs WHERE run_id='t-writer'").fetchone()
    check("finish_run 改状态并记结束时刻",
          row["status"] == "finished" and row["finished_ns"] is not None,
          f"{row['status']} / {row['finished_ns']}")
    expect("finish 未知 run 报错", KeyError,
           lambda: store.finish_run("no-such-run"), "run_id")
    expect("非法终态被拒", ValueError,
           lambda: store.finish_run("t-writer", status="done"), "finished")

    # 列集合一致 + params() 按列名逐一对得上（顺序可以不同，因为 params 是按名取的；
    # 但少一列就会静默丢数据，多一列会静默写 NULL，所以两个方向都要查）
    fields = {f.name for f in dataclasses.fields(RequestRow)}
    cols_ok = set(REQUEST_COLUMNS) == fields
    sample = rows[0]
    by_name = dict(zip(REQUEST_COLUMNS, sample.params()))
    vals_ok = all(by_name[f] == getattr(sample, f) for f in fields)
    check("列集合与 dataclass 字段一致，且 params() 逐列对得上", cols_ok and vals_ok,
          f"{len(REQUEST_COLUMNS)} 列 / 缺={sorted(fields - set(REQUEST_COLUMNS))} "
          f"多={sorted(set(REQUEST_COLUMNS) - fields)}")
    store.close()

    store2 = obsdb.ObsDB(dbfile)
    n2 = store2.conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    check("关库重开数据仍在（WAL 已落盘）", n2 == 5, f"n={n2}")
    check("重开后 run 仍是 finished", store2.run_status("t-writer") == "finished")
    store2.close()

    failed = [n for n, ok, _ in _results if not ok]
    print()
    print(f"共 {len(_results)} 项，PASS {len(_results) - len(failed)}，FAIL {len(failed)}")
    if failed:
        print("失败项：" + "；".join(failed))
        return 1
    print("WRITER OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
