#!/usr/bin/env python3
"""eval/s10_score.py — S10 三项终局评测（G6 / G7 / 机制判据）。

判据唯一来源：`conf/s10.yaml`（v3）；本文件不另写阈值，只负责取数、调用
`src/p1/agent/judge.py::judge_run_v3`、排表。

三组数据（跑前写死，见 conf/s10.yaml::data_split）：
  G6  = a-* 种子 902/903，3 类 × 2
  G7  = h-* 种子 904/905，3 类 × 2 + 正常组 2
  对齐 = c-burst / c-conc 种子 907–911（由 eval/s10_align.py 单独判）

三种结论：pass / fail / not_measured。判不了不是不通过。

跑法：
    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s10_score.py --set g6
    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s10_score.py --set g7 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import execute, judge, propose  # noqa: E402
from p1.diag import rules as dg  # noqa: E402
from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

GT_DIR = REPO / "eval" / "ground_truth"
PASS, FAIL, NOT_MEASURED = "pass", "fail", "not_measured"
CLASSES = ("conc", "arrival", "len")


def runs_for(set_name: str) -> list[str]:
    if set_name == "g6":
        return [f"a-{c}-s{s}" for c in CLASSES for s in (912, 913, 914)]
    if set_name == "g7":
        return ([f"h-{c}-s{s}" for c in CLASSES for s in (915, 916, 917)]
                + [f"h-normal-s{s}" for s in (915, 916)])
    raise ValueError(f"未知 set {set_name!r}，只有 g6 / g7")


def load_gt(run_id: str) -> dict[str, Any]:
    p = GT_DIR / f"{run_id}.json"
    if not p.exists():
        raise SystemExit(f"缺真值 {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def mechanism(store: obsdb.ObsDB, run_id: str, wins: list[Any],
              spec: dict) -> dict[str, Any]:
    """机制观察：短 prefill / 短排队 / 混装批次（只报不判，TTFT 单列）。"""
    by = {w.index: w for w in wins}
    seg = judge.eval_windows(spec, "after")
    lo, hi = by[seg[0]].start_ns, by[seg[-1]].end_ns
    rows = store.conn.execute(
        "SELECT * FROM requests WHERE run_id=? AND is_warmup=0 "
        "AND planned_ns>=? AND planned_ns<? AND status='success'",
        (run_id, int(lo), int(hi))).fetchall()
    q, pf, tt = [], [], []
    for r in rows:
        if str(r["prompt_class"]) != "short":
            continue
        d = timing.derive(dict(r))
        q.append(d["queue_wait_ms"])
        pf.append(d["prefill_ms"])
        tt.append(d["ttft_ms"])
    q = [v for v in q if v is not None]
    pf = [v for v in pf if v is not None]
    tt = [v for v in tt if v is not None]
    return {
        "short_queue_p95_ms": None if not q else round(timing.pct(q, 0.95), 1),
        "short_prefill_p95_ms": None if not pf else round(timing.pct(pf, 0.95), 1),
        "short_ttft_p95_ms": None if not tt else round(timing.pct(tt, 0.95), 1),
        "n_short": len(q),
        "note": "机制观察，只报不判；len 的 TTFT 不冒充恢复",
    }


def score_remediation(store: obsdb.ObsDB, run_id: str, gt: dict,
                      spec: dict) -> dict[str, Any]:
    series, wins = execute.series_from_db(store, run_id)
    seg = spec["timeline"]["segments"]
    evalw = {k: judge.eval_windows(spec, k) for k in seg}
    ttft = {k: execute.p95_of(series, wins, evalw[k], metric="ttft") for k in seg}
    pre = {k: execute.p95_of(series, wins, evalw[k], metric="prefill") for k in seg}
    inc = judge.incident_counts(store, run_id, spec, wins)
    min_n = int(spec["prerequisites"]["min_samples"])
    n = {k: ttft[k][1] for k in ttft}
    used = ["baseline", "fault", "after", "undo"]
    short = [k for k in used if n[k] < min_n]
    action_type = gt["remediation"]["action_type"]

    if short:
        res = {"spec_version": 4, "verdict": NOT_MEASURED, "fail_mode": "undersized",
               "reason": f"段内样本不足 {min_n}：{short}"}
    else:
        res = judge.judge_run_v3(
            spec, action_type=action_type,
            base_ttft=ttft["baseline"][0], fault_ttft=ttft["fault"][0],
            after_ttft=ttft["after"][0],
            base_prefill=pre["baseline"][0], fault_prefill=pre["fault"][0],
            after_prefill=pre["after"][0],
            breach_after=inc["after"]["windows"],
            undo_ttft=ttft["undo"][0], breach_undo=inc["undo"]["windows"])

    eff = res.get("effect") or {}
    return {
        "run_id": run_id,
        "kind": "remediation",
        "fault_class": gt.get("fault_class"),
        "seed": gt.get("seed"),
        "action_type": action_type,
        "p95_ttft_ms": {k: (None if v[0] is None else round(float(v[0]), 1))
                        for k, v in ttft.items()},
        "p95_prefill_ms": {k: (None if v[0] is None else round(float(v[0]), 1))
                           for k, v in pre.items()},
        "n": n,
        "breach_windows": {k: v["windows"] for k, v in inc.items()},
        "verdict": res["verdict"],
        "fail_mode": res.get("fail_mode"),
        "effect_metric": eff.get("metric"),
        "effect_p95_after": eff.get("p95_after_ms", eff.get("p95_prefill_after_ms")),
        "effect_offset_pct": eff.get("offset_pct"),
        "effect_target_ms": eff.get("target_ms"),
        "effect_verdict": eff.get("verdict"),
        "undo_verdict": (res.get("undo") or {}).get("verdict"),
        "reason": res.get("reason") or eff.get("reason"),
        "judgement": res,
        "mechanism": mechanism(store, run_id, wins, spec),
    }


def score_normal(store: obsdb.ObsDB, run_id: str, gt: dict) -> dict[str, Any]:
    rules, det = dg.load_rules()
    reports, incidents = dg.evaluate_run(store, run_id, rules, det)
    undecided = [f"{rep.window.index}/{name}" for rep in reports
                 for name, m in rep.metrics.items() if m["verdict"] == "判不了"]
    heads = len([i for i in incidents if not i.merged_into])
    if not reports:
        res = {"spec_version": 4, "verdict": NOT_MEASURED,
               "fail_mode": "not_measured", "reason": "没有可评的窗"}
    elif undecided:
        res = {"spec_version": 4, "verdict": NOT_MEASURED, "fail_mode": "undersized",
               "reason": f"{len(undecided)} 项判不了，如 {undecided[:2]}"}
    elif heads == 0:
        res = {"spec_version": 4, "verdict": PASS, "event_heads": 0}
    else:
        res = {"spec_version": 4, "verdict": FAIL, "event_heads": heads,
               "reason": f"正常组误报 {heads} 个事件"}
    return {"run_id": run_id, "kind": "normal", "fault_class": None,
            "seed": gt.get("seed"), "verdict": res["verdict"],
            "fail_mode": res.get("fail_mode"), "reason": res.get("reason"),
            "judgement": res}


def reproducibility(spec: dict, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同类别 3 个 seed：≥2 个单独通过；通过的 seed 之间 after 不散。"""
    tol = float(spec["judgement"]["reproducibility"]["after_abs_diff_pct"])
    need = int(spec["judgement"]["reproducibility"].get("class_pass_min", 2))
    out = []
    for cls in CLASSES:
        sub = sorted([r for r in rows if r["fault_class"] == f"a-{cls}"],
                     key=lambda r: int(r["seed"]))
        passing = [r for r in sub if r["verdict"] == PASS]
        if len(passing) < need:
            out.append({"class": cls, "verdict": NOT_MEASURED if not passing else FAIL,
                        "rule": f"≥{need}/{len(sub)} 单独通过",
                        "pass_n": len(passing), "n": len(sub),
                        "reason": f"只有 {len(passing)} 个 seed 单独通过"})
            continue
        if cls == "len":
            vals = [r.get("effect_p95_after") for r in passing]
            ok = all(v is not None and v <= 300 for v in vals)
            out.append({"class": cls, "verdict": PASS if ok else FAIL,
                        "rule": f"通过 seed 的 short prefill 都 <=300 ms",
                        "values": vals, "pass_n": len(passing), "n": len(sub)})
            continue
        vals = [r.get("effect_p95_after") for r in passing]
        if any(v is None for v in vals):
            out.append({"class": cls, "verdict": NOT_MEASURED, "reason": "缺 after 数字"})
            continue
        mean = sum(vals) / len(vals)
        diff = (max(vals) - min(vals)) / mean * 100 if mean else None
        ok = diff is not None and diff <= tol
        out.append({"class": cls, "verdict": PASS if ok else FAIL,
                    "rule": f"通过 seed 的 after 极差 <= {tol:.0f}%",
                    "values": vals, "pass_n": len(passing), "n": len(sub),
                    "diff_pct": None if diff is None else round(diff, 1)})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", dest="set_name", choices=("g6", "g7"), required=True)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    spec = propose.load_spec(version=4)
    store = obsdb.ObsDB(obsdb.DEFAULT_DB_PATH)
    try:
        rows = []
        for rid in runs_for(args.set_name):
            gt = load_gt(rid)
            if gt.get("remediation"):
                rows.append(score_remediation(store, rid, gt, spec))
            else:
                rows.append(score_normal(store, rid, gt))
        repro = reproducibility(spec, [r for r in rows if r["kind"] == "remediation"])
        verdicts = [r["verdict"] for r in rows] + [r["verdict"] for r in repro]
        if NOT_MEASURED in verdicts:
            overall = NOT_MEASURED
        elif FAIL in verdicts:
            overall = FAIL
        else:
            overall = PASS
        out = {"set": args.set_name, "spec_version": 4, "verdict": overall,
               "rows": rows, "reproducibility": repro}
    finally:
        store.close()

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if out["verdict"] == PASS else (1 if out["verdict"] == FAIL else 2)

    print(f"S10 {args.set_name.upper()}（conf/s10_v2.yaml v{spec.get('version')}）")
    print(f"{'run':<20s} {'class':<10s} {'seed':>4s} {'action':<18s} "
          f"{'effect':<8s} {'after':>8s} {'undo':<6s} {'verdict':<12s}")
    for r in rows:
        print(f"{r['run_id']:<20s} {str(r.get('fault_class')):<10s} "
              f"{str(r.get('seed')):>4s} {str(r.get('action_type') or '-'):<18s} "
              f"{str(r.get('effect_verdict') or '-'):<8s} "
              f"{str(r.get('effect_p95_after') or '-'):>8s} "
              f"{str(r.get('undo_verdict') or '-'):<6s} {r['verdict']:<12s}")
    print("\n可复现性：")
    for r in repro:
        print(f"  {r['class']:<10s} {r['verdict']:<12s} {r.get('values')}"
              f" {('%+.1f%%' % r['diff_pct']) if r.get('diff_pct') is not None else ''}"
              f" {r.get('reason') or ''}")
    print(f"\n合计 {len(rows)} 个 run：pass "
          f"{sum(r['verdict'] == PASS for r in rows)} / fail "
          f"{sum(r['verdict'] == FAIL for r in rows)} / not_measured "
          f"{sum(r['verdict'] == NOT_MEASURED for r in rows)}")
    print(f"S10 {args.set_name.upper()} 判定：{out['verdict'].upper()}")
    return 0 if out["verdict"] == PASS else (1 if out["verdict"] == FAIL else 2)


if __name__ == "__main__":
    raise SystemExit(main())
