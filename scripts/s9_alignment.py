#!/usr/bin/env python3
"""scripts/s9_alignment.py — 混叠对照「P95 接近」的可达性复核（S9 验收补充）。

任务书要求「调整故障强度，使两组 TTFT 的 P95 接近。实验前定好允许的差值，报告中
列出实测差值和每个统计窗口的请求数」。正式 3 seed 的池化差 16.3% > 10% 未对齐，
而 pilot（4.6 rps，seed 101）是 4.5% 对齐——这不是"没调"，是**同配置跨 seed 的
噪声比容差大**。本脚本把三件事分开报：

  1. 逐 seed 的故障段 p95（w2–w4）与差；
  2. 3 seed 池化 p95 与 |Δ|/mean；
  3. 对两臂的请求池做 bootstrap（B=2000）：同一实验重复一次，
     |Δ|/mean ≤ 容差的概率是多少。它衡量"容差是否落在噪声里"，不是功效计算。

只读 requests，不读真值。

跑法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s9_alignment.py
"""

from __future__ import annotations

import csv
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from s5_align import fault_window_ttft  # noqa: E402

OUT = REPO / "docs" / "tables"
WINDOWS = [2, 3, 4]
TOL = 0.10
BOOT = 2000
SEEDS = (101, 102, 103)


def diff_pct(a: float, b: float) -> float:
    m = (a + b) / 2
    return abs(a - b) / m * 100 if m else float("inf")


def main() -> int:
    store = obsdb.ObsDB(obsdb.DEFAULT_DB_PATH)
    try:
        per_seed = []
        burst_all: list[float] = []
        conc_all: list[float] = []
        win_rows: list[dict[str, object]] = []
        for s in SEEDS:
            b = fault_window_ttft(store, f"c-burst-s{s}", WINDOWS)
            c = fault_window_ttft(store, f"c-conc-s{s}", WINDOWS)
            burst_all += b
            conc_all += c
            for arm, rid in (("c-burst", f"c-burst-s{s}"), ("c-conc", f"c-conc-s{s}")):
                for w in WINDOWS:
                    vals = fault_window_ttft(store, rid, [w])
                    win_rows.append({"run_id": rid, "arm": arm, "seed": s,
                                     "window": w, "n": len(vals),
                                     "p95_ms": round(timing.pct(vals, 0.95), 1)
                                     if vals else None})
            per_seed.append({"seed": s, "n_burst": len(b), "n_conc": len(c),
                             "p95_burst": round(timing.pct(b, 0.95), 1),
                             "p95_conc": round(timing.pct(c, 0.95), 1),
                             "delta_pct": round(diff_pct(timing.pct(b, 0.95),
                                                         timing.pct(c, 0.95)), 1)})
        pb = timing.pct(burst_all, 0.95)
        pc = timing.pct(conc_all, 0.95)
        delta = diff_pct(pb, pc)

        # pilot：seed 101、4.6 rps，和正式 c-conc-s101 同窗比
        bp = fault_window_ttft(store, "s5-pilot-c-burst46-s101", WINDOWS)
        cp = fault_window_ttft(store, "c-conc-s101", WINDOWS)
        pbp, pcp = timing.pct(bp, 0.95), timing.pct(cp, 0.95)

        # bootstrap：两臂各自有放回重采样，看 |Δ|/mean 落在容差内的概率
        rng = random.Random(20261214)
        pass_n = 0
        for _ in range(BOOT):
            rb = [burst_all[rng.randrange(len(burst_all))] for _ in range(len(burst_all))]
            rc = [conc_all[rng.randrange(len(conc_all))] for _ in range(len(conc_all))]
            if diff_pct(timing.pct(rb, 0.95), timing.pct(rc, 0.95)) <= TOL * 100:
                pass_n += 1
        pass_prob = pass_n / BOOT

        rows = []
        for r in per_seed:
            rows.append({"study": "formal_3seed", **r, "note": "逐 seed 差值不作判定"})
        rows.append({"study": "pilot_4.6_seed101", "seed": 101,
                     "n_burst": len(bp), "n_conc": len(cp),
                     "p95_burst": round(pbp, 1), "p95_conc": round(pcp, 1),
                     "delta_pct": round(diff_pct(pbp, pcp), 1),
                     "note": "pilot 单 seed 对齐，不能外推到 3 seed"})
        rows.append({"study": "formal_pooled", "seed": "101/102/103",
                     "n_burst": len(burst_all), "n_conc": len(conc_all),
                     "p95_burst": round(pb, 1), "p95_conc": round(pc, 1),
                     "delta_pct": round(delta, 1),
                     "note": f"bootstrap 重复实验落在 ±{TOL*100:.0f}% 内的概率 "
                             f"{pass_prob*100:.1f}%（B={BOOT}）"})

        OUT.mkdir(parents=True, exist_ok=True)
        with (OUT / "s9_alignment.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        with (OUT / "s9_alignment_windows.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(win_rows[0].keys()))
            w.writeheader()
            w.writerows(win_rows)
        print(f"  wrote docs/tables/s9_alignment.csv  ({len(rows)} 行)")
        print(f"  wrote docs/tables/s9_alignment_windows.csv  ({len(win_rows)} 行)")
        print(f"正式池化：burst n={len(burst_all)} p95={pb:.1f} ｜ "
              f"conc n={len(conc_all)} p95={pc:.1f} ｜ Δ={delta:.1f}% "
              f"（容差 {TOL*100:.0f}%）")
        print(f"pilot（4.6 rps, seed101）：Δ={diff_pct(pbp, pcp):.1f}%")
        print(f"bootstrap：重复实验对齐概率 {pass_prob*100:.1f}%（B={BOOT}）")
        for r in per_seed:
            print(f"  seed {r['seed']}: {r['p95_burst']} vs {r['p95_conc']} "
                  f"→ {r['delta_pct']}%")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
