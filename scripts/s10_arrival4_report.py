#!/usr/bin/env python3
"""scripts/s10_arrival3_report.py — arrival 第四 pilot：6 槽/target6、1.5→2.8/3.0、三 seed。

只读原始 requests，复用 s10_pilot_report.score_run（v4 判据）：
  base<=300；fault>=max(350,1.5*base)；after<=base*1.15；undo>=0.90*after。
每档 ≥2/3 资格；两档都成立取 3.0。

输出：
  docs/tables/s10_arrival4.csv
  docs/reports/S10-arrival4-results.md
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from p1.observe import db as obsdb  # noqa: E402
from s10_pilot_report import score_run  # noqa: E402

OUT = REPO / "docs" / "tables"
REPORT = REPO / "docs" / "reports" / "S10-arrival4-results.md"
BANDS = ("r28b6", "r30b6")
SEEDS = (977, 978, 979)


def main() -> int:
    store = obsdb.ObsDB(obsdb.DEFAULT_DB_PATH)
    try:
        rows = []
        for band in BANDS:
            for s in SEEDS:
                r = score_run(store, f"a-arrival-{band}-s{s}", "resize_capacity")
                r.update({"band": band, "class": "arrival"})
                rows.append(r)
    finally:
        store.close()

    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "s10_arrival4.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"  wrote docs/tables/s10_arrival4.csv ({len(rows)} 行)")

    lines = ["# arrival 第四 pilot 结果（6 槽/target6，2.8/3.0）", "",
             "pilot 只选档，不进 v5 G6/G7；资格按 conf/s10_v2.yaml v4。", "",
             "| run | 档 | 基线 | 故障 | 处置后 | 偏移 | 撤销 | 余量 | 资格 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['run_id']} | {r['band']} | {r['base_ms']} | {r['fault_ms']} | "
                     f"{r['after_ms']} | {r['after_offset_pct']}% | {r['undo_ms']} | "
                     f"{r['fault_margin_x']}× | {'YES' if r['eligible'] else 'no'} |")
    lines += ["", "## 选择", ""]
    chosen = None
    counts = {}
    for band in BANDS:
        sub = [r for r in rows if r["band"] == band]
        ok = sum(r["eligible"] for r in sub)
        counts[band] = ok
        lines.append(f"- {band}: {ok}/3 资格；基线 {min(r['base_ms'] for r in sub)}–"
                     f"{max(r['base_ms'] for r in sub)}，故障余量 "
                     f"{min(r['fault_margin_x'] for r in sub)}–{max(r['fault_margin_x'] for r in sub)}×")
        if chosen is None and ok >= 2:
            chosen = band
    if chosen:
        lines.append(f"\n**建议：{chosen}**（≥2/3；两档都过时取低阶跃）。")
    else:
        lines.append("\n**无档 ≥2/3**：两档均 <2/3：停止 arrival 迭代，按“当前动作/配置下不可恢复”写报告，不再换 seed。")
    lines += ["", "数据边界：seed 971–973 只用于选档；v5 需全新评估 seed。", ""]
    REPORT.write_text("\n".join(lines), encoding="utf-8")
    print(f"  wrote {REPORT.relative_to(REPO)}")
    print(f"  counts: {counts}, chosen={chosen}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
