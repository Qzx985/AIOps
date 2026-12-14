#!/usr/bin/env python3
"""eval/s9_method_compare.py — 规则基线 vs 协变量归因，同一批事件上对比（S9 验收补充）。

任务书要求「比较简单规则和改进方法。报告从故障发生到告警的时间、正常窗口内的
误报数，以及首选根因判断正确的事件数和事件总数」。

检测段（阈值规则）两版共用，所以 MTTD 与误报数来自同一份 `incidents`，不重复算；
本脚本只补上**首选根因**这一列，并给出一个可审计的朴素基线：

    基线 = 按告警规则名直映射根因（没有协变量、没有基线窗、没有打分）
      service_queue_wait_p95_high -> arrival_surge        （队列积压 → 流量）
      short_ttft_p95_breach       -> batch_tail_effect    （首字尾延迟 → 批尾）
      error_rate_high             -> concurrency_limit_drop（失败 → 容量）

这是「只看得懂症状」的诊断能做到的代表，不是被调参过的强基线。另报一个
敏感性变体（把 short_ttft 也映射成 arrival_surge），避免"基线选得太弱"的质疑。

分母严格照 `conf/s5.yaml::evaluation.attribution`：
  - 只算正式 9 组 f-*；
  - 单位 = 事件头（`merged_into IS NULL`）；
  - 只算 onset 之后（`window_end_ns > onset_ns`）；
  - 正常组 `h-normal` 没有 onset，不在这里。

跑法：
    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s9_method_compare.py
    ... --json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

DB = REPO / "artifacts" / "obs" / "p1.db"
GT_DIR = REPO / "eval" / "ground_truth"
SPEC = REPO / "conf" / "s5.yaml"

FORMAL_RUNS = tuple(f"f-{cls}-s{seed}" for cls in ("arrival", "len", "conc")
                    for seed in (101, 102, 103))

# 朴素基线：规则名 -> 根因。写死在代码里而不是 conf/，因为它是**验收对照**，
# 不是预注册判据；放进 conf/ 会改 freeze..HEAD -- conf 的硬不变式。
BASELINE_MAP = {
    "service_queue_wait_p95_high": "arrival_surge",
    "short_ttft_p95_breach": "batch_tail_effect",
    "error_rate_high": "concurrency_limit_drop",
}
# 敏感性变体：把首字延迟也归给"流量"（很多值班手册就是这么写的）。
BASELINE_MAP_ALT = {**BASELINE_MAP, "short_ttft_p95_breach": "arrival_surge"}


def load_cause_map() -> tuple[dict[str, set[str]], dict[str, str]]:
    import yaml  # noqa: PLC0415

    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    cmap: dict[str, set[str]] = {}
    for c in spec["attribution"]["cause_vocabulary"]:
        cmap[c["key"]] = set(c.get("truth_class") or [])
    key_by_class = {cls: k for k, classes in cmap.items() for cls in classes}
    return cmap, key_by_class


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    _, key_by_class = load_cause_map()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    rows: list[dict[str, Any]] = []
    for rid in FORMAL_RUNS:
        p = GT_DIR / f"{rid}.json"
        if not p.exists():
            continue
        gt = json.loads(p.read_text(encoding="utf-8"))
        onset_s = gt.get("fault_onset_s")
        if onset_s is None:
            continue
        true_cause = key_by_class[gt["fault_class"]]
        t0 = con.execute("SELECT load_t0_ns FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
        onset_ns = int(t0) + int(float(onset_s) * 1e9)
        evs = con.execute(
            """SELECT incident_id, rule_name, window_end_ns, observed_value
                 FROM incidents
                WHERE run_id=? AND merged_into IS NULL AND window_end_ns > ?
                ORDER BY window_end_ns""", (rid, onset_ns)).fetchall()
        for e in evs:
            d = con.execute(
                "SELECT primary_cause FROM diagnoses WHERE incident_id=? "
                "ORDER BY created_at_ns DESC LIMIT 1", (e["incident_id"],)).fetchone()
            improved = d["primary_cause"] if d else None
            rows.append({
                "run_id": rid,
                "incident_id": e["incident_id"],
                "rule": e["rule_name"],
                "window_end_s": round((e["window_end_ns"] - t0) / 1e9, 1),
                "observed": round(float(e["observed_value"]), 1),
                "true_class": gt["fault_class"],
                "true_cause": true_cause,
                "baseline_cause": BASELINE_MAP.get(e["rule_name"]),
                "baseline_alt_cause": BASELINE_MAP_ALT.get(e["rule_name"]),
                "improved_cause": improved,
                "baseline_ok": BASELINE_MAP.get(e["rule_name"]) == true_cause,
                "baseline_alt_ok": BASELINE_MAP_ALT.get(e["rule_name"]) == true_cause,
                "improved_ok": improved == true_cause,
                "improved_null": improved is None,
            })
    con.close()

    n = len(rows)
    out = {
        "n_events": n,
        "runs": list(FORMAL_RUNS),
        "baseline_map": BASELINE_MAP,
        "baseline_map_alt": BASELINE_MAP_ALT,
        "baseline_correct": sum(r["baseline_ok"] for r in rows),
        "baseline_alt_correct": sum(r["baseline_alt_ok"] for r in rows),
        "improved_correct": sum(r["improved_ok"] for r in rows),
        "improved_null": sum(r["improved_null"] for r in rows),
        "by_class": {},
        "rows": rows,
    }
    for cls in sorted({r["true_class"] for r in rows}):
        sub = [r for r in rows if r["true_class"] == cls]
        out["by_class"][cls] = {
            "n": len(sub),
            "baseline_correct": sum(r["baseline_ok"] for r in sub),
            "baseline_alt_correct": sum(r["baseline_alt_ok"] for r in sub),
            "improved_correct": sum(r["improved_ok"] for r in sub),
            "improved_null": sum(r["improved_null"] for r in sub),
        }
    out["rule_counts"] = dict(Counter(r["rule"] for r in rows))

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    print(f"事件数 = {n}（正式 9 组、onset 后、事件头）")
    print(f"{'方法':<26s} {'判对':>4s} {'正确率':>7s} {'空根因':>5s}")
    print(f"{'规则直映射基线':<26s} {out['baseline_correct']:>4d} "
          f"{out['baseline_correct']/n*100:>6.1f}% {'-':>5s}")
    print(f"{'规则直映射（敏感性变体）':<26s} {out['baseline_alt_correct']:>4d} "
          f"{out['baseline_alt_correct']/n*100:>6.1f}% {'-':>5s}")
    print(f"{'协变量归因（改进）':<26s} {out['improved_correct']:>4d} "
          f"{out['improved_correct']/n*100:>6.1f}% {out['improved_null']:>5d}")
    print("\n按故障类：")
    for cls, s in out["by_class"].items():
        print(f"  {cls:<10s} n={s['n']} 基线 {s['baseline_correct']}｜"
              f"敏感性 {s['baseline_alt_correct']}｜改进 {s['improved_correct']} "
              f"(空 {s['improved_null']})")
    print("\n逐事件：")
    print(f"{'run':<18s} {'窗末s':>6s} {'规则':<30s} {'真值':<22s} "
          f"{'基线':<22s} {'改进':<22s} 判")
    for r in rows:
        print(f"{r['run_id']:<18s} {r['window_end_s']:>6.1f} {r['rule']:<30s} "
              f"{r['true_cause']:<22s} {str(r['baseline_cause']):<22s} "
              f"{str(r['improved_cause']):<22s} "
              f"{'✓' if r['improved_ok'] else ('∅' if r['improved_null'] else '✗')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
