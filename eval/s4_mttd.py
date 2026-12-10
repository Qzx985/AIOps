"""S4 的 MTTD 与误报率出数（G4 判据）。

**只有本目录下的程序能读 `ground_truth/`**（AGENT.md B.12）。
`src/p1/diag/` 只产告警，不知道哪次变更是故障；把两边拼起来算 MTTD 是这里的职责。

两个数都要按 ADR 0005 D-26 的双口径报：

    detector_lag    = detected_at_ns - window_end_ns     恒 0（窗口关闭即评估）
    onset_to_detect = detected_at_ns - fault_onset_ns    真实 MTTD

误报率的分母是**正常窗口**，两类分开报，不合并：
  - 跨 run 的正常 run（S3 基线三组）—— 反映 run 间方差
  - 故障 run 自己的故障前段 —— 反映同 run 内的正常波动
合并成一个数会把 run 间方差藏起来。

跑法：`PYTHONPATH=src ~/.venvs/p1/bin/python eval/s4_mttd.py`
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import rules as dg  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

TRUTH_DIR = REPO / "eval/ground_truth"

# 正常 run：跨 run 基线（conf/slo_v3.yaml::fp_baseline.runs_from_s3）
NORMAL_RUNS = ["m-short-fcfs-r2-s101", "m-short-fcfs-r3-s101", "m-short-budget-r3-s101"]


def load_truth(run_id: str) -> dict[str, Any] | None:
    p = TRUTH_DIR / f"{run_id}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def fault_runs(store: obsdb.ObsDB, *, include_pilots: bool = False) -> list[str]:
    """有 ground truth 的 run = 故障 run。名字不参与判断（run_id 前缀是残余泄漏）。

    默认只取正式 run：pilot 是 exploratory，混进 MTTD 汇总会把
    "三类各 3 个 seed" 变成"各 4 个且其中一个强度不同"。要看 pilot 时显式打开。
    """
    out = []
    for p in sorted(TRUTH_DIR.glob("*.json")):
        if p.stem.startswith("s4-pilot-") and not include_pilots:
            continue
        if store.run_status(p.stem) == "finished":
            out.append(p.stem)
    return out


def false_positive_table(store: obsdb.ObsDB, rules, det,
                         *, include_pilots: bool = False) -> dict[str, Any]:
    """正常窗口上的越线统计。用 evaluate_run 的窗报表（它把每个窗的每个判据都算了）。"""
    rows = []
    for rid in NORMAL_RUNS:
        reports, _ = dg.evaluate_run(store, rid, rules, det)
        full = [r for r in reports if not r.window.partial]
        for rep in full:
            rows.append({"run": rid, "window": rep.window.index,
                         "source": "normal_run",
                         "metrics": {k: v["value"] for k, v in rep.metrics.items()}})
    # 故障 run 的故障前窗
    for rid in fault_runs(store, include_pilots=include_pilots):
        truth = load_truth(rid)
        if truth is None:
            continue
        onset_s = float(truth["fault_onset_s"])
        t0 = store.conn.execute(
            "SELECT load_t0_ns FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
        if t0 is None:
            continue
        onset_ns = int(t0) + int(onset_s * 1e9)
        reports, _ = dg.evaluate_run(store, rid, rules, det)
        for rep in reports:
            if rep.window.partial or rep.window.end_ns > onset_ns:
                continue
            rows.append({"run": rid, "window": rep.window.index,
                         "source": "pre_fault",
                         "metrics": {k: v["value"] for k, v in rep.metrics.items()}})

    summary = {}
    for src in ("normal_run", "pre_fault"):
        sub = [r for r in rows if r["source"] == src]
        for rule in rules:
            vals = [r["metrics"][rule.name] for r in sub
                    if r["metrics"].get(rule.name) is not None]
            bad = [v for v in vals if rule.breached(v)]
            key = f"{src}|{rule.name}"
            summary[key] = {
                "windows": len(vals), "breaches": len(bad),
                "rate_pct": round(100 * len(bad) / len(vals), 1) if vals else None,
                "max_value": round(max(vals), 1) if vals else None,
                "threshold": rule.threshold,
            }
    return {"rows": rows, "summary": summary}


def mttd_table(store: obsdb.ObsDB, rules, *, include_pilots: bool = False) -> list[dict[str, Any]]:
    """每个故障 run × 每条规则：**onset 之后**首个事件相对 fault_onset 的延迟。

    为什么不直接取"第一个告警"：正式 9 组里出现过 onset **之前**就报警的情况
    （`f-len-s102` 的排队规则在 w1 报 202.3 ms，比阈值高 2.3）。若拿它当首个告警，
    MTTD 会是 −24 s —— 那不是"检测得早"，那是误报。
    所以：onset 之前（`window_end_ns <= onset_ns`）的告警一律计入误报，
    MTTD 只从 `window_end_ns > onset_ns` 的窗口算起。

    还有一个细节：`merged_into IS NULL` 只取事件头，被合并的行指向同一事件，
    重复计数会把 MTTD 算小。
    """
    out = []
    for rid in fault_runs(store, include_pilots=include_pilots):
        truth = load_truth(rid)
        if truth is None:
            continue
        t0 = store.conn.execute(
            "SELECT load_t0_ns FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
        if t0 is None:
            continue
        onset_ns = int(t0) + int(float(truth["fault_onset_s"]) * 1e9)
        for rule in rules:
            row = store.conn.execute(
                """SELECT incident_id, window_start_ns, window_end_ns, detected_at_ns,
                          observed_value, threshold
                     FROM incidents
                    WHERE run_id=? AND rule_name=? AND merged_into IS NULL
                      AND window_end_ns > ?
                    ORDER BY window_start_ns LIMIT 1""",
                (rid, rule.name, onset_ns)).fetchone()
            early = store.conn.execute(
                """SELECT COUNT(*) FROM incidents
                    WHERE run_id=? AND rule_name=? AND merged_into IS NULL
                      AND window_end_ns <= ?""",
                (rid, rule.name, onset_ns)).fetchone()[0]
            base = {"run": rid, "class": truth.get("fault_class"),
                    "rule": rule.name, "onset_ns": onset_ns,
                    "pre_onset_alerts": early}
            if row is None:
                out.append({**base, "detected": None,
                            "onset_to_detect_s": None, "detector_lag_s": None})
                continue
            out.append({
                **base, "detected": row["incident_id"],
                "observed": round(row["observed_value"], 1),
                "threshold": row["threshold"],
                "onset_to_detect_s": round((row["detected_at_ns"] - onset_ns) / 1e9, 2),
                "detector_lag_s": round((row["detected_at_ns"] - row["window_end_ns"]) / 1e9, 2),
            })
    return out


def main() -> int:
    import argparse  # noqa: PLC0415

    ap = argparse.ArgumentParser(description="S4 MTTD 与误报出数")
    ap.add_argument("--include-pilots", action="store_true",
                    help="把 s4-pilot-* 也算进故障 run（默认只算正式 9 组）")
    args = ap.parse_args()

    rules, det = dg.load_rules()
    store = obsdb.ObsDB(obsdb.DEFAULT_DB_PATH)
    try:
        fp = false_positive_table(store, rules, det,
                                  include_pilots=args.include_pilots)
        print(f"规则：{len(rules)} 条（阈值源 conf/slo_v3.yaml）"
              f"｜故障 run：{'含 pilot' if args.include_pilots else '仅正式 9 组'}\n")

        print("== 误报率（分母 = 正常整窗；残窗不计）==")
        print(f"{'来源':<12s} {'规则':<32s} {'窗':>3s} {'越线':>4s} {'误报率':>7s} "
              f"{'最大值':>8s} {'阈值':>7s} {'余量':>7s}")
        for key, s in fp["summary"].items():
            src, rule = key.split("|")
            name = {"normal_run": "跨 run 正常", "pre_fault": "故障前段"}[src]
            mv, thr = s["max_value"], s["threshold"]
            margin = "-" if (mv is None or not thr) else f"{(thr - mv) / thr * 100:+.0f}%"
            print(f"{name:<12s} {rule:<32s} {s['windows']:>3d} {s['breaches']:>4d} "
                  f"{(s['rate_pct'] if s['rate_pct'] is not None else -1):>6.1f}% "
                  f"{(mv if mv is not None else -1):>8.1f} "
                  f"{thr:>7.1f} {margin:>7s}")

        print("\n== MTTD（onset 之后的首个事件；onset 之前的告警计入误报）==")
        print(f"{'run':<22s} {'规则':<32s} {'obs':>9s} {'onset→detect':>13s} "
              f"{'det_lag':>8s} {'早报':>5s}")
        rows = mttd_table(store, rules, include_pilots=args.include_pilots)
        for r in rows:
            o = "-" if r["onset_to_detect_s"] is None else f"{r['onset_to_detect_s']:.2f}s"
            d = "-" if r["detector_lag_s"] is None else f"{r['detector_lag_s']:.2f}s"
            v = "-" if r.get("observed") is None else f"{r['observed']:.1f}"
            print(f"{r['run']:<22s} {r['rule']:<32s} {v:>9s} {o:>13s} {d:>8s} "
                  f"{r['pre_onset_alerts']:>5d}")

        print("\n== 按故障类汇总（每类 3 个 seed；只报散点，不报区间）==")
        by: dict[tuple[str, str], list[float]] = {}
        for r in rows:
            if r["onset_to_detect_s"] is None:
                continue
            by.setdefault((r["class"], r["rule"]), []).append(r["onset_to_detect_s"])
        for (cls, rule), vals in sorted(by.items()):
            vals.sort()
            print(f"  {cls:<10s} {rule:<32s} n={len(vals)} "
                  f"min/med/max = {vals[0]:.1f} / {vals[len(vals)//2]:.1f} / {vals[-1]:.1f} s")

        undetected = [r for r in rows if r["onset_to_detect_s"] is None]
        if undetected:
            print("\n未检出（该规则在这个 run 上 onset 之后一条告警都没产）：")
            for r in undetected:
                print(f"  {r['run']} × {r['rule']}")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
