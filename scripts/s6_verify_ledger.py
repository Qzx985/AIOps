"""S6 账本自检（纯 CPU，临时库，不占 GPU、不动真系统）。

守五件事：
  1. 状态机：proposed → approved → executed → observed → undone，别的迁移一律拒绝
     （尤其 proposed 直接跳 executed —— 那条一旦放行，人工闸门就没了）
  2. 提议三件套（影响面 / 预期收益 / 回滚方案）缺一件就不许进库
  3. approve / reject 的 actor 必须是 `human:*`：脚本自批等于没有闸门
  4. executed 必须带目标配置版本与正观察窗；undone 必须指回撤销它的动作
  5. 只追加：UPDATE / DELETE 被 schema 触发器挡住

外加一条**执行闸门**的负向测试：账本最新状态还是 proposed 时，
`s6_act.py` 的执行入口必须拒绝（这是 C 红线的代码化，不是文档承诺）。
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import action_row  # noqa: E402

_ok = 0
_fail = 0
T0 = 10**15


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok, _fail
    if cond:
        _ok += 1
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        _fail += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def expect_raise(name: str, fn, exc: tuple[type[BaseException], ...]) -> None:
    try:
        fn()
    except exc as e:
        check(name, True, f"{type(e).__name__}: {str(e)[:70]}")
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了非预期异常 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


PROPOSAL = {"impact": "并发上限 8→15，在飞请求增加", "expected_gain": "short p95 降 40%",
            "rollback": "/admin/limit 调回 8"}


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        with obsdb.ObsDB(Path(td) / "t.db") as store:
            aid = "act-001"

            # ---------------------------------------------------- 字段级
            expect_raise("提议缺三件套被拒",
                         lambda: action_row(action_id=aid, seq=0, ts_ns=T0,
                                            status="proposed", action_type="restore_config",
                                            proposal={"impact": "x"}), (ValueError,))
            expect_raise("批准不带目标配置版本被拒", 
                         lambda: action_row(action_id=aid, seq=1, ts_ns=T0,
                                            status="approved", action_type="restore_config",
                                            actor="human:qz"), (ValueError,))
            expect_raise("批准不带观察窗被拒（观察窗是方案的一部分）",
                         lambda: action_row(action_id=aid, seq=1, ts_ns=T0,
                                            status="approved", action_type="restore_config",
                                            actor="human:qz",
                                            target_config_version="v9"), (ValueError,))
            expect_raise("approve 用 agent 身份被拒（不许自批）",
                         lambda: action_row(action_id=aid, seq=1, ts_ns=T0,
                                            status="approved", action_type="restore_config",
                                            actor="agent:s6"), (ValueError,))
            expect_raise("execute 缺目标配置版本被拒",
                         lambda: action_row(action_id=aid, seq=2, ts_ns=T0,
                                            status="executed", action_type="restore_config",
                                            observe_window_s=30.0,
                                            observe_start_ns=T0), (ValueError,))
            expect_raise("execute 缺观察窗被拒",
                         lambda: action_row(action_id=aid, seq=2, ts_ns=T0,
                                            status="executed", action_type="restore_config",
                                            target_config_version="v9"), (ValueError,))
            expect_raise("undone 指向自己被拒",
                         lambda: action_row(action_id=aid, seq=4, ts_ns=T0, status="undone",
                                            action_type="restore_config",
                                            undo_of_action_id=aid,
                                            actor="agent:s6"), (ValueError,))
            expect_raise("failed 不写原因被拒",
                         lambda: action_row(action_id=aid, seq=1, ts_ns=T0, status="failed",
                                            action_type="restore_config"), (ValueError,))

            r0 = action_row(action_id=aid, seq=0, ts_ns=T0, status="proposed",
                            action_type="restore_config", actor="agent:s6",
                            proposal=PROPOSAL)
            check("合法提议行可以构造，且三件套被拆进三列",
                  r0.expected_effect == PROPOSAL["expected_gain"]
                  and r0.rollback_plan == PROPOSAL["rollback"])

            # ---------------------------------------------------- 状态机
            store.append_action(r0.params())
            check("seq=0 写入成功，当前状态 proposed",
                  str(store.current_action_state(aid)["status"]) == "proposed")

            expect_raise("首行不是 proposed 被拒",
                         lambda: store.append_action(
                             action_row(action_id="act-x", seq=0, ts_ns=T0,
                                        status="approved", action_type="noop",
                                        actor="human:me").params()), (ValueError,))
            expect_raise("seq 跳号被拒",
                         lambda: store.append_action(
                             action_row(action_id=aid, seq=2, ts_ns=T0, status="executed",
                                        action_type="restore_config",
                                        target_config_version="v9",
                                        observe_window_s=30.0,
                                        observe_start_ns=T0).params()), (ValueError,))
            expect_raise("proposed 直接跳 executed 被拒（人工闸门的命门）",
                         lambda: store.append_action(
                             action_row(action_id=aid, seq=1, ts_ns=T0, status="executed",
                                        action_type="restore_config",
                                        target_config_version="v9",
                                        observe_window_s=30.0,
                                        observe_start_ns=T0).params()), (ValueError,))

            store.append_action(action_row(
                action_id=aid, seq=1, ts_ns=T0, status="approved",
                action_type="restore_config", actor="human:qz",
                target_config_version="v9", observe_window_s=30.0).params())
            store.append_action(action_row(
                action_id=aid, seq=2, ts_ns=T0, status="executed",
                action_type="restore_config", actor="agent:s6",
                target_config_version="v9", observe_window_s=30.0,
                observe_start_ns=T0).params())
            store.append_action(action_row(
                action_id=aid, seq=3, ts_ns=T0, status="observed",
                action_type="restore_config", actor="agent:s6",
                target_config_version="v9", observe_window_s=30.0,
                observe_start_ns=T0, observe_end_ns=T0 + int(30e9),
                result={"p95_before": 900.0, "p95_after": 320.0}).params())
            store.append_action(action_row(
                action_id=aid, seq=4, ts_ns=T0, status="undone",
                action_type="restore_config", actor="agent:s6",
                undo_of_action_id="act-undo-001").params())
            cur = store.current_action_state(aid)
            check("完整链走完，当前状态 = seq 最大那一行（undone, seq=4）",
                  str(cur["status"]) == "undone" and int(cur["seq"]) == 4)

            expect_raise("终态之后不许再追加",
                         lambda: store.append_action(
                             action_row(action_id=aid, seq=5, ts_ns=T0, status="observed",
                                        action_type="restore_config",
                                        target_config_version="v9",
                                        observe_window_s=1.0, observe_start_ns=T0,
                                        observe_end_ns=T0 + 1).params()), (ValueError,))

            # ---------------------------------------------------- 只追加
            expect_raise("UPDATE 被触发器挡住",
                         lambda: store.conn.execute(
                             "UPDATE actions SET status='approved' WHERE action_id=?", (aid,)),
                         (sqlite3.IntegrityError,))
            expect_raise("DELETE 被触发器挡住",
                         lambda: store.conn.execute(
                             "DELETE FROM actions WHERE action_id=?", (aid,)),
                         (sqlite3.IntegrityError,))
            rows = store.conn.execute(
                "SELECT COUNT(*) FROM actions WHERE action_id=?", (aid,)).fetchone()[0]
            check("被拒的两次改写没有留下痕迹（仍是 5 行）", rows == 5, f"{rows} 行")

            # ---------------------------------------------------- 执行闸门
            pending = action_row(action_id="act-pending", seq=0, ts_ns=T0,
                                 status="proposed", action_type="resize_capacity",
                                 actor="agent:s6", proposal=PROPOSAL)
            store.append_action(pending.params())
            state = store.current_action_state("act-pending")
            check("未批准的 action 最新状态是 proposed（执行入口必须据此拒绝）",
                  str(state["status"]) == "proposed")

            from p1.agent import gate  # noqa: PLC0415  延迟导入：S6 第 2 步才建
            expect_raise("闸门对 proposed 的 action 拒绝执行（C 红线）",
                         lambda: gate.require_approved(store, "act-pending"), (RuntimeError,))
            expect_raise("闸门对不存在的 action 拒绝",
                         lambda: gate.require_approved(store, "act-none"), (RuntimeError,))
            # 走完的链已经是 undone，再执行一次会把同一个变更打第二遍
            expect_raise("闸门对已完成（undone）的 action 拒绝重复执行",
                         lambda: gate.require_approved(store, aid), (RuntimeError,))

            aid2 = "act-002"
            store.append_action(action_row(
                action_id=aid2, seq=0, ts_ns=T0, status="proposed",
                action_type="resize_capacity", actor="agent:s6",
                proposal=PROPOSAL).params())
            store.append_action(action_row(
                action_id=aid2, seq=1, ts_ns=T0, status="approved",
                action_type="resize_capacity", actor="human:qz",
                target_config_version="v10", observe_window_s=30.0).params())
            got = gate.require_approved(store, aid2)
            check("人工批准后闸门放行，并带回批准人与目标版本",
                  got["approved_by"] == "human:qz"
                  and got["target_config_version"] == "v10"
                  and got["observe_window_s"] == 30.0, str(got))
            store.append_action(action_row(
                action_id=aid2, seq=2, ts_ns=T0, status="executed",
                action_type="resize_capacity", actor="agent:s6",
                target_config_version="v10", observe_window_s=30.0,
                observe_start_ns=T0).params())
            expect_raise("执行之后再执行一次被拒（同一次变更不许打两遍）",
                         lambda: gate.require_approved(store, aid2), (RuntimeError,))

    print()
    print(f"共 {_ok + _fail} 项，PASS {_ok}，FAIL {_fail}")
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
