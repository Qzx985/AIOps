#!/usr/bin/env python3
"""稳态窗口对账：同一个 run，在"不丢弃"与"丢弃前 N 秒"两种口径下各是什么数。

用途有两层：
  1. 定量说明窗口规则值不值（丢掉的那几条到底占了 p95/p99 多少）
  2. 让窗口逻辑可以被独立复核——不依赖 run.py 的 summary

窗口定义只在 `p1.metrics.timing`（steady_window_start_ns / in_steady_window），
本脚本不另写一套判定。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/window_stats.py --run-id n-s101
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/window_stats.py --run-id n-s101 --discard 5
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402


def stats(rows, t0, discard_s, first_planned):
    start = timing.steady_window_start_ns(t0, discard_s, first_planned)
    kept, dropped = [], []
    for r in rows:
        (kept if timing.in_steady_window(r["planned_ns"], start) else dropped).append(r)
    ttft = [timing.derive(dict(r))["ttft_ms"] for r in kept]
    ttft = [v for v in ttft if v is not None]
    dt = [v for v in (timing.derive(dict(r))["ttft_ms"] for r in dropped) if v is not None]
    return {
        "discard_s": discard_s,
        "kept_n": len(kept),
        "dropped_n": len(dropped),
        "ttft_p50": timing.pct(ttft, 0.5),
        "ttft_p95": timing.pct(ttft, 0.95),
        "ttft_p99": timing.pct(ttft, 0.99),
        "ttft_max": max(ttft) if ttft else None,
        "dropped_ttft": {"n": len(dt), "p50": timing.pct(dt, 0.5),
                         "max": max(dt) if dt else None},
        "over_250": sum(1 for v in ttft if v > 250),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--db", default=str(obsdb.DEFAULT_DB_PATH))
    ap.add_argument("--discard", type=float, action="append", default=None,
                    help="额外的丢弃时长（可给多次）；默认先跑 run 自己的值")
    args = ap.parse_args()

    store = obsdb.ObsDB(args.db)
    run = store.conn.execute("SELECT * FROM runs WHERE run_id=?", (args.run_id,)).fetchone()
    if run is None:
        print(f"没有 run_id={args.run_id}", file=sys.stderr)
        return 2
    rows = store.raw_requests(args.run_id)
    first_planned = min((r["planned_ns"] for r in rows if r["planned_ns"] is not None),
                        default=None)
    print(f"run={args.run_id}  n={len(rows)}  "
          f"runs.discard_start_s={run['discard_start_s']}  "
          f"load_t0_ns={run['load_t0_ns']}")

    values = [run["discard_start_s"]] + (args.discard or [])
    seen = []
    for v in values:
        if v in seen:
            continue
        seen.append(v)
        s = stats(rows, run["load_t0_ns"], v, first_planned)
        print(f"  discard={s['discard_s']:>4g}s  kept={s['kept_n']:>3}  "
              f"dropped={s['dropped_n']:>2}  "
              f"ttft p50/p95/p99/max = {s['ttft_p50']}/{s['ttft_p95']}/"
              f"{s['ttft_p99']}/{s['ttft_max']}  >250ms={s['over_250']}  "
              f"丢弃段 p50/max={s['dropped_ttft']['p50']}/{s['dropped_ttft']['max']}")
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
