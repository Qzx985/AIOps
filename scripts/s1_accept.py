#!/usr/bin/env python3
"""G1 验收：把"同 seed 可重放 / client_lag 达标 / 一条命令起停"变成可重跑的判据。

判据（PLAN §4 G1，三条原文）：
  1. 同 seed 重放序列 hash 一致
  2. client_lag P99 < 5 ms
  3. 一条命令起停

每条都从**库 + 产物**读，不信内存里的对象：
  - 序列 hash：按 manifest 重建计划，与 results/<run_id>/summary.json 里记的比对
  - client_lag：从 requests 表原始列重算（timing.client_lag_ms）
  - 起停：runs 有 started/finished、summary 记了 startup_seconds、git_dirty=0
另外附带几条自洽检查（分母口径、五段完整、warmup 剔除），它们出错时 G1 也站不住。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s1_accept.py            # 最近一个完成的 run
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s1_accept.py --run-id n-s101
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from p1.loadgen import open as lg  # noqa: E402
from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.run import Manifest  # noqa: E402
from p1.service.config import ServiceConfig  # noqa: E402

CLIENT_LAG_P99_LIMIT_MS = 5.0     # G1 原文
POINTS = ("arrived_ns", "enqueued_ns", "processing_start_ns",
          "first_token_ns", "finish_ns")

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def latest_finished(store: obsdb.ObsDB) -> str | None:
    """最近一次入库的 finished run。

    **不能按 `started_ns` 排序**（2026-12-09 实测踩到）：那是 `perf_counter_ns()`，
    在 Linux 上是 CLOCK_MONOTONIC，**按 VM 生命周期走**。WSL 的 VM 在两次 run 之间
    可能被回收重启，单调钟归零——库里就出现 smoke2=467.3 s、smoke3=71.7 s（后者
    实际更晚）这种倒挂。按它排序会让 `make accept` 悄悄验收一个很久以前的 run，
    而输出看起来一切正常（本次它验的是 s2-smoke2 而不是刚跑完的 s2-smoke4）。

    rowid 是 SQLite 的插入顺序，与"哪个 run 后写进库"严格一致，不受任何钟影响。
    B.6 要求的是"单次 run 内的时刻用单调钟"，跨 run 排序从来不在它的保证范围内。
    """
    row = store.conn.execute(
        "SELECT run_id FROM runs WHERE status='finished' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    return None if row is None else str(row["run_id"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--db", default=str(obsdb.DEFAULT_DB_PATH))
    args = ap.parse_args()

    store = obsdb.ObsDB(args.db)
    run_id = args.run_id or latest_finished(store)
    if not run_id:
        print("库里没有已完成的 run", file=sys.stderr)
        return 2
    run = store.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if run is None:
        print(f"没有 run_id={run_id}", file=sys.stderr)
        return 2
    print(f"验收 run = {run_id}（policy={run['policy']} seed={run['seed']} "
          f"rate={run['arrival_rate_rps']} discard={run['discard_start_s']}s）\n")

    # ---------------------------------------------------------------- ③ 起停
    check("一条命令起停：run 已 finished 且有起止时刻",
          run["status"] == "finished" and run["started_ns"] and run["finished_ns"]
          and run["finished_ns"] > run["started_ns"],
          f"{run['status']} {round((run['finished_ns'] - run['started_ns']) / 1e9, 1)}s")
    check("跑的时候仓库是干净的（git_dirty=0）", run["git_dirty"] == 0,
          f"commit {run['git_commit'][:8]}")

    # ---------------------------------------------------------------- 产物
    out = ROOT / "results" / run_id
    summary_path = out / "summary.json"
    sha_path = out / "manifest.sha256"
    check("results/<run_id>/ 三件套齐", summary_path.exists() and sha_path.exists()
          and (out / "known_gaps.json").exists())
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}

    recorded_manifest_sha = run["manifest_sha256"]
    file_sha = sha_path.read_text(encoding="utf-8").split()[0] if sha_path.exists() else ""
    check("manifest 哈希：库内 == results 记录", recorded_manifest_sha == file_sha,
          recorded_manifest_sha[:16])

    # ---------------------------------------------------------------- ① 序列 hash
    man = Manifest.load(run["manifest_path"])
    cfg = ServiceConfig.load(man.service_config)
    tok = lg.load_tokenizer(cfg.model)
    pool = lg.PromptPool.build(tok, tokenizer_id=cfg.model)
    plan = lg.build_plan(seed=man.seed, rate=man.arrival_rate_rps,
                         duration_s=man.duration_s, pool=pool,
                         prompt_mix=man.prompt_mix, max_tokens=man.max_tokens,
                         long_ratio=man.long_ratio, phases=man.phases)
    check("同 seed 重建的序列 hash == 记录值（G1-1）",
          plan.sha256() == summary.get("plan_sha256"),
          f"{plan.sha256()[:16]} vs {str(summary.get('plan_sha256'))[:16]}")

    # ---------------------------------------------------------------- ② client_lag
    rows = store.raw_requests(run_id)                     # 已剔除 warmup
    lags = [v for v in (timing.client_lag_ms(r["planned_ns"], r["sent_ns"]) for r in rows)
            if v is not None]
    p99 = timing.pct(lags, 0.99)
    check(f"client_lag P99 < {CLIENT_LAG_P99_LIMIT_MS} ms（G1-2）",
          p99 is not None and p99 < CLIENT_LAG_P99_LIMIT_MS,
          f"n={len(lags)} p50={timing.pct(lags, .5)} p99={p99} max={max(lags) if lags else None}")

    # ---------------------------------------------------------------- 附：口径自洽
    total = store.conn.execute(
        "SELECT COUNT(*) FROM requests WHERE run_id=? AND is_warmup=0", (run_id,)).fetchone()[0]
    warm = store.conn.execute(
        "SELECT COUNT(*) FROM requests WHERE run_id=? AND is_warmup=1", (run_id,)).fetchone()[0]
    check("warmup 单独标记且不入统计",
          warm == run["warmup_count"], f"warmup 行 {warm}，runs 记 {run['warmup_count']}")

    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    submitted = total - counts.get("client_overflow", 0)
    check("成功率分母 = 提交数（不含负载器自己丢的）",
          summary.get("submitted") == submitted,
          f"库算 {submitted}，summary {summary.get('submitted')}，"
          f"overflow {counts.get('client_overflow', 0)}")

    missing = sum(1 for r in rows if r["status"] == "success"
                  and any(r[k] is None for k in POINTS))
    check("所有 success 的五段齐全（无 NULL）", missing == 0, f"缺 {missing} 条")

    w = summary.get("window") or {}
    check("稳态窗口：kept + dropped == 全部请求",
          w.get("kept_n", 0) + w.get("dropped_n", 0) == len(rows),
          f"kept {w.get('kept_n')} + dropped {w.get('dropped_n')} vs {len(rows)}")
    store.close()

    failed = [n for n, ok, _ in _results if not ok]
    print()
    print(f"共 {len(_results)} 项，PASS {len(_results) - len(failed)}，FAIL {len(failed)}")
    if failed:
        print("G1 未通过，失败项：" + "；".join(failed))
        return 1
    print("G1 PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
