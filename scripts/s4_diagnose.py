"""按预注册阈值诊断一个（或几个）已完成的 run，把告警写进 incidents。

用法：

    # 只看不写（默认）
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s4_diagnose.py --run-id m-short-fcfs-r3-s101

    # 写库（同一 run 已诊断过要先 --replace，否则主键冲突）
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s4_diagnose.py \
        --run-id m-short-fcfs-r3-s101 --write

    # 一批（误报基线三组 + 一条已劣化的对照）
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s4_diagnose.py --baseline --write

默认不写库：诊断是"对已有数据的再解释"，跑错了不该污染观测库。
真正写的时候必须显式 --write，并且写完立刻做 request_id 可 join 校验（G4 判据之一）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import rules as dg  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

# 误报基线（conf/slo_v3.yaml::fp_baseline）。写死在这里是有意的：
# 它是预注册的选择，不是运行时从库里"挑出来的正常 run"。
BASELINE_RUNS = [
    "m-short-fcfs-r2-s101",
    "m-short-fcfs-r3-s101",
    "m-short-budget-r3-s101",
]


def print_run(store: obsdb.ObsDB, run_id: str, reports, incidents) -> None:
    print(f"\n=== {run_id} ===")
    print(f"{'#':>2s} {'窗长':>6s} {'提交':>4s}  判据值（n）  ! 越线 / ? 判不了 / ~ 残窗不评")
    for rep in reports:
        w = rep.window
        tag = "残窗" if w.partial else ""
        cells = []
        for name, m in rep.metrics.items():
            v = m["value"]
            shown = "-" if v is None else (f"{v:.0f}" if "p95" in name else f"{v:.3f}")
            flag = {"越线": "!", "判不了": "?", "残窗不评": "~", "正常": ""}[m["verdict"]]
            cells.append(f"{name.split('_')[0]}:{shown}{flag}({m['n']})")
        print(f"{w.index:>2d} {w.length_s:>5.1f}s {rep.n_submitted:>4d}  {' '.join(cells)} {tag}")

    n_undecided = sum(1 for r in reports for m in r.metrics.values()
                      if m["verdict"] == "判不了")
    n_partial = sum(1 for r in reports if r.window.partial)
    fused = [i for i in incidents if i.merged_into]
    heads = [i for i in incidents if not i.merged_into]
    print(f"  窗 {len(reports)} 个（残窗 {n_partial} 个不评）；判不了 {n_undecided} 项")
    print(f"  告警 {len(incidents)} 条 → 合并成 {len(heads)} 个事件"
          f"（{len(fused)} 条标记 merged_into）")
    for h in heads:
        ev = json.loads(h.evidence_json)
        print(f"    · {h.rule_name} @w{ev['window_index']:02d} "
              f"observed={h.observed_value:g} {h.comparator} {h.threshold:g}"
              f" 受影响 {ev['n_affected']} 条（列出 {len(ev['affected_request_ids'])}）"
              f" {'[截断]' if ev['truncated'] else ''}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="S4 阈值规则诊断")
    ap.add_argument("--run-id", action="append", default=[],
                    help="可重复；不给则用 --baseline 或 --all")
    ap.add_argument("--baseline", action="store_true",
                    help=f"诊断误报基线三组：{', '.join(BASELINE_RUNS)}")
    ap.add_argument("--all", action="store_true", help="诊断库里所有已 finished 的 run")
    ap.add_argument("--prefix", default="", help="配合 --all：只选 run_id 以它开头的")
    ap.add_argument("--write", action="store_true", help="写库（默认只看不写）")
    ap.add_argument("--replace", action="store_true",
                    help="写库前删掉该 run 的旧告警（规则改版后重跑用）")
    ap.add_argument("--slo-config", default="")
    args = ap.parse_args(argv)

    run_ids = list(args.run_id)
    store = obsdb.ObsDB(obsdb.DEFAULT_DB_PATH)
    try:
        if args.baseline:
            run_ids += BASELINE_RUNS
        if args.all:
            for r in store.conn.execute(
                    "SELECT run_id FROM runs WHERE status='finished' ORDER BY run_id"):
                if str(r["run_id"]).startswith(args.prefix):
                    run_ids.append(str(r["run_id"]))
        run_ids = list(dict.fromkeys(run_ids))
        if not run_ids:
            print("没有指定 run：给 --run-id / --baseline / --all", file=sys.stderr)
            return 2

        rules, det = dg.load_rules(args.slo_config or None)
        print(f"规则来源 {args.slo_config or 'conf/slo_v3.yaml'}：{len(rules)} 条；"
              f"窗口 {det.get('window_s')}s / {det.get('window_mode')} / "
              f"最少样本 {det.get('min_samples_per_window')}")
        for r in rules:
            print(f"  · {r.name}: {r.metric} {r.comparator} {r.threshold:g} "
                  f"[{r.severity}]")

        total = 0
        for rid in run_ids:
            reports, incidents = dg.evaluate_run(store, rid, rules, det)
            print_run(store, rid, reports, incidents)
            total += len(incidents)
            if args.write:
                if args.replace:
                    n = store.clear_incidents(rid)
                    if n:
                        print(f"  [replace] 删掉旧告警 {n} 条")
                n = store.insert_incidents([i.params() for i in incidents])
                chk = dg.verify_evidence_joinable(store.conn, rid)
                ok = chk["missing"] == 0
                print(f"  [db] 写入 {n} 条；evidence 里的 request_id "
                      f"{chk['request_ids']} 个，join 不到 {chk['missing']} 个 "
                      f"{'✓' if ok else '✗ ' + str(chk['examples'])}")
                if not ok:
                    return 3

        print(f"\n合计 {total} 条告警"
              + ("" if args.write else "（未写库；加 --write 落库）"))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
