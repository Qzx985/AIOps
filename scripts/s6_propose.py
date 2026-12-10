"""S6 提案 CLI：一条处置指令 → 一份可审的方案。

用法：

    # 只看方案（默认不写库）
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_propose.py \
        "c-conc-s101:service_queue_wait_p95_high:w002 restore_config max_num_seqs=15"

    # 落成账本的 proposed 行（seq=0）
    ... --write

    # 把所有可提案的诊断扫一遍（看覆盖率，不写库）
    ... --sweep

默认不写库：提案是一个"待审"的东西，扫一遍不等于要审一遍。
被拒绝的提案（证据不足 / 根因与动作不匹配 / 没有基线）会**把原因印出来**——
拒绝是结论，不是错误，不许静默吞掉。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import instruct, propose  # noqa: E402
from p1.diag import attrib  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import action_row  # noqa: E402


def show(ins: instruct.Instruction, prop: dict, *, action_id: str | None) -> None:
    print(f"\n=== {ins.incident_id} → {ins.action_type} ===")
    print(f"  影响面：{prop['impact']}")
    print(f"  预期收益：{prop['expected_gain']}")
    print(f"  回滚方案：{prop['rollback']}")
    p = prop["params"]
    print(f"  参数：{p['config_key']} {p['from']}→{p['to']}；目标版本 {p['target_config_version']}；"
          f"观察窗 {p['observe_window_s']:g}s")
    refs = prop["evidence_refs"]
    print(f"  证据：{refs['diagnosis_id']}；请求 {refs['request_ids']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("instruction", nargs="?", help="<incident_id> <action_type> [k=v ...]")
    ap.add_argument("--sweep", action="store_true", help="扫所有可提案诊断")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--actor", default="agent:s6", help="提议人（必须是 agent:*）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    spec = propose.load_spec()
    ok = refused = 0

    with obsdb.ObsDB() as store:
        if args.sweep:
            rows = store.conn.execute(
                "SELECT incident_id FROM incidents WHERE merged_into IS NULL "
                "ORDER BY run_id, window_start_ns").fetchall()
            for r in rows:
                iid = str(r["incident_id"])
                diag = store.conn.execute(
                    "SELECT primary_cause FROM diagnoses WHERE incident_id=?", (iid,)
                ).fetchone()
                cause = None if diag is None else diag["primary_cause"]
                action = (spec["actions"]["cause_map"].get(str(cause)) if cause else None)
                if not action:
                    refused += 1
                    why = ("无诊断" if diag is None else
                           "证据不足（primary_cause=NULL）" if cause is None else
                           f"根因 {cause} 无对应动作")
                    print(f"[refuse] {iid}: {why}")
                    continue
                try:
                    prop = propose.build_proposal(
                        store, instruct.Instruction(iid, action), spec)
                except propose.ProposalRefused as e:
                    refused += 1
                    print(f"[refuse] {iid}: {e}")
                    continue
                ok += 1
                if args.json:
                    print(json.dumps({"incident_id": iid, "proposal": prop},
                                     ensure_ascii=False))
                else:
                    print(f"[ok] {iid}: {action}｜{prop['expected_gain']}")
            print(f"\n可提案 {ok}、拒绝 {refused}（共 {ok + refused} 个事件头）")
            return 0

        if not args.instruction:
            ap.error("给一条指令，或用 --sweep")
        try:
            ins = instruct.parse(args.instruction)
        except ValueError as e:
            print(f"[指令无效] {e}")
            return 2

        try:
            prop = propose.build_proposal(store, ins, spec)
        except propose.ProposalRefused as e:
            print(f"[拒绝提案] {e}")
            return 3

        action_id = args.instruction.split()[0] + "|" + ins.action_type
        show(ins, prop, action_id=action_id)
        if not args.write:
            print("\n（未写库；加 --write 落成 proposed 行）")
            return 0
        if args.actor and not str(args.actor).startswith("agent:"):
            print("[拒绝] 提议人必须是 agent:*，人工只在 approve 阶段出现")
            return 2
        store.append_action(action_row(
            action_id=action_id, seq=0, ts_ns=store.conn.execute(
                "SELECT COALESCE(MAX(ts_ns),0) FROM actions").fetchone()[0] + 1,
            status="proposed", action_type=ins.action_type, actor=args.actor,
            incident_id=ins.incident_id, proposal=prop).params())
        print(f"\n[db] 已落 proposed：{action_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
