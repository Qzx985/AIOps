#!/usr/bin/env python3
"""eval/s10_align.py — S10 混叠对照判定（c-burst vs c-conc，新 seed）。

判据唯一来源：`conf/s10.yaml::alignment`（容差 25%，种子 907–911）。
口径与 S5 相同：故障段整窗 [2,3,4] 跨 seed 池化 short.ttft p95；
但**容差由同配置重复噪声底推出**（52.4%），25% 是 5 seed 下可稳定判定的档位。

跑法：
    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s10_align.py
    ... --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import propose  # noqa: E402
from p1.diag import rules as dg  # noqa: E402
from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

WINDOWS = [2, 3, 4]
PASS, FAIL = "pass", "fail"


def fault_ttft(store: obsdb.ObsDB, run_id: str, windows: list[int]) -> list[float]:
    run = store.conn.execute(
        "SELECT load_t0_ns, discard_start_s, duration_s FROM runs WHERE run_id=?",
        (run_id,)).fetchone()
    if run is None or run["load_t0_ns"] is None:
        return []
    _rules, det = dg.load_rules()
    wins = dg.build_windows(int(run["load_t0_ns"]), float(run["discard_start_s"] or 0),
                            float(run["duration_s"]), float(det.get("window_s", 15)))
    by = {w.index: w for w in wins}
    lo, hi = by[windows[0]].start_ns, by[windows[-1]].end_ns
    return [s.ttft_ms for planned, s in dg.collect_samples(store.conn, run_id)
            if lo <= planned < hi and s.prompt_class == "short"
            and s.status == "success" and s.ttft_ms is not None]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    spec = propose.load_spec(version=4)
    cfg = spec["alignment"]
    tol = float(cfg["tolerance_pct"])
    seeds = [int(s) for s in cfg["seeds"]]

    store = obsdb.ObsDB(obsdb.DEFAULT_DB_PATH)
    try:
        per_seed, burst, conc, wins = [], [], [], []
        for s in seeds:
            b = fault_ttft(store, f"c-burst-s{s}", WINDOWS)
            c = fault_ttft(store, f"c-conc-s{s}", WINDOWS)
            burst += b
            conc += c
            for w in WINDOWS:
                for arm, rid in (("c-burst", f"c-burst-s{s}"), ("c-conc", f"c-conc-s{s}")):
                    vals = fault_ttft(store, rid, [w])
                    wins.append({"run_id": rid, "arm": arm, "seed": s,
                                 "window": w, "n": len(vals),
                                 "p95_ms": None if not vals else round(timing.pct(vals, 0.95), 1)})
            bx = timing.pct(b, 0.95)
            cx = timing.pct(c, 0.95)
            per_seed.append({"seed": s, "n_burst": len(b), "n_conc": len(c),
                             "p95_burst": None if bx is None else round(bx, 1),
                             "p95_conc": None if cx is None else round(cx, 1),
                             "delta_pct": None if (bx is None or cx is None)
                             else round(abs(bx - cx) / ((bx + cx) / 2) * 100, 1)})
        pb, pc = timing.pct(burst, 0.95), timing.pct(conc, 0.95)
        if pb is None or pc is None:
            out = {"verdict": FAIL, "reason": "有一臂没有样本", "per_seed": per_seed,
                   "windows": wins}
        else:
            delta = abs(pb - pc) / ((pb + pc) / 2) * 100
            out = {"spec_version": 4, "tolerance_pct": tol,
                   "verdict": PASS if delta <= tol else FAIL,
                   "n_burst": len(burst), "n_conc": len(conc),
                   "p95_burst": round(pb, 1), "p95_conc": round(pc, 1),
                   "delta_pct": round(delta, 1),
                   "per_seed": per_seed, "windows": wins}
    finally:
        store.close()

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if out["verdict"] == PASS else 1

    print(f"S10 混叠对照（容差 {tol:.0f}%，seed {seeds}）")
    for r in out["per_seed"]:
        print(f"  seed {r['seed']}: {r['p95_burst']} vs {r['p95_conc']} → {r['delta_pct']}%")
    if "p95_burst" in out:
        print(f"池化：burst n={out['n_burst']} p95={out['p95_burst']} ｜ "
              f"conc n={out['n_conc']} p95={out['p95_conc']} ｜ Δ={out['delta_pct']}%")
    print(f"判定：{out['verdict'].upper()}")
    return 0 if out["verdict"] == PASS else 1


if __name__ == "__main__":
    raise SystemExit(main())
