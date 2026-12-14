#!/usr/bin/env python3
"""scripts/s9_composite_events.py — 跨规则事件合并（验收补充）。

任务书要求「将队列积压、响应慢和超时告警按事件合并，列出受影响的请求、按可能性
排序的原因，以及支持各项判断的记录」。

冻结版 `src/p1/diag/rules.py::event_key` 是 `run_id|rule_name`，只合并**同一规则**
在相邻窗口的连续告警；同一窗口里 `service_queue_wait` 与 `short_ttft` 仍是两个事件头。
这不是实现 bug（S4 的口径写得很清楚），但和任务书"三类告警合成一个事件"不是一回事。

本脚本在**不改库、不改冻结代码**的前提下，补一层跨规则复合事件：

  - 同一 run 内，窗口重叠或首尾相接的 incident 行（不论规则）并成一个复合事件；
  - 受影响请求 = 各成员 evidence_json.affected_request_ids 的并集（去重）；
  - 原因排序 = 各成员 diagnosis.ranked_json 里同一 cause 取最高分，降序；
  - 支撑记录 = 成员 incident_id / diagnosis_id / 每条规则的 observed vs threshold。

产出：
  docs/tables/s9_composite_events.csv
  docs/tables/s9_composite_event_requests.csv
  docs/tables/s9_composite_event_causes.csv

跑法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s9_composite_events.py
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
DB = REPO / "artifacts" / "obs" / "p1.db"
OUT = REPO / "docs" / "tables"

FORMAL_RUNS = tuple(f"f-{cls}-s{seed}" for cls in ("arrival", "len", "conc")
                    for seed in (101, 102, 103))


def write_csv(name: str, rows: list[dict[str, Any]]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / name
    fields = list(rows[0].keys()) if rows else []
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"  wrote {path.relative_to(REPO)}  ({len(rows)} 行)")


def group_windows(rows: list[Any]) -> list[list[Any]]:
    """把同一 run 内窗口重叠/首尾相接的行并成组（不区分规则）。"""
    groups: list[list[Any]] = []
    cur: list[Any] = []
    cur_end = -1
    for r in rows:
        if cur and r["window_start_ns"] <= cur_end:
            cur.append(r)
            cur_end = max(cur_end, r["window_end_ns"])
        else:
            if cur:
                groups.append(cur)
            cur = [r]
            cur_end = r["window_end_ns"]
    if cur:
        groups.append(cur)
    return groups


def selftest() -> int:
    """三类告警同窗时必须并成一个复合事件（不依赖库里是否真的出现超时）。"""
    rows = [
        {"window_start_ns": 45_000_000_000, "window_end_ns": 60_000_000_000,
         "rule_name": "service_queue_wait_p95_high"},
        {"window_start_ns": 45_000_000_000, "window_end_ns": 60_000_000_000,
         "rule_name": "short_ttft_p95_breach"},
        {"window_start_ns": 45_000_000_000, "window_end_ns": 60_000_000_000,
         "rule_name": "error_rate_high"},
    ]
    g = group_windows(rows)
    assert len(g) == 1 and len(g[0]) == 3, g
    print("PASS 同窗三类告警（队列积压/响应慢/超时）合并为 1 个复合事件")
    return 0


def main() -> int:
    import argparse  # noqa: PLC0415

    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true",
                    help="包含 pilot / a-* / c-* / h-*（默认只出正式 9 组）")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    sql = """SELECT incident_id, run_id, window_start_ns, window_end_ns, rule_name,
                    observed_value, threshold, severity, evidence_json, merged_into
               FROM incidents"""
    params: tuple = ()
    if not args.all:
        sql += f" WHERE run_id IN ({','.join('?' * len(FORMAL_RUNS))})"
        params = FORMAL_RUNS
    incidents = con.execute(sql + " ORDER BY run_id, window_start_ns, rule_name",
                            params).fetchall()
    t0 = {r["run_id"]: r["load_t0_ns"] for r in con.execute(
        "SELECT run_id, load_t0_ns FROM runs").fetchall()}

    by_run: dict[str, list[sqlite3.Row]] = {}
    for r in incidents:
        by_run.setdefault(r["run_id"], []).append(r)

    comp_rows: list[dict[str, Any]] = []
    req_rows: list[dict[str, Any]] = []
    cause_rows: list[dict[str, Any]] = []

    for rid, rows in by_run.items():
        groups = group_windows(rows)

        for gi, g in enumerate(groups, start=1):
            ids = [x["incident_id"] for x in g]
            rules = sorted({x["rule_name"] for x in g})
            start_ns = min(x["window_start_ns"] for x in g)
            end_ns = max(x["window_end_ns"] for x in g)
            affected: list[str] = []
            seen: set[str] = set()
            for x in g:
                ev = json.loads(x["evidence_json"])
                for rid_req in ev.get("affected_request_ids") or []:
                    if rid_req not in seen:
                        seen.add(rid_req)
                        affected.append(rid_req)
            # 每条规则的观测/阈值（同一规则多窗时取最大值，保留最强证据）
            rule_obs: dict[str, float] = {}
            rule_thr: dict[str, float] = {}
            for x in g:
                rule_obs[x["rule_name"]] = max(rule_obs.get(x["rule_name"], -1e18),
                                               float(x["observed_value"]))
                rule_thr[x["rule_name"]] = float(x["threshold"])
            obs_txt = "; ".join(f"{k}={rule_obs[k]:.1f}/{rule_thr[k]:.1f}"
                                for k in sorted(rule_obs))

            # 原因排序：成员 diagnosis 的 ranked_json 按 cause 取最高分
            diags = con.execute(
                f"""SELECT diagnosis_id, primary_cause, confidence, ranked_json
                      FROM diagnoses WHERE incident_id IN ({','.join('?' * len(ids))})
                      ORDER BY created_at_ns""", ids).fetchall()
            best: dict[str, float] = {}
            for d in diags:
                for item in json.loads(d["ranked_json"]):
                    c, s = item.get("cause"), float(item.get("score") or 0.0)
                    if c and s > best.get(c, -1.0):
                        best[c] = s
            ranked = sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))
            primary = ranked[0][0] if ranked and ranked[0][1] >= 0.5 else None
            conf = ranked[0][1] if ranked else None

            comp_id = f"{rid}:ev{gi:02d}"
            base = t0.get(rid)
            rel = (lambda ns: round((ns - base) / 1e9, 1)) if base else (lambda ns: round(ns / 1e9, 1))
            comp_rows.append({
                "composite_event_id": comp_id,
                "run_id": rid,
                "window_start_s": rel(start_ns),
                "window_end_s": rel(end_ns),
                "n_windows": len({x["window_start_ns"] for x in g}),
                "rules": ";".join(rules),
                "n_incident_rows": len(g),
                "n_merged_rows": sum(x["merged_into"] is not None for x in g),
                "n_affected_requests": len(affected),
                "observed_vs_threshold": obs_txt,
                "primary_cause": primary,
                "confidence": round(conf, 3) if conf is not None else None,
                "n_diagnoses": len(diags),
                "incident_ids": ";".join(ids),
                "diagnosis_ids": ";".join(d["diagnosis_id"] for d in diags),
            })
            for req in affected:
                req_rows.append({"composite_event_id": comp_id, "run_id": rid,
                                 "request_id": req})
            for cause, score in ranked:
                cause_rows.append({"composite_event_id": comp_id, "run_id": rid,
                                   "cause": cause, "max_score": round(score, 3),
                                   "is_primary": int(cause == primary)})

    write_csv("s9_composite_events.csv", comp_rows)
    write_csv("s9_composite_event_requests.csv", req_rows)
    write_csv("s9_composite_event_causes.csv", cause_rows)

    # 自检：受影响请求必须能 join 回 requests；否则 C 红线（追不回就不许写）
    missing = 0
    for r in req_rows:
        n = con.execute("SELECT 1 FROM requests WHERE run_id=? AND request_id=?",
                        (r["run_id"], r["request_id"])).fetchone()
        if n is None:
            missing += 1
    print(f"复合事件 {len(comp_rows)} 个；受影响请求记录 {len(req_rows)} 条；"
          f"join 失败 {missing} 条")
    n_heads = sum(1 for r in incidents if r["merged_into"] is None)
    scope = "全部 run" if args.all else "正式 9 组"
    print(f"{scope}：{n_heads} 个规则级事件头 -> {len(comp_rows)} 个跨规则复合事件")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
