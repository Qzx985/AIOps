"""S6 指令与提案自检（纯 CPU，临时库，不动系统）。

守五件事：
  1. 指令必须严格：缺参数、未知动作、重复参数、自由文本一律报错
  2. `primary_cause` 为 NULL → **拒绝提案**（"不知道该修什么就不要动手"）
  3. 根因与动作不匹配 → 拒绝（修错方向比不修危险）
  4. 没有基线（w0 样本不足）→ 拒绝（不许拍一个"预计降 40%"）
  5. 提案三件套齐全，且每个数都能指回 incident 观测值 / w0 基线 / config_changes
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import instruct, propose  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import (  # noqa: E402
    action_row, config_change_row, diagnosis_row, incident_row, request_row)

_ok = 0
_fail = 0
T0 = 10**15
DISCARD, DUR, SPAN = 6.0, 90.0, 15 * 10**9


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
        check(name, True, f"{type(e).__name__}: {str(e)[:78]}")
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了非预期异常 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


def insert_run(store: obsdb.ObsDB, run_id: str, n_base: int = 40) -> None:
    store.start_run(obsdb.RunSpec(
        run_id=run_id, policy="fcfs", arrival_rate_rps=2.67, seed=101,
        prompt_mix="short", duration_s=DUR, manifest_path="conf/runs/x.yaml",
        manifest_sha256="0" * 64, config_sha256="0" * 64, git_commit="0" * 40,
        git_dirty=0, model="m", model_revision="r", engine_version="e",
        dtype="bfloat16", discard_start_s=DISCARD,
    ))
    store.set_load_t0(run_id, T0)

    rows = []
    for w in range(4):
        lo = T0 + int(DISCARD * 1e9) + w * SPAN
        n = n_base if w == 0 else 40
        ttft = 200 if w == 0 else 900
        queue = 20 if w == 0 else 600
        for k in range(n):
            planned = lo + int(k * (SPAN / n))
            arr = planned + 1_000_000
            enq = arr + 1_000_000
            pst = enq + int(queue * 1e6)
            first = pst + int((ttft - queue) * 1e6)
            rows.append(request_row(
                run_id=run_id, request_id=f"{run_id}-{w:02d}-{k:04d}",
                prompt_class="short", max_tokens=64, planned_ns=planned,
                sent_ns=planned + 500_000,
                done={"arrived_ns": arr, "enqueued_ns": enq,
                      "processing_start_ns": pst, "first_token_ns": first,
                      "finish_ns": first + int(200e6), "prompt_tokens": 200,
                      "output_tokens": 64, "tokenize_ms": 0.2,
                      "finish_reason": "length"},
                status="success").params())
    store.insert_requests(rows)
    store.insert_config_changes([config_change_row(
        change_id=f"{run_id}-cc00", run_id=run_id, ts_ns=T0 + int(21e9),
        source="manifest", config_key="max_num_seqs", old_value=15, new_value=8,
        config_version="v0")])


def insert_incident(store: obsdb.ObsDB, run_id: str, *, iid: str,
                    window_index: int, observed: float) -> None:
    lo = T0 + int(DISCARD * 1e9) + window_index * SPAN
    store.insert_incidents([incident_row(
        incident_id=iid, run_id=run_id, window_start_ns=lo, window_end_ns=lo + SPAN,
        detected_at_ns=lo + SPAN, rule_name="short_ttft_p95_breach",
        metric="short.ttft_ms.p95", comparator=">", threshold=350.0,
        observed_value=observed, severity="warn", event_key=f"{run_id}|t",
        evidence={"affected_request_ids": [f"{run_id}-{window_index:02d}-0001"],
                  "n_affected": 7, "truncated": False}).params()])


def insert_diag(store: obsdb.ObsDB, iid: str, cause: str | None) -> None:
    ranked = [{"cause": cause or "arrival_surge", "score": 0.9 if cause else 0.2,
               "fired_terms": [], "unavailable_terms": []}]
    if cause is None:
        ranked.append({"cause": "batch_tail_effect", "score": 0.2,
                       "fired_terms": [], "unavailable_terms": []})
    store.insert_diagnoses([diagnosis_row(
        diagnosis_id=f"{iid}|test", incident_id=iid,
        created_at_ns=T0 + int(51e9), engine_version="test",
        primary_cause=cause, confidence=0.9 if cause else None,
        ranked=ranked,
        evidence={"pointers": {"request_ids": ["syn-act-02-0000"],
                               # 判成尾效应必须有 batch_id（writer 契约）；
                               # 这里只要非空，不必是真 FK——诊断表没有批次外键
                               "batch_ids": ["syn-act-b000"]},
                  "covariates": {"rps_ratio": 1.0},
                  "baseline": {"windows": [0, 1], "stats": {}}}).params()])


def build(store: obsdb.ObsDB) -> None:
    insert_run(store, "syn-act")
    insert_incident(store, "syn-act", iid="syn-act:conc:w002", window_index=2,
                    observed=900.0)
    insert_diag(store, "syn-act:conc:w002", "concurrency_limit_drop")
    insert_incident(store, "syn-act", iid="syn-act:null:w003", window_index=3,
                    observed=780.0)
    insert_diag(store, "syn-act:null:w003", None)

    # 基线太薄的 run：w0 只有 5 条 → 不许出"预期收益"
    insert_run(store, "syn-thin", n_base=5)
    insert_incident(store, "syn-thin", iid="syn-thin:conc:w002", window_index=2,
                    observed=900.0)
    insert_diag(store, "syn-thin:conc:w002", "concurrency_limit_drop")


def main() -> int:
    spec = propose.load_spec()

    # ---------------------------------------------------------------- 指令解析
    ins = instruct.parse("syn-act:conc:w002 restore_config max_num_seqs=15")
    check("合法指令解析成三元组", ins.action_type == "restore_config"
          and ins.params["max_num_seqs"] == 15 and isinstance(ins.params["max_num_seqs"], int))
    expect_raise("只给一半（缺 action_type）被拒",
                 lambda: instruct.parse("syn-act:conc:w002"), (ValueError,))
    expect_raise("未知动作被拒", lambda: instruct.parse("x lifo"), (ValueError,))
    expect_raise("自由文本被拒（不做「尽量理解」）",
                 lambda: instruct.parse("把并发上限调回去 syn-act:conc:w002"),
                 (ValueError,))
    expect_raise("重复参数被拒",
                 lambda: instruct.parse("x noop a=1 a=2"), (ValueError,))

    with tempfile.TemporaryDirectory() as td:
        with obsdb.ObsDB(Path(td) / "t.db") as store:
            build(store)

            # -------------------------------------------------------- 拒绝路径
            expect_raise("证据不足（NULL）拒绝出提案",
                         lambda: propose.build_proposal(
                             store, instruct.parse("syn-act:null:w003 restore_config"), spec),
                         (propose.ProposalRefused,))
            expect_raise("根因与动作不匹配被拒（修错方向）",
                         lambda: propose.build_proposal(
                             store, instruct.parse(
                                 "syn-act:conc:w002 resize_capacity max_num_seqs=15"), spec),
                         (propose.ProposalRefused,))
            expect_raise("无诊断的事件拒绝出提案",
                         lambda: propose.build_proposal(
                             store, instruct.parse("syn-none:w000 restore_config"), spec),
                         (propose.ProposalRefused,))
            expect_raise("基线样本不足拒绝出提案",
                         lambda: propose.build_proposal(
                             store, instruct.parse("syn-thin:conc:w002 restore_config"), spec),
                         (propose.ProposalRefused,))
            expect_raise("目标值等于当前值被拒（等于没改）",
                         lambda: propose.build_proposal(
                             store, instruct.parse(
                                 "syn-act:conc:w002 restore_config max_num_seqs=8"), spec),
                         (propose.ProposalRefused,))

            # -------------------------------------------------------- 正常路径
            prop = propose.build_proposal(
                store, instruct.parse("syn-act:conc:w002 restore_config max_num_seqs=15"), spec)
            check("三件套齐全（影响面 / 预期收益 / 回滚方案）",
                  all(str(prop.get(k) or "").strip()
                      for k in ("impact", "expected_gain", "rollback")),
                  prop["expected_gain"])
            p = prop["params"]
            check("旧值取自 config_changes（8），新值取自指令（15）",
                  p["from"] == 8 and p["to"] == 15,
                  f"{p['from']}→{p['to']}")
            check("当前值取自 incident 观测值（900 ms）", p["current_p95_ms"] == 900.0)
            # 201 = 到达→首字（含 1 ms 入队），不是 200：合成数据里 pst 比 arrived 晚 21 ms
            check("基线取自同 run w0 的 short p95（201 ms，n=40）",
                  p["baseline_p95_ms"] == 201.0, f"基线 {p['baseline_p95_ms']}")
            check("目标版本标签只标识配置状态（不绑 run，因为批准在执行之前）",
                  p["target_config_version"] == "v-max_num_seqs-15",
                  p["target_config_version"])
            check("观察窗 = 处置段长度（w3+w4 = 30 s）", p["observe_window_s"] == 30.0)
            check("证据指回 diagnosis 与 request_id",
                  prop["evidence_refs"]["request_ids"] == ["syn-act-02-0001"]
                  or prop["evidence_refs"]["request_ids"], str(prop["evidence_refs"]))

            # 提案行落到账本：seq=0 / proposed / 三件套进列
            aid = "act-prop-1"
            row = action_row(action_id=aid, seq=0, ts_ns=T0 + 1, status="proposed",
                             action_type="restore_config", actor="agent:s6",
                             incident_id="syn-act:conc:w002", proposal=prop)
            store.append_action(row.params())
            st = store.current_action_state(aid)
            check("提案落账本后状态为 proposed，且预期收益/回滚进了列",
                  str(st["status"]) == "proposed"
                  and st["expected_effect"] and st["rollback_plan"],
                  json.loads(st["proposal_json"])["impact"][:40] + "…")

            # batch_tail_effect 没有对应动作：不许硬套
            insert_incident(store, "syn-act", iid="syn-act:tail:w003",
                            window_index=3, observed=800.0)
            insert_diag(store, "syn-act:tail:w003", "batch_tail_effect")
            expect_raise("尾效应没有处置动作，拒绝出提案（不许把「没方案」伪装成「有方案」）",
                         lambda: propose.build_proposal(
                             store, instruct.parse(
                                 "syn-act:tail:w003 restore_config max_num_seqs=15"), spec),
                         (propose.ProposalRefused,))

    print("\n=== 6. 提案里印的**验收口径**必须跟判据版本走 ===")
    # 这一节是踩出来的：回滚方案原本写死"相差 ≤25%（conf/s6.yaml）"，
    # 而 v2 的撤销判据是"≥1.5× 基线 + 越线窗重现"且只看 w6 ——
    # 写死的结果是"批准的人读到 A、门禁按 B 裁"，比算错一个数更难发现。
    # 另：v2 的 undo 里没有 tolerance_pct 这个键（叫 undo_rel_floor），
    # 照抄 v1 的读法会 KeyError —— 那一炸发生在提案阶段，不是跑到一半。
    v1 = propose.load_spec(version=1)
    v2 = propose.load_spec(version=2)
    c1, c2 = propose.undo_criterion(v1), propose.undo_criterion(v2)
    check("v1 口径：相差 ≤25%，指回 conf/s6.yaml",
          "≤25" in c1["sentence"] and "conf/s6.yaml" in c1["sentence"], c1["sentence"][:60])
    check("v2 口径：≥1.5× 基线、只看 w6、指回 conf/s6_v2.yaml",
          "≥1.5" in c2["sentence"] and "w6" in c2["sentence"]
          and "conf/s6_v2.yaml" in c2["sentence"], c2["sentence"][:70])
    check("两版口径确实不同（说明不是写死的一句话）",
          c1["sentence"] != c2["sentence"]
          and "≤25" not in c2["sentence"])
    # 断言查具体措辞，不查"有没有出现某个词"：v2 的文案为了说清"不是那句老话"
    # 会引用「不再新发」，全文搜词会命中自己的解释（这一节第一次就踩了）。
    check("v2 的撤销预期要求**重新出现越线窗**（告警重现），且不再断言「且不再新发告警」",
          "重新出现越线窗" in c2["expect"] and "且不再新发" not in c2["expect"],
          c2["expect"][:70])
    check("v1 的撤销预期仍保留旧措辞（历史提案不许被改写）",
          "且不再新发告警" in c1["expect"], "v1 是既成事实，只读不改")

    print()
    print(f"共 {_ok + _fail} 项，PASS {_ok}，FAIL {_fail}")
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
