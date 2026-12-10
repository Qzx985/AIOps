"""按指定判据版本**只读**复判一个处置 run —— 不写账本。

为什么需要一个只读入口：账本里的 `observed` 行是既成事实（只追加，B.15），
拿 `execute.observe()` 去"再判一次"等于往账本里塞第二行 observed，
那不是复判，是篡改历史。复判只有一个合法形态：**读同一份数据，换一套判据，另存一张表**。

也正因为如此，这个脚本永远不提供 `--write`：
  · 判据结论一旦要进账本，必须走 `execute.observe(spec_version=…)`（由 run.py 在 run 后调）；
  · 事后再写一遍，就等于"看结果改判"（C 红线）。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_rejudge.py --spec-version 2
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_rejudge.py --spec-version 2 --run-id a-conc-s101
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_rejudge.py --spec-version 1 --run-id a-conc-s101
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import execute, judge, propose  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

# 只复判**有处置动作且 run 已结束**的组；pilot 也在内，但打印时标注
DEFAULT_RUNS = [
    "a-conc-s101", "a-conc-s103",
    "a-arrival-p17-s101", "a-arrival-p32-s101", "a-arrival-s101",
    "a-len-p3-s101", "a-len-p4-s101",
]
PILOTS = {"a-arrival-p17-s101", "a-arrival-p32-s101", "a-len-p-s101",
          "a-len-p2-s101", "a-len-p3-s101", "a-len-p4-s101"}
VOID = {"a-arrival-s101"}          # 基座错（10 槽 @2.67 rps），不进判据


def rejudge(store: obsdb.ObsDB, run_id: str, spec: dict) -> dict | None:
    """读库 → 出结论。**不调 observe()，不写账本。**"""
    run = store.conn.execute(
        "SELECT status, duration_s, discard_start_s FROM runs WHERE run_id=?",
        (run_id,)).fetchone()
    if run is None:
        return None
    try:
        series, wins = execute.series_from_db(store, run_id)
    except RuntimeError as e:
        return {"run_id": run_id, "error": str(e)}
    seg = spec["timeline"]["segments"]
    evalw = {k: judge.eval_windows(spec, k) for k in seg}
    p95 = {k: execute.p95_of(series, wins, evalw[k]) for k, v in seg.items()}
    inc = judge.incident_counts(store, run_id, spec, wins)
    if int(spec.get("version") or 1) >= 2:
        res = judge.judge_run(spec,
                              base_p95=p95["baseline"][0], fault_p95=p95["fault"][0],
                              after_p95=p95["after"][0],
                              breach_after=inc["after"]["windows"],
                              undo_p95=p95["undo"][0], breach_undo=inc["undo"]["windows"])
        return {"run_id": run_id, "run_status": str(run["status"]),
                "spec_version": 2, "p95": {k: v[0] for k, v in p95.items()},
                "n": {k: v[1] for k, v in p95.items()},
                "incidents": inc, "judgement": res}
    # v1：只在脚本里复算它的两条判据（值本身仍取自同一批 p95）
    base, fault, after, undo = (p95["baseline"][0], p95["fault"][0],
                                p95["after"][0], p95["undo"][0])
    effect_pct = None if not (fault and after) else -(after - fault) / fault * 100
    reg = None if not (fault and undo) else abs(undo - fault) / ((undo + fault) / 2) * 100
    return {"run_id": run_id, "run_status": str(run["status"]), "spec_version": 1,
            "p95": {k: v[0] for k, v in p95.items()},
            "n": {k: v[1] for k, v in p95.items()}, "incidents": inc,
            "v1": {"delta_pct_vs_fault": effect_pct,
                   "effect_min_pct": spec["judgement"]["effect"]["effect_min_pct"],
                   "undo_regression_pct": reg,
                   "undo_tolerance_pct": spec["judgement"]["undo"]["tolerance_pct"]}}


def fmt(x: float | None, w: int = 6, nd: int = 1) -> str:
    return f"{'-':>{w}}" if x is None else f"{x:>{w}.{nd}f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec-version", type=int, default=2, choices=(1, 2))
    ap.add_argument("--run-id", action="append", default=[])
    args = ap.parse_args()
    runs = args.run_id or DEFAULT_RUNS
    spec = propose.load_spec(version=args.spec_version)

    with obsdb.ObsDB() as store:
        rows = [r for r in (rejudge(store, rid, spec) for rid in runs) if r]

    tag = f"v{args.spec_version}"
    print(f"判据来源 {propose.S6_SPECS[args.spec_version]}（只读复判，不写账本）\n")
    print(f"{'run_id':22s}{'状态':>10s}{'base':>7s}{'fault':>8s}{'after':>7s}"
          f"{'undo':>8s}   {'越线窗(base/fault/after/undo)':>20s}   结论")
    print("-" * 104)
    for r in rows:
        if "error" in r:
            print(f"{r['run_id']:22s}  ERR {r['error']}")
            continue
        p, n, inc = r["p95"], r["n"], r["incidents"]
        ev = "/".join("-" if inc[k]["windows"] is None else str(inc[k]["windows"])
                      for k in ("baseline", "fault", "after", "undo"))
        note = "（pilot）" if r["run_id"] in PILOTS else ""
        note += "（作废）" if r["run_id"] in VOID else ""
        if r["spec_version"] >= 2:
            j = r["judgement"]
            concl = f"{j['verdict']}" + (f" fail_mode={j['fail_mode']}" if j.get("fail_mode") else "")
            eff = (j.get("effect") or {}).get("verdict")
            und = (j.get("undo") or {}).get("verdict")
            concl += f"（效果 {eff} / 撤销 {und}）"
        else:
            v = r["v1"]
            eff_ok = (v["delta_pct_vs_fault"] is not None
                      and v["delta_pct_vs_fault"] >= v["effect_min_pct"])
            und_ok = (v["undo_regression_pct"] is not None
                      and v["undo_regression_pct"] <= v["undo_tolerance_pct"])
            concl = (f"效果漂移 {fmt(v['delta_pct_vs_fault'])}% {'过' if eff_ok else '不过'}"
                     f" / 撤销回归 {fmt(v['undo_regression_pct'])}% {'过' if und_ok else '不过'}")
        print(f"{r['run_id']:22s}{r['run_status']:>10s}"
              f"{fmt(p['baseline'], 7)}{fmt(p['fault'], 8)}{fmt(p['after'], 7)}"
              f"{fmt(p['undo'], 8)}   {ev:>20s}   {concl}{note}")

    print(f"\nn（段内 success 条数）：")
    for r in rows:
        if "error" not in r:
            print(f"  {r['run_id']:22s}" + "  ".join(
                f"{k}={r['n'][k]}" for k in ("baseline", "fault", "after", "undo")))
    print("\n事件列为「**越线窗数**」（段内有告警行的不同窗口数），不是事件头数 ——")
    print("S4 的事件合并会把相邻窗并进同一条链，数头会把'一直在越线'读成'静默'。")
    print("`-` 表示该 run 一条 incidents 都没有（= 从没跑过 diagnose，读作'判不了'，不是 0）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
