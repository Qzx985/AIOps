"""S5 归因：读库 → 排根因 → （可选）落 `diagnoses`。

用法：

    # 只看不写（默认）
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s5_attribute.py --run-id f-arrival-s101

    # 写库（同一 run 已诊断过要先 --replace）
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s5_attribute.py \
        --run-id f-arrival-s101 --write

    # 九组正式 f-* 一起
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s5_attribute.py --formal --write

默认不写库：诊断是"对已有数据的再解释"，跑错了不该污染观测库（同 s4_diagnose.py）。
写完立刻做一次 request_id / batch_id 可 join 校验——C 红线不靠自觉。

**这个脚本不读 ground truth**（B.12）。它不知道哪一类故障被注入，
打印出来的 `primary_cause` 是诊断的结论，不是答案。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import attrib  # noqa: E402
from p1.diag import rank  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

# 九组正式故障 run。写死是有意的：它是预注册的评估集，不是"库里挑出来的"。
FORMAL_RUNS = [f"f-{cls}-s{seed}" for cls in ("arrival", "len", "conc")
               for seed in (101, 102, 103)]


def print_run(store: obsdb.ObsDB, run_id: str, spec: dict) -> list[rank.DiagnosisRow]:
    feats = attrib.extract_run(store, run_id, spec)
    rows = rank.diagnose_run(store, run_id, spec)
    print(f"\n=== {run_id}  policy={feats.policy} mix={feats.prompt_mix} ===")
    print(f"{'窗':>3} {'规则':<28} {'观测':>9}  {'首选根因':<22} {'分':>5}  {'次选':<22} {'分':>5}")
    for row in rows:
        ranked = json.loads(row.ranked_json)
        top, second = ranked[0], ranked[1]
        cause = row.primary_cause or "∅（证据不足）"
        print(f"{_win(row):>3} {_rule(store, row.incident_id):<28} "
              f"{_observed(store, row.incident_id):>9.1f}  "
              f"{cause:<22} {top['score']:>5.2f}  "
              f"{second['cause']:<22} {second['score']:>5.2f}")
    return rows


def _win(row: rank.DiagnosisRow) -> int:
    return json.loads(row.evidence_json)["window"]["index"]


def _rule(store: obsdb.ObsDB, incident_id: str) -> str:
    r = store.conn.execute("SELECT rule_name FROM incidents WHERE incident_id=?",
                           (incident_id,)).fetchone()
    return str(r["rule_name"])


def _observed(store: obsdb.ObsDB, incident_id: str) -> float:
    r = store.conn.execute("SELECT observed_value FROM incidents WHERE incident_id=?",
                           (incident_id,)).fetchone()
    return float(r["observed_value"])


def verify_pointers(store: obsdb.ObsDB, run_id: str) -> dict[str, int]:
    """逐条诊断把 pointers 里的 id 拿到原表 join。任何一条 join 不到都算失败。"""
    checked = missing = total_req = total_batch = 0
    for r in store.conn.execute(
            "SELECT d.diagnosis_id, d.evidence_json FROM diagnoses d "
            "JOIN incidents i ON i.incident_id = d.incident_id WHERE i.run_id = ?",
            (run_id,)).fetchall():
        ev = json.loads(r["evidence_json"])
        p = ev.get("pointers") or {}
        for rid in p.get("request_ids") or []:
            total_req += 1
            if store.conn.execute("SELECT 1 FROM requests WHERE run_id=? AND request_id=?",
                                  (run_id, rid)).fetchone() is None:
                missing += 1
        for bid in p.get("batch_ids") or []:
            total_batch += 1
            if store.conn.execute("SELECT 1 FROM batches WHERE run_id=? AND batch_id=?",
                                  (run_id, bid)).fetchone() is None:
                missing += 1
        checked += 1
    return {"diagnoses": checked, "request_ids": total_req, "batch_ids": total_batch,
            "missing": missing}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", action="append", default=[])
    ap.add_argument("--formal", action="store_true", help="九组正式 f-*")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--replace", action="store_true")
    args = ap.parse_args()

    runs = list(args.run_id) + (FORMAL_RUNS if args.formal else [])
    if not runs:
        ap.error("给 --run-id 或 --formal")
    spec = attrib.load_spec()

    with obsdb.ObsDB() as store:
        total = 0
        for rid in runs:
            rows = print_run(store, rid, spec)
            total += len(rows)
            if not args.write:
                continue
            if args.replace:
                n = store.clear_diagnoses(rid)
                print(f"  [replace] 清掉旧诊断 {n} 条")
            store.insert_diagnoses([r.params() for r in rows])
            v = verify_pointers(store, rid)
            status = "OK" if v["missing"] == 0 else "FAIL"
            print(f"  [db] 写入 {len(rows)} 条；指针 join {status}"
                  f"（request {v['request_ids']} / batch {v['batch_ids']}，"
                  f"缺失 {v['missing']}）")

    print(f"\n共 {total} 条诊断" + ("（已落库）" if args.write else "（未写库，加 --write）"))
    if args.write and total == 0:
        print("没有事件可诊断：先跑 s4_diagnose.py 把 incidents 建起来")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
