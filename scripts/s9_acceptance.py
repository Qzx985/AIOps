#!/usr/bin/env python3
"""scripts/s9_acceptance.py — 验收补充：把任务书要求但报告里没有逐项落表的量补出来。

产出（全部只读数据库 / results / artifacts，不写 p1.db、不改 conf）：

  docs/tables/s9_window_class_stats.csv   逐 15 s 窗 × 长/短类：提交、成功、拒绝、
                                          超时、仍排队、成功率、TTFT p50/p95、
                                          排队 p95、prefill p95、输出速率
  docs/tables/s9_outcomes.csv             每 run 的 success/rejected/timeout/
                                          still_queued/client_overflow 计数
  docs/tables/s9_request_context.csv       request_id → 服务实例 / 模型版本 /
                                          生效配置版本 / 生效并发上限（示例 run）
  docs/tables/s9_batch_schedule.csv        每批的 request_id 列表、有效 token、
                                          填充 token、调度原因（按已记录字段反推）
  docs/tables/s9_batch_reason_summary.csv  按 run × 原因计数
  docs/tables/s9_memory_peak.csv           每 run 的峰值显存（nvidia-smi 200 ms 采样）
  docs/tables/s9_closed_loop.csv           开环到达率 vs 单客户端串行可达到的上限
  docs/tables/s9_method_compare.csv        规则基线 vs 协变量归因（调用 eval/）

为什么反推调度原因：`batches.notes` 在冻结版里没写原因（全 NULL），而改
`src/p1/service/batcher.py` 会破坏 `git diff freeze..HEAD -- src conf` 的硬不变式。
本表按**已记录的** n_seqs / max_wait_ms / sum_prompt_tokens 反推，并显式标注
`reason_source=reconstructed`；它是可复核的，但不是引擎当时的自报值。

跑法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s9_acceptance.py
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import re
import sqlite3
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import rules as dg  # noqa: E402
from p1.metrics import timing  # noqa: E402

DB = REPO / "artifacts" / "obs" / "p1.db"
RESULTS = REPO / "results"
MEM = REPO / "artifacts" / "mem"
LOGS = REPO / "artifacts" / "logs" / "runs"
OUT = REPO / "docs" / "tables"

MAIN_RUNS = [f"m-{mix}-{pol}-r{r}-s101"
             for mix in ("short", "mixed")
             for pol in ("fcfs", "budget")
             for r in (1, 2, 3)]


def p95(vals: list[float]) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    k = 0.95 * (len(vals) - 1)
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (k - lo), 3)


def median(vals: list[float]) -> float | None:
    return round(statistics.median(vals), 3) if vals else None


def write_csv(name: str, rows: list[dict[str, Any]], fields: list[str] | None = None) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / name
    if fields is None:
        fields = list(rows[0].keys()) if rows else []
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"  wrote {path.relative_to(REPO)}  ({len(rows)} 行)")
    return path


def load_summary(run_id: str) -> dict[str, Any] | None:
    p = RESULTS / run_id / "summary.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def parse_service_pid(run_id: str) -> str | None:
    p = LOGS / f"{run_id}.service.log"
    if not p.exists():
        return None
    txt = p.read_text(encoding="utf-8", errors="ignore")[:120_000]
    m = re.search(r"MainProcess pid=(\d+)", txt)
    return m.group(1) if m else None


def service_instance(run_id: str) -> str:
    d = load_summary(run_id) or {}
    svc = d.get("service") or {}
    host, port = svc.get("host", "?"), svc.get("port", "?")
    pid = parse_service_pid(run_id)
    return f"{host}:{port}/pid={pid or '?'}"


def config_timeline(con: sqlite3.Connection, run_id: str,
                    cfg_sha: str) -> list[dict[str, Any]]:
    rows = con.execute(
        """SELECT ts_ns, config_key, old_value, new_value, config_version, source
             FROM config_changes WHERE run_id=? ORDER BY ts_ns""", (run_id,)).fetchall()
    return [{"ts_ns": r["ts_ns"], "config_key": r["config_key"],
             "old_value": r["old_value"], "new_value": r["new_value"],
             "config_version": r["config_version"], "source": r["source"],
             "initial": False} for r in rows] or []


def config_at(timeline: list[dict[str, Any]], initial_version: str,
              ts_ns: int | None) -> tuple[str, int | None]:
    """返回 (config_version, max_num_seqs)。没有生效变更 → run 的 config_sha 前缀。"""
    version = initial_version
    max_num_seqs = None
    for ch in timeline:
        if ts_ns is not None and ch["ts_ns"] > ts_ns:
            break
        version = ch["config_version"]
        if ch["config_key"] == "max_num_seqs":
            try:
                max_num_seqs = int(ch["new_value"])
            except (TypeError, ValueError):
                pass
    return version, max_num_seqs


# ---------------------------------------------------------------- 1. 逐窗分类
def window_class_stats(con: sqlite3.Connection) -> list[dict[str, Any]]:
    runs = con.execute(
        """SELECT run_id, policy, prompt_mix, arrival_rate_rps, duration_s,
                  discard_start_s, load_t0_ns
             FROM runs WHERE status='finished' AND load_t0_ns IS NOT NULL
             ORDER BY run_id""").fetchall()
    out: list[dict[str, Any]] = []
    for r in runs:
        rid = r["run_id"]
        try:
            wins = dg.build_windows(r["load_t0_ns"], r["discard_start_s"],
                                    r["duration_s"], 15.0)
        except ValueError:
            continue
        raw = con.execute(
            """SELECT request_id, planned_ns, arrived_ns, enqueued_ns,
                      processing_start_ns, first_token_ns, finish_ns,
                      prompt_class, output_tokens, status
                 FROM requests
                WHERE run_id=? AND is_warmup=0 AND planned_ns IS NOT NULL""",
            (rid,)).fetchall()
        recs = []
        for x in raw:
            d = timing.derive(dict(x))
            recs.append({"planned_ns": x["planned_ns"], "cls": x["prompt_class"],
                         "status": x["status"], "d": d,
                         "submitted": x["status"] != "client_overflow",
                         "output_tokens": x["output_tokens"] or 0})
        recs.sort(key=lambda z: z["planned_ns"])
        for w in wins:
            bucket = [z for z in recs if w.start_ns <= z["planned_ns"] < w.end_ns]
            if not bucket:
                continue
            for cls in ("short", "long"):
                ss = [z for z in bucket if z["cls"] == cls]
                if not ss:
                    continue
                sub = [z for z in ss if z["submitted"]]
                ok = [z for z in ss if z["status"] == "success"]
                ttft = [z["d"]["ttft_ms"] for z in ok if z["d"]["ttft_ms"] is not None]
                qw = [z["d"]["queue_wait_ms"] for z in ok if z["d"]["queue_wait_ms"] is not None]
                pre = [z["d"]["prefill_ms"] for z in ok if z["d"]["prefill_ms"] is not None]
                dec = [z["d"]["decode_rate_tok_s"] for z in ok
                       if z["d"]["decode_rate_tok_s"] is not None]
                out.append({
                    "run_id": rid,
                    "policy": r["policy"],
                    "prompt_mix": r["prompt_mix"],
                    "arrival_rate_rps": r["arrival_rate_rps"],
                    "window": w.index,
                    "t_start_s": round((w.start_ns - r["load_t0_ns"]) / 1e9, 1),
                    "t_end_s": round((w.end_ns - r["load_t0_ns"]) / 1e9, 1),
                    "partial": int(w.partial),
                    "prompt_class": cls,
                    "n": len(ss),
                    "submitted": len(sub),
                    "success": len(ok),
                    "rejected": sum(z["status"] == "rejected" for z in ss),
                    "timeout": sum(z["status"] == "timeout" for z in ss),
                    "still_queued": sum(z["status"] == "still_queued" for z in ss),
                    "client_overflow": sum(z["status"] == "client_overflow" for z in ss),
                    "success_rate": round(len(ok) / len(sub), 4) if sub else None,
                    "ttft_p50_ms": median(ttft),
                    "ttft_p95_ms": p95(ttft),
                    "queue_wait_p50_ms": median(qw),
                    "queue_wait_p95_ms": p95(qw),
                    "prefill_p95_ms": p95(pre),
                    "decode_tok_s_p50": median(dec),
                    "decode_tok_s_p95": p95(dec),
                    "output_tokens_sum": sum(z["output_tokens"] for z in ok),
                })
    return out


# ---------------------------------------------------------------- 2. 结果计数
def outcomes(con: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = con.execute(
        """SELECT run_id,
                  sum(is_warmup) warmup,
                  sum(is_warmup=0) total,
                  sum(is_warmup=0 AND status<>'client_overflow') submitted,
                  sum(status='success') success,
                  sum(status='rejected') rejected,
                  sum(status='timeout') timeout,
                  sum(status='still_queued') still_queued,
                  sum(status='client_overflow') client_overflow,
                  sum(status='error') error
             FROM requests GROUP BY run_id ORDER BY run_id""").fetchall()
    out = []
    for r in rows:
        sub = r["submitted"] or 0
        out.append({**dict(r),
                    "success_rate": round((r["success"] or 0) / sub, 4) if sub else None})
    return out


# ---------------------------------------------------------------- 2b. 失败明细
def failed_requests(con: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = con.execute(
        """SELECT run_id, request_id, prompt_class, planned_ns, arrived_ns,
                  enqueued_ns, processing_start_ns, status, error
             FROM requests
            WHERE is_warmup=0 AND status IN ('rejected','timeout','still_queued','error')
            ORDER BY run_id, planned_ns""").fetchall()
    out = []
    for r in rows:
        out.append({
            "run_id": r["run_id"],
            "request_id": r["request_id"],
            "prompt_class": r["prompt_class"],
            "planned_ns": r["planned_ns"],
            "arrived_ns": r["arrived_ns"],
            "enqueued_ns": r["enqueued_ns"],
            "processing_start_ns": r["processing_start_ns"],
            "status": r["status"],
            "error": r["error"],
            # 仍排队/被拒的请求没有首字，不许补 0；这里只标"有没有到过服务端"
            "reached_service": int(r["arrived_ns"] is not None),
        })
    return out


# ---------------------------------------------------------------- 3. 请求上下文
def request_context(con: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    run = con.execute(
        """SELECT run_id, policy, model, model_revision, config_sha256, load_t0_ns
             FROM runs WHERE run_id=?""", (run_id,)).fetchone()
    if run is None:
        raise SystemExit(f"库里没有 {run_id}")
    summary = load_summary(run_id) or {}
    svc = summary.get("service") or {}
    initial_max = svc.get("max_num_seqs_start")
    timeline = config_timeline(con, run_id, run["config_sha256"])
    inst = service_instance(run_id)
    initial_version = f"cfg:{run['config_sha256'][:12]}"
    rows = con.execute(
        """SELECT request_id, arrived_ns, planned_ns, prompt_class, status,
                  batch_id, first_token_ns
             FROM requests WHERE run_id=? AND is_warmup=0 ORDER BY arrived_ns""",
        (run_id,)).fetchall()
    out = []
    for r in rows:
        ver, mx = config_at(timeline, initial_version, r["arrived_ns"] or r["planned_ns"])
        out.append({
            "request_id": r["request_id"],
            "run_id": run_id,
            "service_instance": inst,
            "model": run["model"],
            "model_revision": run["model_revision"],
            "policy": run["policy"],
            "config_version": ver,
            "max_num_seqs_effective": mx if mx is not None else initial_max,
            "prompt_class": r["prompt_class"],
            "arrived_ns": r["arrived_ns"],
            "ttft_ms": round((r["first_token_ns"] - r["arrived_ns"]) / 1e6, 3)
            if r["first_token_ns"] and r["arrived_ns"] else None,
            "status": r["status"],
            "batch_id": r["batch_id"],
        })
    return out


# ---------------------------------------------------------------- 3b. 单请求五段
def single_request_trace(con: sqlite3.Connection, run_id: str,
                         request_id: str | None = None) -> list[dict[str, Any]]:
    run = con.execute(
        """SELECT policy, model, model_revision, config_sha256 FROM runs WHERE run_id=?""",
        (run_id,)).fetchone()
    if run is None:
        raise SystemExit(f"库里没有 {run_id}")
    timeline = config_timeline(con, run_id, run["config_sha256"])
    initial_version = f"cfg:{run['config_sha256'][:12]}"
    if request_id is None:
        # 取稳态窗内 TTFT 中位数那条：既不是最快也不是最慢，避免挑极值讲故事。
        candidates = con.execute(
            """SELECT request_id, first_token_ns - arrived_ns AS ttft_ns
                 FROM requests WHERE run_id=? AND status='success'
                   AND first_token_ns IS NOT NULL AND arrived_ns IS NOT NULL
                 ORDER BY ttft_ns""", (run_id,)).fetchall()
        if not candidates:
            raise SystemExit(f"{run_id} 没有成功请求")
        request_id = candidates[len(candidates) // 2]["request_id"]
    r = con.execute(
        """SELECT request_id, arrived_ns, enqueued_ns, processing_start_ns,
                  first_token_ns, finish_ns, output_tokens, batch_id, prompt_class
             FROM requests WHERE run_id=? AND request_id=?""",
        (run_id, request_id)).fetchone()
    if r is None:
        raise SystemExit(f"{run_id} 没有 {request_id}")
    d = timing.derive(dict(r))
    ver, mx = config_at(timeline, initial_version, r["arrived_ns"])
    return [{
        "request_id": r["request_id"],
        "run_id": run_id,
        "service_instance": service_instance(run_id),
        "model": run["model"],
        "model_revision": run["model_revision"],
        "config_version": ver,
        "max_num_seqs_effective": mx,
        "batch_id": r["batch_id"],
        "prompt_class": r["prompt_class"],
        "arrived_ns": r["arrived_ns"],
        "enqueued_ns": r["enqueued_ns"],
        "processing_start_ns": r["processing_start_ns"],
        "first_token_ns": r["first_token_ns"],
        "finish_ns": r["finish_ns"],
        "queue_wait_ms": d["queue_wait_ms"],
        "prefill_ms": d["prefill_ms"],
        "ttft_ms": d["ttft_ms"],
        "decode_rate_tok_s": d["decode_rate_tok_s"],
        "e2e_ms": d["e2e_ms"],
        "output_tokens": r["output_tokens"],
    }]


# ---------------------------------------------------------------- 4. 批次调度
def load_policy_config(run_id: str) -> dict[str, Any]:
    import yaml  # noqa: PLC0415

    p = REPO / "conf" / "runs" / f"{run_id}.yaml"
    m = yaml.safe_load(p.read_text(encoding="utf-8"))
    pc = (m.get("service") or {}).get("policy_config") or m.get("policy_config") or {}
    return {"policy": m.get("policy"),
            "batch_target": int(pc.get("batch_target", 1)),
            "max_wait_ms": float(pc.get("max_wait_ms", 50.0)),
            "token_budget": int(pc.get("token_budget", 16384))}


def batch_schedule(con: sqlite3.Connection, run_ids: list[str]) -> tuple[list[dict], list[dict]]:
    rows_out: list[dict[str, Any]] = []
    summary_rows: list[dict[str, Any]] = []
    for rid in run_ids:
        cfg = load_policy_config(rid)
        batches = con.execute(
            """SELECT batch_id, formed_ns, submit_ns, n_seqs, sum_prompt_tokens,
                      max_wait_ms, min_prompt_tokens, max_prompt_tokens
                 FROM batches WHERE run_id=? ORDER BY submit_ns""", (rid,)).fetchall()
        counts: dict[str, int] = {}
        for b in batches:
            reqs = con.execute(
                """SELECT request_id, prompt_class, prompt_tokens
                     FROM requests WHERE run_id=? AND batch_id=?
                     ORDER BY request_id""", (rid, b["batch_id"])).fetchall()
            n_short = sum(r["prompt_class"] == "short" for r in reqs)
            n_long = sum(r["prompt_class"] == "long" for r in reqs)
            wait = b["max_wait_ms"] if b["max_wait_ms"] is not None else 0.0
            # 原因优先级：先看是否等满条数，再看预算，再看是否等满时间。
            # 这三个量都是**当时已记录**的字段；不读未来窗、不读真值。
            if b["n_seqs"] >= cfg["batch_target"]:
                reason = "batch_target_full"
            elif cfg["policy"] == "budget" and b["sum_prompt_tokens"] >= 0.95 * cfg["token_budget"]:
                reason = "token_budget_full"
            elif wait >= 0.95 * cfg["max_wait_ms"]:
                reason = "max_wait_expired"
            else:
                reason = "queue_drained_below_target"
            counts[reason] = counts.get(reason, 0) + 1
            rows_out.append({
                "run_id": rid,
                "policy": cfg["policy"],
                "batch_id": b["batch_id"],
                "n_seqs": b["n_seqs"],
                "effective_tokens": b["sum_prompt_tokens"],
                "padding_tokens": 0,
                "max_wait_ms": round(wait, 3),
                "n_short": n_short,
                "n_long": n_long,
                "min_prompt_tokens": b["min_prompt_tokens"],
                "max_prompt_tokens": b["max_prompt_tokens"],
                "schedule_reason": reason,
                "reason_source": "reconstructed_from_recorded_batch_fields",
                "request_ids": ";".join(r["request_id"] for r in reqs),
            })
        for reason, n in sorted(counts.items()):
            summary_rows.append({"run_id": rid, "policy": cfg["policy"],
                                 "schedule_reason": reason, "n_batches": n})
    return rows_out, summary_rows


# ---------------------------------------------------------------- 5. 峰值显存
def memory_peak(con: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for f in sorted(glob.glob(str(MEM / "*.csv"))):
        rid = Path(f).stem
        peak = None
        n = 0
        for line in Path(f).read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split(",")
            if len(parts) < 2:
                continue
            try:
                v = float(parts[1])
            except ValueError:
                continue
            n += 1
            peak = v if peak is None else max(peak, v)
        if peak is None:
            continue
        meta = con.execute(
            "SELECT prompt_mix, policy, arrival_rate_rps FROM runs WHERE run_id=?",
            (rid,)).fetchone()
        out.append({"run_id": rid,
                    "prompt_mix": meta["prompt_mix"] if meta else None,
                    "policy": meta["policy"] if meta else None,
                    "arrival_rate_rps": meta["arrival_rate_rps"] if meta else None,
                    "peak_mib": round(peak, 0),
                    "samples": n,
                    "sampling": "nvidia-smi 200ms"})
    return out


# ---------------------------------------------------------------- 5b. 吞吐与按时
def throughput(con: sqlite3.Connection) -> list[dict[str, Any]]:
    mem = {r["run_id"]: r["peak_mib"] for r in memory_peak(con)}
    runs = con.execute(
        """SELECT run_id, prompt_mix, policy, arrival_rate_rps, duration_s,
                  discard_start_s, load_t0_ns
             FROM runs WHERE status='finished' AND load_t0_ns IS NOT NULL
             ORDER BY run_id""").fetchall()
    out = []
    for r in runs:
        span = r["duration_s"] - (r["discard_start_s"] or 0)
        if span <= 0:
            continue
        t0 = r["load_t0_ns"] + (r["discard_start_s"] or 0) * 1e9
        t1 = t0 + span * 1e9
        agg = con.execute(
            """SELECT sum(status='success') ok,
                      sum(status='success' AND first_token_ns-arrived_ns <= 250000000) ontime,
                      sum(status='success' AND output_tokens IS NOT NULL) ntok,
                      sum(CASE WHEN status='success' THEN output_tokens ELSE 0 END) tok,
                      sum(status<>'client_overflow') submitted
                 FROM requests
                WHERE run_id=? AND is_warmup=0 AND arrived_ns>=? AND arrived_ns<?""",
            (r["run_id"], t0, t1)).fetchone()
        ok = agg["ok"] or 0
        sub = agg["submitted"] or 0
        out.append({
            "run_id": r["run_id"],
            "prompt_mix": r["prompt_mix"],
            "policy": r["policy"],
            "arrival_rate_rps": r["arrival_rate_rps"],
            "span_s": round(span, 1),
            "submitted": sub,
            "success": ok,
            "success_rate": round(ok / sub, 4) if sub else None,
            "served_rps": round(ok / span, 3),
            "on_time_250ms": agg["ontime"] or 0,
            "on_time_rps": round((agg["ontime"] or 0) / span, 3),
            "output_tokens": agg["tok"] or 0,
            "output_tps": round((agg["tok"] or 0) / span, 1),
            "peak_mib": mem.get(r["run_id"]),
        })
    return out


# ---------------------------------------------------------------- 6. 闭环低估
def closed_loop(con: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for rid in MAIN_RUNS:
        meta = con.execute(
            """SELECT prompt_mix, policy, arrival_rate_rps, duration_s,
                      discard_start_s, load_t0_ns
                 FROM runs WHERE run_id=?""", (rid,)).fetchone()
        if meta is None:
            continue
        t0 = meta["load_t0_ns"] + (meta["discard_start_s"] or 0) * 1e9
        t1 = meta["load_t0_ns"] + meta["duration_s"] * 1e9
        rows = con.execute(
            """SELECT first_token_ns, finish_ns, arrived_ns, enqueued_ns,
                      processing_start_ns
                 FROM requests WHERE run_id=? AND status='success'
                   AND planned_ns>=? AND planned_ns<?""",
            (rid, t0, t1)).fetchall()
        e2e = [(r["finish_ns"] - r["arrived_ns"]) / 1e9 for r in rows
               if r["finish_ns"] and r["arrived_ns"]]
        ttft = [(r["first_token_ns"] - r["arrived_ns"]) / 1e6 for r in rows
                if r["first_token_ns"] and r["arrived_ns"]]
        qw = [(r["processing_start_ns"] - r["enqueued_ns"]) / 1e6 for r in rows
              if r["processing_start_ns"] and r["enqueued_ns"]]
        if not e2e:
            continue
        mean_e2e = statistics.mean(e2e)
        implied = 1.0 / mean_e2e if mean_e2e > 0 else None
        out.append({
            "run_id": rid,
            "prompt_mix": meta["prompt_mix"],
            "policy": meta["policy"],
            "offered_rps": meta["arrival_rate_rps"],
            "n_success": len(e2e),
            "mean_e2e_s": round(mean_e2e, 3),
            "implied_max_rps_single_client": round(implied, 3) if implied else None,
            "offered_over_implied": round(meta["arrival_rate_rps"] / implied, 2)
            if implied else None,
            "mean_ttft_ms": round(statistics.mean(ttft), 1) if ttft else None,
            "p95_ttft_ms": p95(ttft),
            "mean_queue_wait_ms": round(statistics.mean(qw), 1) if qw else None,
            "closed_loop_can_reach_offered": bool(implied and implied >= meta["arrival_rate_rps"]),
        })
    return out


# ---------------------------------------------------------------- 7. 方法对比
def method_compare() -> list[dict[str, Any]]:
    r = subprocess.run(
        [sys.executable, "eval/s9_method_compare.py", "--json"], cwd=REPO,
        capture_output=True, text=True, env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"})
    if r.returncode != 0:
        raise SystemExit(f"s9_method_compare 失败：{r.stderr[:400]}")
    d = json.loads(r.stdout)
    return d["rows"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--context-run", default="a-conc-s103",
                    help="生成 request→实例/版本 关联的示例 run")
    ap.add_argument("--batch-runs", nargs="*", default=None,
                    help="生成逐批调度原因表的 run（默认 G3 分离点的两臂）")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    try:
        print("[1/7] 逐窗 × 长短类")
        write_csv("s9_window_class_stats.csv", window_class_stats(con))
        print("[2/7] 每 run 结果计数")
        write_csv("s9_outcomes.csv", outcomes(con))
        write_csv("s9_failed_requests.csv", failed_requests(con))
        print("[3/7] request → 实例 / 模型 / 配置版本")
        write_csv("s9_request_context.csv", request_context(con, args.context_run))
        write_csv("s9_single_request_trace.csv", single_request_trace(con, args.context_run))
        print("[4/7] 逐批调度原因")
        bruns = args.batch_runs or ["m-mixed-fcfs-r3-s101", "m-mixed-budget-r3-s101"]
        brows, bsum = batch_schedule(con, bruns)
        write_csv("s9_batch_schedule.csv", brows)
        write_csv("s9_batch_reason_summary.csv", bsum)
        print("[5/7] 峰值显存")
        write_csv("s9_memory_peak.csv", memory_peak(con))
        write_csv("s9_throughput.csv", throughput(con))
        print("[6/7] 闭环压测上限")
        write_csv("s9_closed_loop.csv", closed_loop(con))
        print("[7/7] 规则基线 vs 协变量归因")
        write_csv("s9_method_compare.csv", method_compare())
    finally:
        con.close()
    print("done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
