"""S5 混叠对齐判定：故障段整窗池化的 `short.ttft.p95` 与 |Δ|/mean。

口径见 `conf/s5.yaml::ablation`：
  - 只取 **故障段整窗 w2–w4**（onset=45 落在 w2；w5 是 9 s 残窗，不评）
  - **跨 seed 池化**：把所有 seed 的这些请求合并成一个样本集算一个 p95
  - 判定：|p95_burst − p95_conc| / mean ≤ tolerance_pct/100（默认 10%）
  - 逐 seed 差值**单列报，但不作判定**（单 seed 的窗级 p95 方差太大）

用法：

    # 正式组
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s5_align.py \
        --burst c-burst --conc c-conc --seeds 101 102 103

    # pilot（不同 run_id，直接点名）
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s5_align.py \
        --burst-run s5-pilot-c-burst-4.6-s101 --conc-run f-conc-s101

只读 requests，不读真值；它回答"两个外观是否可比"，不回答"是不是故障"。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import attrib  # noqa: E402
from p1.diag import rules as dg  # noqa: E402
from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402


def fault_window_ttft(store: obsdb.ObsDB, run_id: str, windows: list[int]) -> list[float]:
    """一个 run 在指定整窗里的 short ttft（ms）。

    窗口与归窗口径全部复用 rules：`build_windows` + `collect_samples`（planned_ns 归窗）。
    只取 success 且 ttft 非空——拿不到值的不补 0（B.13）。
    """
    run = store.conn.execute(
        "SELECT load_t0_ns, discard_start_s, duration_s FROM runs WHERE run_id=?",
        (run_id,)).fetchone()
    if run is None:
        raise KeyError(f"库里没有 {run_id}")
    if run["load_t0_ns"] is None:
        raise ValueError(f"{run_id} 缺 load_t0_ns")
    _rules, det = dg.load_rules()
    wins = dg.build_windows(int(run["load_t0_ns"]), float(run["discard_start_s"] or 0.0),
                            float(run["duration_s"]), float(det.get("window_s", 15)))
    by_idx = {w.index: w for w in wins}
    lo = by_idx[windows[0]].start_ns
    hi = by_idx[windows[-1]].end_ns
    out: list[float] = []
    for planned_ns, s in dg.collect_samples(store.conn, run_id):
        if not (lo <= planned_ns < hi):
            continue
        if s.prompt_class != "short" or s.status != "success" or s.ttft_ms is None:
            continue
        out.append(float(s.ttft_ms))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--burst", help="臂前缀，如 c-burst（自动配 --seeds）")
    ap.add_argument("--conc", help="臂前缀，如 c-conc")
    ap.add_argument("--seeds", nargs="+", type=int, default=[101, 102, 103])
    ap.add_argument("--burst-run", action="append", default=[])
    ap.add_argument("--conc-run", action="append", default=[])
    ap.add_argument("--windows", nargs="+", type=int, default=[2, 3, 4])
    ap.add_argument("--per-window", action="store_true",
                    help="逐窗打印（看故障段每个窗是不是都越线；池化会掩盖这件事）")
    ap.add_argument("--tolerance-pct", type=float, default=None)
    args = ap.parse_args()

    spec = attrib.load_spec()
    tol = float(args.tolerance_pct if args.tolerance_pct is not None
                else spec["ablation"]["tolerance_pct"])
    burst_runs = args.burst_run + ([f"{args.burst}-s{s}" for s in args.seeds]
                                  if args.burst else [])
    conc_runs = args.conc_run + ([f"{args.conc}-s{s}" for s in args.seeds]
                                 if args.conc else [])
    if not burst_runs or not conc_runs:
        ap.error("两臂都要给（前缀或 --*-run）")

    with obsdb.ObsDB() as store:
        per: dict[str, list[float]] = {}
        for rid in burst_runs + conc_runs:
            per[rid] = fault_window_ttft(store, rid, args.windows)
        if args.per_window:
            print(f"逐窗 short.ttft.p95（阈值 350，看每个故障窗是不是都越线）")
            for rid in burst_runs + conc_runs:
                cells = []
                for w in args.windows:
                    v = fault_window_ttft(store, rid, [w])
                    p = timing.pct(v, 0.95)
                    cells.append(f"w{w}={'-' if p is None else f'{p:.0f}'}({len(v)})")
                print(f"  {rid:<28} " + "  ".join(cells))
            print()

    def pooled(runs: list[str]) -> tuple[float | None, int]:
        allv = [v for rid in runs for v in per[rid]]
        return timing.pct(allv, 0.95), len(allv)

    print(f"故障段整窗 {args.windows} 的 short.ttft.p95（逐 run）")
    for rid in burst_runs + conc_runs:
        arm = "burst" if rid in burst_runs else "conc "
        p95, n = timing.pct(per[rid], 0.95), len(per[rid])
        print(f"  {arm}  {rid:<26} n={n:>4}  p95={p95 if p95 is None else round(p95, 1)}")

    pb, nb = pooled(burst_runs)
    pc, nc = pooled(conc_runs)
    print()
    if pb is None or pc is None:
        print("有一臂没有样本，无法判定")
        return 1
    mean = (pb + pc) / 2
    delta_pct = abs(pb - pc) / mean * 100 if mean else float("inf")
    print(f"池化：burst n={nb} p95={pb:.1f} ｜ conc n={nc} p95={pc:.1f}")
    print(f"|Δ|/mean = {delta_pct:.1f}%（容差 {tol:.0f}%）→ "
          f"{'对齐 PASS' if delta_pct <= tol else '未对齐 FAIL'}")
    if len(burst_runs) == len(conc_runs) and len(burst_runs) > 1:
        print("逐 seed 差（不作判定）：")
        for b, c in zip(burst_runs, conc_runs, strict=False):
            x, y = timing.pct(per[b], 0.95), timing.pct(per[c], 0.95)
            if x is None or y is None:
                continue
            m = (x + y) / 2
            print(f"  {b} vs {c}: {x:.1f} vs {y:.1f} → {abs(x - y) / m * 100:.1f}%")
    return 0 if delta_pct <= tol else 2


if __name__ == "__main__":
    sys.exit(main())
