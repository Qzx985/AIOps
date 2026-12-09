"""G2 判据原型：我们记的批次边界 vs 引擎侧实际执行的 step。

判据（交接单 §8，预注册值，跑完不许改）：
  1) 同批 `scheduled_ts` 极差 < 2 ms
  2) |`scheduled_ts` − 批的 `submit_ns`| < 5 ms
  3) 整批落在同一个 step（`scheduled_ts` 唯一值数 == 1）

第 3 条比前两条硬：`vllm/v1/core/sched/scheduler.py:760` 里
`scheduled_timestamp = time.monotonic()` **每个 step 只取一次**，
同 step 的请求共用同一个浮点值，所以真同 step 必然逐位相等、极差恒为 0.000 ms。
前两条只是兜底（防时钟域混用、防 submit 记录点漂移）。

数据来源：服务端 trace（`artifacts/traces/session-*/`）：
  - `batches.jsonl`：我们记的边界（batch_id / submit_ns / n_seqs）
  - `requests.jsonl`：每条请求的 `engine_metrics_s.scheduled_ts`（引擎记的，独立证据）
**不读我们自己算的 processing_start 去"自证"**——那只是换个名字的自己。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_check_boundary.py
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_check_boundary.py --session-dir artifacts/traces/session-20261209-113000
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_check_boundary.py --json out.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.metrics import timing  # noqa: E402

SPREAD_TOL_MS = 2.0
SUBMIT_TOL_MS = 5.0


def latest_session(traces: Path) -> Path:
    dirs = sorted([d for d in traces.glob("session-*") if d.is_dir()],
                  key=lambda d: d.stat().st_mtime)
    if not dirs:
        raise SystemExit(f"{traces} 下没有 session-* 目录（服务跑过吗？）")
    return dirs[-1]


def load_jsonl(p: Path) -> list[dict[str, Any]]:
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def scheduled_ns(row: dict[str, Any]) -> int | None:
    m = row.get("engine_metrics_s") or {}
    ts = m.get("scheduled_ts")
    return int(round(float(ts) * timing.NS_PER_S)) if ts else None


def analyse(session: Path) -> dict[str, Any]:
    batches = load_jsonl(session / "batches.jsonl")
    requests = load_jsonl(session / "requests.jsonl")
    if not batches:
        raise SystemExit(
            f"{session}/batches.jsonl 是空的。若这次跑的是 policy=passthrough 的旧 run，"
            "它没有组批账本——换一个 fcfs/budget 的 run 再查。")
    if not requests:
        raise SystemExit(f"{session}/requests.jsonl 是空的")

    by_req = {r["request_id"]: r for r in requests}
    rows: list[dict[str, Any]] = []
    missing: list[str] = []

    for b in batches:
        sched: list[int] = []
        for rid in b.get("request_ids") or []:
            r = by_req.get(rid)
            if r is None:
                missing.append(rid)
                continue
            s = scheduled_ns(r)
            if s is None:
                missing.append(rid)
                continue
            sched.append(s)
        if not sched:
            rows.append({
                "batch_id": b["batch_id"], "n_seqs": b.get("n_seqs"),
                "unique_steps": 0, "spread_ms": None, "ok": False,
                "reason": "批内没有一条带 scheduled_ts（engine metrics 没开？）",
            })
            continue

        groups: dict[int, int] = {}
        for s in sched:
            groups[s] = groups.get(s, 0) + 1
        spread_ms = round((max(sched) - min(sched)) / timing.NS_PER_MS, 3)
        submit_ns = int(b["submit_ns"])
        deltas = [round((s - submit_ns) / timing.NS_PER_MS, 3) for s in sched]
        max_abs = round(max(abs(d) for d in deltas), 3)

        ok_spread = spread_ms < SPREAD_TOL_MS
        ok_submit = max_abs < SUBMIT_TOL_MS
        ok_one = len(groups) == 1
        rows.append({
            "batch_id": b["batch_id"],
            "n_seqs": b.get("n_seqs"),
            "n_with_sched": len(sched),
            "unique_steps": len(groups),
            "step_sizes": sorted(groups.values(), reverse=True),
            "spread_ms": spread_ms,
            "submit_delta_ms_min": min(deltas),
            "submit_delta_ms_max": max(deltas),
            "submit_delta_max_abs_ms": max_abs,
            "policy": b.get("policy"),
            "timing": b.get("timing"),
            "notes": b.get("notes"),
            "ok": ok_spread and ok_submit and ok_one,
            "checks": {
                f"极差 < {SPREAD_TOL_MS} ms": ok_spread,
                f"|scheduled−submit| < {SUBMIT_TOL_MS} ms": ok_submit,
                "整批同一 step": ok_one,
            },
        })

    checked = [r for r in rows if r.get("spread_ms") is not None]
    ok = [r for r in checked if r["ok"]]
    sizes = [r["n_seqs"] for r in checked if r.get("n_seqs")]
    return {
        "session_dir": str(session),
        "tolerances": {"spread_ms": SPREAD_TOL_MS, "submit_delta_ms": SUBMIT_TOL_MS},
        "n_batches": len(batches),
        "n_requests": len(requests),
        "n_checked": len(checked),
        "n_pass": len(ok),
        "all_pass": len(ok) == len(checked) and not missing,
        "n_missing_sched": len(missing),
        "missing_examples": missing[:5],
        "batch_size": {
            "min": min(sizes) if sizes else None,
            "max": max(sizes) if sizes else None,
            "mean": round(sum(sizes) / len(sizes), 2) if sizes else None,
        },
        "spread_ms": {
            "max": max((r["spread_ms"] for r in checked), default=None),
            "n_zero": sum(1 for r in checked if r["spread_ms"] == 0.0),
        },
        "submit_delta_max_abs_ms": max((r["submit_delta_max_abs_ms"] for r in checked), default=None),
        "rows": rows,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="G2 批次边界对齐校验")
    ap.add_argument("--session-dir", default=None,
                    help="服务端 trace 目录；缺省取 artifacts/traces 下最新一个")
    ap.add_argument("--json", default=None, help="把完整结果写到这个文件")
    ap.add_argument("--quiet", action="store_true", help="只打汇总，不逐批列表")
    args = ap.parse_args()

    session = Path(args.session_dir) if args.session_dir else latest_session(REPO / "artifacts/traces")
    res = analyse(session)

    print(f"session   {res['session_dir']}")
    print(f"批次 {res['n_batches']}  请求 {res['n_requests']}  可判 {res['n_checked']}  "
          f"通过 {res['n_pass']}")
    bs = res["batch_size"]
    print(f"批内条数 min/max/mean = {bs['min']}/{bs['max']}/{bs['mean']}")
    print(f"scheduled_ts 极差 max = {res['spread_ms']['max']} ms"
          f"（其中 {res['spread_ms']['n_zero']}/{res['n_checked']} 批恰为 0.000）")
    print(f"|scheduled−submit| max = {res['submit_delta_max_abs_ms']} ms"
          f"（容差 {SUBMIT_TOL_MS} ms）")
    if res["n_missing_sched"]:
        print(f"[warn] {res['n_missing_sched']} 条请求缺 scheduled_ts，例：{res['missing_examples']}")

    if not args.quiet:
        print("\n批号     条数  step数 极差ms  submitΔms(最小/最大)  结论")
        for r in res["rows"]:
            if r.get("spread_ms") is None:
                print(f"{r['batch_id']:<8} {r.get('n_seqs'):>4}  {r['unique_steps']:>5}  "
                      f"{'-':>7}  {'-':>20}  SKIP({r.get('reason', '')})")
                continue
            print(f"{r['batch_id']:<8} {r['n_seqs']:>4}  {r['unique_steps']:>5}  "
                  f"{r['spread_ms']:>7.3f}  "
                  f"{r['submit_delta_ms_min']:>8.3f}/{r['submit_delta_ms_max']:<9.3f}  "
                  f"{'PASS' if r['ok'] else 'FAIL'}")

    print()
    print("G2 边界一致：PASS" if res["all_pass"] else "G2 边界一致：FAIL")
    if args.json:
        Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"明细 -> {args.json}")
    return 0 if res["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
