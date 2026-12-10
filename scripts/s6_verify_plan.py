"""S6 动作计划与执行链自检（纯 CPU，临时库 + 临时 manifest，不动真系统）。

守四件事：
  1. `action_plan` 的解析：at_s 严格递增、只认三个键、撤销不能指向自己
  2. **开跑前的闸门**：计划里任何一个 action 不是 approved，run 必须拒绝启动
     （这是 C 红线的第一道；第二道在 execute.apply 里）
  3. `execute.apply` 在未批准时**在发 HTTP 之前**就拒绝（不碰服务）
  4. 未实现的动作（isolate_long 的运行时入口）必须显式失败并留痕，
     不许"看起来改过了"
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import execute  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.run import Manifest, check_actions_approved  # noqa: E402
from p1.observe.writer import action_row  # noqa: E402

_ok = 0
_fail = 0
T0 = 10**15
PROPOSAL = {"impact": "并发上限 8→15", "expected_gain": "p95 从 900 回到 250",
            "rollback": "调回 8",
            "params": {"config_key": "max_num_seqs", "from": 8, "to": 15,
                       "observe_window_s": 30.0, "run_id": "f-conc-s101"}}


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
        check(name, True, f"{type(e).__name__}: {str(e)[:76]}")
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了非预期异常 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


BODY = """\
run_id: a-test-s101
policy: fcfs
seed: 101
workload:
  prompt_mix: short
  arrival_rate_rps: 2.67
  duration_s: 111
  max_tokens: 64
  max_in_flight: 512
  discard_start_s: 6
policy_config:
  max_wait_ms: 50
  batch_target: 8
{plan}"""


def write_manifest(td: Path, plan: str) -> Path:
    p = td / "a-test.yaml"
    p.write_text(BODY.format(plan=plan), encoding="utf-8")
    return p


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)

        # ---------------------------------------------------- 解析
        good = write_manifest(td, (
            "action_plan:\n"
            "- at_s: 51\n  action_id: 'a-test-s101|apply'\n"
            "- at_s: 81\n  action_id: 'a-test-s101|undo'\n"
            "  undo_of: 'a-test-s101|apply'\n"))
        man = Manifest.load(good)
        check("解析出两条动作计划且顺序正确",
              [i["action_id"] for i in man.action_plan]
              == ["a-test-s101|apply", "a-test-s101|undo"]
              and man.action_plan[1]["undo_of"] == "a-test-s101|apply",
              f"{man.action_plan}")

        bad_order = write_manifest(td, (
            "action_plan:\n"
            "- at_s: 81\n  action_id: 'x|a'\n"
            "- at_s: 51\n  action_id: 'x|b'\n"))
        expect_raise("at_s 不是严格递增被拒",
                     lambda: Manifest.load(bad_order), (ValueError,))

        bad_key = write_manifest(td, (
            "action_plan:\n- at_s: 51\n  action_id: 'x|a'\n  value: 8\n"))
        expect_raise("action_plan 里塞了改什么（value）被拒",
                     lambda: Manifest.load(bad_key), (ValueError,))

        self_undo = write_manifest(td, (
            "action_plan:\n- at_s: 51\n  action_id: 'x|a'\n  undo_of: 'x|a'\n"))
        expect_raise("撤销动作指向自己被拒",
                     lambda: Manifest.load(self_undo), (ValueError,))

        # ---------------------------------------------------- 开跑前闸门
        with obsdb.ObsDB(td / "t.db") as store:
            store.start_run(obsdb.RunSpec(
                run_id="a-test-s101", policy="fcfs", arrival_rate_rps=2.67, seed=101,
                prompt_mix="short", duration_s=111.0, manifest_path="x",
                manifest_sha256="0" * 64, config_sha256="0" * 64, git_commit="0" * 40,
                git_dirty=0, model="m", model_revision="r", engine_version="e",
                dtype="bfloat16", discard_start_s=6.0))

            for aid in ("a-test-s101|apply", "a-test-s101|undo"):
                store.append_action(action_row(
                    action_id=aid, seq=0, ts_ns=T0, status="proposed",
                    action_type="restore_config", actor="agent:s6",
                    proposal=PROPOSAL).params())

            expect_raise("计划里的动作还没批准 → run 拒绝启动",
                         lambda: check_actions_approved(store, man), (RuntimeError,))

            expect_raise("execute.apply 在未批准时、发 HTTP 之前就拒绝",
                         lambda: execute.apply(store, "a-test-s101|apply",
                                               "http://127.0.0.1:9", run_id="a-test-s101"),
                         (RuntimeError,))

            for aid in ("a-test-s101|apply", "a-test-s101|undo"):
                store.append_action(action_row(
                    action_id=aid, seq=1, ts_ns=T0 + 1, status="approved",
                    action_type="restore_config", actor="human:test",
                    target_config_version="v-max_num_seqs-15",
                    observe_window_s=30.0).params())
            check_actions_approved(store, man)
            check("两个动作都批准后，开跑前闸门放行", True)

            # ---------------------------------------------------- 未实现的动作
            store.append_action(action_row(
                action_id="a-test-s101|iso", seq=0, ts_ns=T0, status="proposed",
                action_type="isolate_long", actor="agent:s6",
                proposal={**PROPOSAL, "params": {"config_key": "isolate_long",
                                                 "from": 0, "to": 4,
                                                 "observe_window_s": 30.0}}).params())
            store.append_action(action_row(
                action_id="a-test-s101|iso", seq=1, ts_ns=T0 + 1, status="approved",
                action_type="isolate_long", actor="human:test",
                target_config_version="v-isolate_long-4",
                observe_window_s=30.0).params())
            expect_raise("isolate_long 运行时入口未实现 → 显式失败（不许假装改过）",
                         lambda: execute.apply(store, "a-test-s101|iso",
                                               "http://127.0.0.1:9", run_id="a-test-s101"),
                         (RuntimeError,))

            # ---------------------------------------------------- 观察窗
            check("正向动作看 after 段（w3-w4），撤销看 undo 段（w5-w6）",
                  execute.watch_segment({"config_key": "max_num_seqs"}) == "after"
                  and execute.watch_segment({"undo_of": "x|apply"}) == "undo",
                  "用错段不会抛异常，只会安静地给出方向相反的结论")
            expect_raise("只有 executed 的动作能闭合观察窗",
                         lambda: execute.observe(store, "a-test-s101|apply",
                                                 "a-test-s101"), (RuntimeError,))

    print()
    print(f"共 {_ok + _fail} 项，PASS {_ok}，FAIL {_fail}")
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
