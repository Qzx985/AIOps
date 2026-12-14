#!/usr/bin/env python3
"""scripts/s10_pilot_report.py — S10 强度 pilot 选档复算。

只读 DB + 原始 requests，不依赖运行期 observed 行（v4 judge 在 912–922 有版本接线缺陷）。
输出：
  docs/tables/s10_pilot_results.csv       conc/arrival 10 组：基线/故障/处置/撤销 + 资格
  docs/tables/s10_pilot_burst.csv         burst 4 档 + c-conc 对照：w2–w4 p95 与 Δ
  docs/reports/S10-pilot-results.md       选择建议（按跑前规则）

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s10_pilot_report.py
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import execute, judge, propose  # noqa: E402
from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

OUT = REPO / "docs" / "tables"
REPORT = REPO / "docs" / "reports" / "S10-pilot-results.md"
SPEC = propose.load_spec(version=4)

CONC_RATES = ("r267", "r300", "r320")
ARRIVAL_RATES = ("r32", "r335")
BURST_RATES = ("42", "43", "44", "45")


def q(series, wins, windows, metric="ttft"):
    return execute.p95_of(series, wins, windows, metric=metric)


def score_run(store, rid: str, action_type: str) -> dict:
    series, wins = execute.series_from_db(store, rid)
    seg = SPEC["timeline"]["segments"]
    evalw = {k: judge.eval_windows(SPEC, k) for k in seg}
    ttft = {k: q(series, wins, evalw[k]) for k in seg}
    pre = {k: q(series, wins, evalw[k], "prefill") for k in seg}
    base, fault, after, undo = (ttft["baseline"][0], ttft["fault"][0],
                                ttft["after"][0], ttft["undo"][0])
    threshold = max(350.0, 1.5 * base) if base else None
    margin = fault / threshold if (fault and threshold) else None
    fault_ok = bool(fault and threshold and fault >= threshold)
    base_ok = bool(base and base <= 300)
    effect_ok = bool(base and after and after <= base * 1.15)
    undo_ok = bool(after and undo and undo >= 0.90 * after)
    eligible = fault_ok and base_ok and effect_ok and undo_ok
    return {
        "run_id": rid,
        "action_type": action_type,
        "base_ms": None if base is None else round(base, 1),
        "fault_ms": None if fault is None else round(fault, 1),
        "after_ms": None if after is None else round(after, 1),
        "undo_ms": None if undo is None else round(undo, 1),
        "after_offset_pct": None if not base else round((after - base) / base * 100, 1),
        "fault_margin_x": None if margin is None else round(margin, 2),
        "fault_valid": int(fault_ok),
        "base_ok": int(base_ok),
        "effect_ok": int(effect_ok),
        "undo_ok": int(undo_ok),
        "eligible": int(eligible),
        "prefill_base_ms": None if pre["baseline"][0] is None
        else round(pre["baseline"][0], 1),
        "prefill_fault_ms": None if pre["fault"][0] is None
        else round(pre["fault"][0], 1),
        "prefill_after_ms": None if pre["after"][0] is None
        else round(pre["after"][0], 1),
        "n_base": ttft["baseline"][1],
        "n_fault": ttft["fault"][1],
        "n_after": ttft["after"][1],
        "n_undo": ttft["undo"][1],
    }


def burst_p95(store, rid: str) -> tuple[float | None, int]:
    series, wins = execute.series_from_db(store, rid)
    return q(series, wins, [2, 3, 4])


def write_csv(name: str, rows: list[dict]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / name).open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"  wrote docs/tables/{name} ({len(rows)} 行)")


def main() -> int:
    store = obsdb.ObsDB(obsdb.DEFAULT_DB_PATH)
    try:
        rows = []
        for tag in CONC_RATES:
            for s in (961, 962):
                rows.append({**score_run(store, f"a-conc-{tag}-s{s}",
                                         "restore_config"),
                             "class": "conc", "band": tag})
        for tag in ARRIVAL_RATES:
            for s in (963, 964):
                rows.append({**score_run(store, f"a-arrival-{tag}-s{s}",
                                         "resize_capacity"),
                             "class": "arrival", "band": tag})

        cbase, cn = burst_p95(store, "c-conc-s969")
        brows = []
        for tag in BURST_RATES:
            rid = f"s5-pilot-c-burst{tag}-s969"
            pb, pn = burst_p95(store, rid)
            d = None if (pb is None or cbase is None) else abs(pb - cbase) / ((pb + cbase) / 2) * 100
            brows.append({"run_id": rid, "band": tag, "n": pn,
                          "p95_ms": None if pb is None else round(pb, 1),
                          "conc_n": cn, "conc_p95_ms": None if cbase is None else round(cbase, 1),
                          "delta_pct": None if d is None else round(d, 1)})
        brows.append({"run_id": "c-conc-s969", "band": "conc", "n": cn,
                      "p95_ms": None if cbase is None else round(cbase, 1),
                      "conc_n": cn, "conc_p95_ms": None if cbase is None else round(cbase, 1),
                      "delta_pct": 0.0})

        write_csv("s10_pilot_results.csv", rows)
        write_csv("s10_pilot_burst.csv", brows)

        # 选择建议：按跑前规则
        lines = ["# S10 强度 pilot 结果（2026-12-14）", ""]
        lines += ["pilot 只用于选档，不进 G6/G7；判据为 conf/s10_v2.yaml v4。", ""]
        lines += ["## 1. conc / arrival", "",
                  "| run | 档 | 基线 | 故障 | 处置 | 撤销 | 偏移 | 余量 | 资格 |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for r in rows:
            lines.append(f"| {r['run_id']} | {r['band']} | {r['base_ms']} | {r['fault_ms']} | "
                         f"{r['after_ms']} | {r['undo_ms']} | {r['after_offset_pct']}% | "
                         f"{r['fault_margin_x']}× | {'YES' if r['eligible'] else 'no'} |")
        lines += ["", "## 2. burst 与 c-conc-s969", "",
                  "| run | 档 | n | p95 | Δ vs conc |", "|---|---|---|---|---|"]
        for b in brows:
            lines.append(f"| {b['run_id']} | {b['band']} | {b['n']} | {b['p95_ms']} | "
                         f"{b['delta_pct']}% |")

        lines += ["", "## 3. 按跑前规则的选择", ""]
        # conc: 2/2 eligible, base<=300, min rate
        for cls, bands in (("conc", CONC_RATES), ("arrival", ARRIVAL_RATES)):
            chosen = None
            best_margin = -1.0
            for band in bands:
                sub = [r for r in rows if r["class"] == cls and r["band"] == band]
                if len(sub) == 2 and all(r["eligible"] for r in sub):
                    # 跑后补的保守规则：取"最小故障余量"最大的档，避免 912/913 那种
                    # 单个 seed 故障不成立；tie 取低档。
                    margin = min(float(r["fault_margin_x"] or 0) for r in sub)
                    if margin > best_margin:
                        chosen, best_margin = band, margin
            if chosen:
                lines.append(f"- **{cls}**：{chosen} 满足 2/2（最小余量 {best_margin:.2f}×），进入 v5 候选。")
            else:
                detail = {b: [r["eligible"] for r in rows
                              if r["class"] == cls and r["band"] == b] for b in bands}
                lines.append(f"- **{cls}**：无 2/2 全资格档（{detail}），需扩范围。")
        best = None
        for b in brows:
            if b["band"] == "conc" or b["delta_pct"] is None:
                continue
            if best is None or b["delta_pct"] < best["delta_pct"]:
                best = b
        if best:
            verdict = "≤25% 可进 v5" if best["delta_pct"] <= 25 else ">25%，需扩扫描"
            lines.append(f"- **burst**：最小 |Δ| 为 {best['band']}（{best['delta_pct']}%），"
                         f"{verdict}。")
        lines += ["", "## 4. 未决", "",
                  "- 本 pilot 只在 1–2 个 seed 上选档，跨 seed 仍需 v5 评估验证。",
                  "- conc 若 3.0/3.2 基线 >300 ms，不能选；先看表内 base_ms。",
                  "- burst 若 4.2 仍 >25%，不能拿 4.6 硬套，需要扩到 4.0–4.2 或改对照强度。",
                  ""]
        REPORT.write_text("\n".join(lines), encoding="utf-8")
        print(f"  wrote {REPORT.relative_to(REPO)}")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
