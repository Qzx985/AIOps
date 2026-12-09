"""S3 的 G3 判定：两策略 P95 TTFT 差 > 20% 且 CI 不重叠（口径见 conf/g3.yaml）。

三件事，缺一不可：
  1. **平稳性**：λ 越过容量的点上 TTFT 非平稳（队列线性增长），bootstrap 区间没有
     统计意义。用 Spearman(时间, ttft) 判，|rho| ≥ 0.3 就判"发散"，不参与判定。
  2. **CI**：矩阵是单 seed，跨 run 没有第二个样本，所以区间只能来自单 run 内
     请求之间的 **循环块 bootstrap**（块长 = 一个批周期）。iid 重采样会把区间做窄——
     同批请求共享 processing_start 与批内最长请求的尾效应。
  3. **判定**：相对差 ≥ 20% 且区间不重叠。

指标一律从 `p1.metrics.timing` 取（B.8：派生量只许一处定义），这里只做统计。

跑法：
  PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_g3.py --prefix s3-pilot
  PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_g3.py --prefix m- --json out.json
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.metrics import timing  # noqa: E402

DB = REPO / "artifacts/obs/p1.db"
RESULTS = REPO / "results"


# ---------------------------------------------------------------- 取数
def load_ttft(conn: sqlite3.Connection, run_id: str) -> tuple[list[tuple[int, float]], dict[str, Any]]:
    """返回 [(planned_ns, ttft_ms)]（按计划时刻排序）与该 run 的窗口信息。

    ttft 由 timing.derive 算（first_token - arrived），不在这里另写公式。
    """
    run = conn.execute(
        "SELECT load_t0_ns, discard_start_s, arrival_rate_rps, prompt_mix, policy "
        "FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if run is None:
        raise SystemExit(f"库里没有 run {run_id}")
    rows = conn.execute(
        "SELECT request_id, planned_ns, arrived_ns, enqueued_ns, processing_start_ns, "
        "first_token_ns, finish_ns, output_tokens, prompt_class "
        "FROM requests WHERE run_id=? AND is_warmup=0 AND status='success' "
        "AND planned_ns IS NOT NULL ORDER BY planned_ns", (run_id,)).fetchall()

    start_ns = timing.steady_window_start_ns(run["load_t0_ns"], run["discard_start_s"] or 0.0)
    out: list[tuple[int, float, str]] = []
    for r in rows:
        if not timing.in_steady_window(r["planned_ns"], start_ns):
            continue
        d = timing.derive(dict(r))
        if d["ttft_ms"] is not None:
            out.append((r["planned_ns"], d["ttft_ms"], r["prompt_class"]))
    info = {
        "policy": run["policy"], "rate": run["arrival_rate_rps"],
        "prompt_mix": run["prompt_mix"], "discard_start_s": run["discard_start_s"],
        "n_window": len(out), "n_all": len(rows),
    }
    return out, info


# ---------------------------------------------------------------- 统计
def spearman_vs_time(samples: list[tuple[int, float, str]]) -> float | None:
    """ttft 与时间的 Spearman 秩相关。用来判"发散"（队列线性增长时 ttft 随时长上升）。"""
    n = len(samples)
    if n < 10:
        return None
    xs = list(range(n))
    ys = [s[1] for s in samples]

    def ranks(v: list[float]) -> list[float]:
        order = sorted(range(len(v)), key=lambda i: v[i])
        rk = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            avg = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                rk[order[k]] = avg
            i = j + 1
        return rk

    rx, ry = ranks([float(x) for x in xs]), ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = sum((a - mx) ** 2 for a in rx) ** 0.5
    dy = sum((b - my) ** 2 for b in ry) ** 0.5
    return None if dx == 0 or dy == 0 else round(num / (dx * dy), 3)


def block_length(conn: sqlite3.Connection, run_id: str, rate: float) -> int:
    """块长 = 一个批周期内的请求条数 = 批提交间隔中位数(s) × 到达率。

    批不足 30 个时退回 1（iid），并如实标注——那不是"没有相关性"，是没数据判相关性。
    """
    ts = [r[0] for r in conn.execute(
        "SELECT submit_ns FROM batches WHERE run_id=? ORDER BY submit_ns", (run_id,))]
    if len(ts) < 30:
        return 1
    gaps = sorted((b - a) / timing.NS_PER_S for a, b in zip(ts, ts[1:]))
    med = gaps[len(gaps) // 2]
    return max(1, round(med * rate))


def boot_p95(values: list[float], block: int, reps: int = 1000, alpha: float = 0.05,
             seed: int = 20261209) -> dict[str, Any]:
    """循环块 bootstrap：块起点随机、块内保序、首尾相接。"""
    rng = random.Random(seed)
    n = len(values)
    if n == 0:
        return {"p95": None, "lo": None, "hi": None}
    p95 = timing.pct(values, 0.95)
    if n < 20:
        return {"p95": p95, "lo": None, "hi": None, "note": f"n={n} 太少，不给区间"}
    L = max(1, min(block, n))
    need = -(-n // L)
    stats = []
    for _ in range(reps):
        s: list[float] = []
        for _ in range(need):
            i = rng.randrange(n)
            s.extend(values[(i + k) % n] for k in range(L))
        stats.append(timing.pct(s[:n], 0.95))
    stats.sort()
    lo = stats[max(0, int(alpha / 2 * reps) - 1)]
    hi = stats[min(reps - 1, int((1 - alpha / 2) * reps))]
    return {"p95": p95, "lo": lo, "hi": hi, "block": L}


def disjoint(a: dict[str, Any], b: dict[str, Any]) -> bool | None:
    if a["lo"] is None or b["lo"] is None:
        return None
    return a["hi"] < b["lo"] or b["hi"] < a["lo"]


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="s3-pilot", help="run_id 前缀，如 s3-pilot / m-")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--reps", type=int, default=1000)
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    # 预注册的排除条件（conf/g3.yaml::excluded_conditions）：跑之前就声明"不进 G3"的点。
    # 不靠"这次 rho 恰好 < 0.3"来放行——stationarity_check 是单次抽样，会随机通过。
    g3cfg = yaml.safe_load((REPO / "conf/g3.yaml").read_text(encoding="utf-8")) or {}
    excluded = {float(c["rate"]): c.get("reason", "") for c in (g3cfg.get("excluded_conditions") or [])}

    runs = [r["run_id"] for r in conn.execute("SELECT run_id FROM runs ORDER BY rowid")
            if r["run_id"].startswith(args.prefix)]

    groups: dict[tuple[float, str], dict[str, str]] = {}
    for rid in runs:
        _, info = load_ttft(conn, rid)
        key = (info["rate"], info["prompt_mix"])
        groups.setdefault(key, {})[info["policy"]] = rid

    report: list[dict[str, Any]] = []
    print(f"{'到达率':>7} {'负载':>6} {'类':>5} {'fcfs p95 [95%CI]':>26} "
          f"{'budget p95 [95%CI]':>26} {'差%':>7} {'CI 不重叠':>9} {'平稳':>6} {'判':>4}")
    for (rate, mix), pair in sorted(groups.items()):
        if "fcfs" not in pair or "budget" not in pair:
            continue
        data = {p: load_ttft(conn, rid) for p, rid in pair.items()}
        for cls in ("short", "long"):
            st: dict[str, Any] = {}
            for p, (samples, info) in data.items():
                vals = [v for _, v, c in samples if c == cls]
                ordered = [(t, v, c) for t, v, c in samples if c == cls]
                blk = block_length(conn, pair[p], rate)
                ci = boot_p95(vals, blk, reps=args.reps)
                ci["rho"] = spearman_vs_time(ordered)
                ci["n"] = len(vals)
                st[p] = ci
            a, b = st["fcfs"], st["budget"]
            if not a["p95"] or not b["p95"]:
                continue
            diff = (a["p95"] - b["p95"]) / b["p95"] * 100
            dis = disjoint(a, b)
            both_stable = all(x["rho"] is not None and abs(x["rho"]) < 0.3 for x in (a, b))
            # 预注册排除的点只报数、不判 PASS（理由见 conf/g3.yaml::excluded_conditions）
            is_excluded = any(abs(rate - r) < 1e-6 for r in excluded)
            ok = (abs(diff) >= 20 and dis is True and both_stable and not is_excluded)
            mark = "参考" if is_excluded else ("PASS" if ok else "-")
            print(f"{rate:>7.2f} {mix:>6} {cls:>5} "
                  f"{a['p95']:>9.0f} [{a['lo']:>6.0f},{a['hi']:>6.0f}] "
                  f"{b['p95']:>9.0f} [{b['lo']:>6.0f},{b['hi']:>6.0f}] "
                  f"{diff:>6.1f}% {str(dis):>9} "
                  f"{('是' if both_stable else '否'):>6} {mark:>4}")
            report.append({
                "rate": rate, "prompt_mix": mix, "class": cls,
                "runs": pair, "fcfs": a, "budget": b,
                "diff_pct": round(diff, 1), "ci_disjoint": dis,
                "both_stationary": both_stable, "excluded": is_excluded,
                "g3_pass": ok,
            })

    passed = [r for r in report if r["g3_pass"]]
    print(f"\nG3: {'PASS' if passed else 'FAIL'}  "
          f"（{len(passed)}/{len([r for r in report if not r['excluded']])} 个 (到达率×类) 条件满足）")
    if excluded:
        print("  参考条件（预注册排除，不参与判定）：" +
              "；".join(f"{r:g} rps — {why}" for r, why in sorted(excluded.items())))
    if passed:
        best = max(passed, key=lambda r: abs(r["diff_pct"]))
        print(f"  最强条件：{best['rate']} rps / {best['prompt_mix']} / {best['class']}，"
              f"差 {best['diff_pct']:+.1f}%")
    if args.json:
        Path(args.json).write_text(
            json.dumps({"verdict": "PASS" if passed else "FAIL", "conditions": report},
                       ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
