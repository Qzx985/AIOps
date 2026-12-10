"""S5 归因排序层自检（纯 CPU，临时库，不碰真实观测库、不读真值）。

守五件事：
  1. 方向性：三类合成故障各自把对应的 cause 排第一，干扰项不抢首位
  2. 证据不足：所有协变量都平的时候，最高分 < 0.50 → primary_cause 为空
  3. 契约：primary 与 ranked 第一名打架、空 request_id、无 batch_id 的尾效应结论、
     非降序 ranked、confidence 与 primary 不同步 —— 都要在写库前被挡住
  4. 无关变更陷阱：窗口里**真的有** token_budget 变更时，它必须被看见、且不被归因
  5. 确定性：同一份数据两次诊断逐字相同（diagnosis_id 也相同，所以 --replace 有意义）
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import attrib  # noqa: E402
from p1.diag import rank  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import (  # noqa: E402
    config_change_row, diagnosis_row, incident_row, request_row)

_ok = 0
_fail = 0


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


# ============================================================================
# 合成 run
# ============================================================================

T0 = 10**15
DISCARD, DUR, SPAN = 6.0, 90.0, 15 * 10**9
BASE_PER_WIN = 40


def insert_run(store: obsdb.ObsDB, run_id: str) -> None:
    store.start_run(obsdb.RunSpec(
        run_id=run_id, policy="fcfs", arrival_rate_rps=2.67, seed=101,
        prompt_mix="short", duration_s=DUR, manifest_path="conf/runs/x.yaml",
        manifest_sha256="0" * 64, config_sha256="0" * 64, git_commit="0" * 40,
        git_dirty=0, model="m", model_revision="r", engine_version="e",
        dtype="bfloat16", discard_start_s=DISCARD,
    ))
    store.set_load_t0(run_id, T0)


def make_run(store: obsdb.ObsDB, run_id: str, *, per_win, batch_at, queue_at,
             long_frac_at=None, tok_at=None) -> None:
    long_frac_at = long_frac_at or (lambda w: 0.0)
    tok_at = tok_at or (lambda w, is_long: 200 if not is_long else 900)
    batches: list[tuple] = []
    rows: list[tuple] = []
    for w in range(6):
        lo = T0 + int(DISCARD * 1e9) + w * SPAN
        hi = min(lo + SPAN, T0 + int(DUR * 1e9))
        n, bs, qms, frac = per_win(w), batch_at(w), queue_at(w), long_frac_at(w)
        if n <= 0:
            continue
        step = (hi - lo) / n
        pstarts, toks = [], []
        for k in range(n):
            planned = lo + int(k * step)
            is_long = (k / n) < frac
            arrived = planned + 1_000_000
            enq = arrived + 1_000_000
            pstart = enq + int(qms * 1e6)
            first = pstart + int(200 * 1e6)
            tok = tok_at(w, is_long)
            pstarts.append(pstart)
            toks.append(tok)
            rows.append(request_row(
                run_id=run_id, request_id=f"{run_id}-{w:02d}-{k:04d}",
                prompt_class="long" if is_long else "short", max_tokens=64,
                planned_ns=planned, sent_ns=planned + 500_000,
                done={"arrived_ns": arrived, "enqueued_ns": enq,
                      "processing_start_ns": pstart, "first_token_ns": first,
                      "finish_ns": first + int(200 * 1e6), "prompt_tokens": tok,
                      "output_tokens": 64, "tokenize_ms": 0.2,
                      "finish_reason": "length"},
                status="success", batch_id=f"{run_id}-b{w:02d}-{k // bs:03d}").params())
        for g in range(0, n, bs):
            grp, gt = pstarts[g:g + bs], toks[g:g + bs]
            batches.append((run_id, f"{run_id}-b{w:02d}-{g // bs:03d}", "fcfs",
                            grp[0] - 1_000_000, grp[0], len(grp), sum(gt),
                            max(gt), min(gt), float(qms), None, None))
    store.insert_batches(batches)
    store.insert_requests(rows)


def build(store: obsdb.ObsDB) -> None:
    insert_run(store, "syn-arr")
    make_run(store, "syn-arr",
             per_win=lambda w: BASE_PER_WIN if w < 2 else 90,
             batch_at=lambda w: 1 if w < 2 else 3,
             queue_at=lambda w: 5 if w < 2 else 700)

    insert_run(store, "syn-conc")
    make_run(store, "syn-conc",
             per_win=lambda w: BASE_PER_WIN if w < 5 else 24,
             batch_at=lambda w: 1 if w < 2 else 8,
             queue_at=lambda w: 5 if w < 2 else 600)
    store.insert_config_changes([config_change_row(
        change_id="syn-conc-cc00", run_id="syn-conc", ts_ns=T0 + int(45 * 1e9),
        source="manifest", config_key="max_num_seqs", old_value=15, new_value=8,
        config_version="syn")])
    store.insert_config_changes([config_change_row(
        change_id="syn-conc-cc01", run_id="syn-conc", ts_ns=T0 + int(60 * 1e9),
        source="manifest", config_key="token_budget", old_value=16384, new_value=1536,
        config_version="syn")])

    insert_run(store, "syn-len")
    make_run(store, "syn-len",
             per_win=lambda w: BASE_PER_WIN if w < 5 else 24,
             batch_at=lambda w: 1,
             queue_at=lambda w: 5 if w < 2 else 300,
             long_frac_at=lambda w: 0.0 if w < 2 else 0.5)


def ev_fixture(request_ids=("r1",), batch_ids=("b1",)) -> dict:
    return {"pointers": {"request_ids": list(request_ids), "batch_ids": list(batch_ids)},
            "covariates": {"rps_ratio": 1.0}}


def ranked_fixture(causes: tuple[str, ...], scores: tuple[float, ...]) -> list[dict]:
    return [{"cause": c, "score": s, "fired_terms": [], "unavailable_terms": []}
            for c, s in zip(causes, scores, strict=True)]


def _tie_consistent(verdict: "rank.WindowVerdict", spec: dict) -> bool:
    """排序不变式：分数降序；分数相同的相邻两项，顺序必须服从预注册的 tie_break_order。"""
    order = list(spec["attribution"]["scoring"]["decision"]["tie_break_order"])
    r = verdict.ranked
    for a, b in zip(r, r[1:]):
        if a.score < b.score:
            return False
        if a.score == b.score and order.index(a.cause) > order.index(b.cause):
            return False
    return True


# ============================================================================
# 自检
# ============================================================================


def main() -> int:
    spec = attrib.load_spec()

    with tempfile.TemporaryDirectory() as td:
        with obsdb.ObsDB(Path(td) / "t.db") as store:
            build(store)

            # ---------------------------------------------------- 方向性
            for rid, expect, w in (("syn-arr", "arrival_surge", 2),
                                   ("syn-conc", "concurrency_limit_drop", 2),
                                   ("syn-len", "input_length_shift", 2)):
                feats = attrib.extract_run(store, rid, spec)
                v = rank.score_window(feats, w, spec)
                check(f"{rid} w{w} 首选 = {expect}", v.primary == expect,
                      f"得分 {v.ranked[0].score:.2f}，次高 {v.ranked[1].cause} "
                      f"{v.ranked[1].score:.2f}")

            arr = attrib.extract_run(store, "syn-arr", spec)
            check("干扰项 batch_tail_effect 从未拿到首位",
                  rank.score_window(arr, 3, spec).ranked[0].cause != "batch_tail_effect",
                  "它只能被拒绝，不能成为答案")

            # ---------------------------------------------------- 证据不足
            flat = rank.score_window(arr, 0, spec)
            check("全平窗（w0）：最高分 < 0.50 → primary_cause 为空",
                  flat.primary is None and flat.confidence is None,
                  f"最高 {flat.ranked[0].score:.2f}（{flat.ranked[0].cause}）")
            check("同分时按预注册顺序打破平手",
                  _tie_consistent(flat, spec),
                  "前两名 " + "/".join(f"{c.cause} {c.score:.2f}" for c in flat.ranked[:3]))

            # ---------------------------------------------------- 无关变更陷阱
            conc = attrib.extract_run(store, "syn-conc", spec)
            # w2=[36,51) 含 max_num_seqs@45；w3=[51,66) 含 token_budget@60。
            # 注意别拿"窗末纳秒"去反查窗号：w2 的 end 就是 51 s，容易把 w2 当成 w3
            # （这里踩过一次，测试红的原因是我自己选错了窗，不是代码错）。
            d2 = rank.diagnose_window(conc, 2, spec, incident_id="syn-conc:w2",
                                      rule_name="service_queue_wait_p95_high",
                                      observed=600.0)
            d3 = rank.diagnose_window(conc, 3, spec, incident_id="syn-conc:w3",
                                      rule_name="service_queue_wait_p95_high",
                                      observed=600.0)
            ev2 = __import__("json").loads(d2.evidence_json)
            ev3 = __import__("json").loads(d3.evidence_json)
            check("w2 看到的是 max_num_seqs 下调，归因也指向它",
                  ev2["observed_config_keys"] == ["max_num_seqs"]
                  and ev2["attributed_config_keys"] == ["max_num_seqs"],
                  f"observed={ev2['observed_config_keys']}")
            check("w3 窗口里真的有 token_budget 变更时，它被「看见」了",
                  "token_budget" in (ev3["observed_config_keys"] or []),
                  f"observed={ev3['observed_config_keys']}")
            check("但 token_budget 没有被归因（attributed 只认 max_num_seqs，靠回看命中）",
                  ev3["attributed_config_keys"] == ["max_num_seqs"]
                  and "token_budget" not in ev3["attributed_config_keys"])

            # ---------------------------------------------------- 契约
            ok_ranked = ranked_fixture(("arrival_surge", "batch_tail_effect"), (0.7, 0.2))
            base = dict(diagnosis_id="d1", incident_id="i1", created_at_ns=T0,
                        engine_version="v", primary_cause="arrival_surge",
                        confidence=0.7, ranked=ok_ranked, evidence=ev_fixture())
            check("合法诊断行可以构造", diagnosis_row(**base).params() is not None)
            expect_raise("primary 与 ranked 第一名不一致被拒",
                         lambda: diagnosis_row(**{**base, "primary_cause":
                                                  "concurrency_limit_drop"}),
                         (ValueError,))
            expect_raise("ranked 未按 score 降序被拒",
                         lambda: diagnosis_row(**{
                             **base, "ranked": ranked_fixture(
                                 ("arrival_surge", "batch_tail_effect"), (0.2, 0.7)),
                             "primary_cause": "batch_tail_effect", "confidence": 0.7}),
                         (ValueError,))
            expect_raise("词表外的根因被拒",
                         lambda: diagnosis_row(**{
                             **base, "ranked": ranked_fixture(("engine_overload",), (0.9,)),
                             "primary_cause": "engine_overload", "confidence": 0.9}),
                         (ValueError,))
            expect_raise("空 request_id 的证据被拒（C 红线）",
                         lambda: diagnosis_row(**{**base, "evidence": ev_fixture(
                             request_ids=())}), (ValueError,))
            expect_raise("判成尾效应却没有 batch_id 被拒",
                         lambda: diagnosis_row(**{
                             **base, "ranked": ranked_fixture(("batch_tail_effect",), (0.9,)),
                             "primary_cause": "batch_tail_effect", "confidence": 0.9,
                             "evidence": ev_fixture(batch_ids=())}), (ValueError,))
            expect_raise("primary 为空却给了 confidence 被拒",
                         lambda: diagnosis_row(**{**base, "primary_cause": None,
                                                  "confidence": 0.7}), (ValueError,))
            expect_raise("有 primary 却不给 confidence 被拒",
                         lambda: diagnosis_row(**{**base, "confidence": None}), (ValueError,))

            # ---------------------------------------------------- 事件头与确定性
            inc_head = incident_row(
                incident_id="syn-conc:r:w002", run_id="syn-conc",
                window_start_ns=T0 + int(DISCARD * 1e9) + 2 * SPAN,
                window_end_ns=T0 + int(DISCARD * 1e9) + 3 * SPAN,
                detected_at_ns=T0 + int(DISCARD * 1e9) + 3 * SPAN,
                rule_name="service_queue_wait_p95_high",
                metric="service.queue_wait_ms.p95", comparator=">", threshold=200.0,
                observed_value=600.0, severity="warn",
                event_key="syn-conc|q", evidence={"affected_request_ids": ["syn-conc-02-0000"],
                                                  "n_affected": 1, "truncated": False})
            inc_merged = incident_row(
                incident_id="syn-conc:r:w003", run_id="syn-conc",
                window_start_ns=T0 + int(DISCARD * 1e9) + 3 * SPAN,
                window_end_ns=T0 + int(DISCARD * 1e9) + 4 * SPAN,
                detected_at_ns=T0 + int(DISCARD * 1e9) + 4 * SPAN,
                rule_name="service_queue_wait_p95_high",
                metric="service.queue_wait_ms.p95", comparator=">", threshold=200.0,
                observed_value=600.0, severity="warn", event_key="syn-conc|q",
                merged_into="syn-conc:r:w002",
                evidence={"affected_request_ids": ["syn-conc-03-0000"],
                          "n_affected": 1, "truncated": False})
            store.insert_incidents([inc_head.params(), inc_merged.params()])
            heads = rank.head_incidents(store.conn, "syn-conc")
            check("只诊断事件头（被合并的行不重复诊断）",
                  len(heads) == 1 and str(heads[0]["incident_id"]) == "syn-conc:r:w002",
                  f"{len(heads)} 个头")

            rows1 = rank.diagnose_run(store, "syn-conc", spec)
            rows2 = rank.diagnose_run(store, "syn-conc", spec)
            check("确定性：两次诊断的 (id, ranked, evidence) 逐字相同",
                  [(r.diagnosis_id, r.ranked_json, r.evidence_json) for r in rows1]
                  == [(r.diagnosis_id, r.ranked_json, r.evidence_json) for r in rows2])
            check("diagnosis_id 含 engine_version（改规则不会被静默覆盖）",
                  all(r.diagnosis_id.endswith(rank.ENGINE_VERSION) for r in rows1),
                  rows1[0].diagnosis_id if rows1 else "-")

            store.insert_diagnoses([r.params() for r in rows1])
            expect_raise("同一 incident 重复写诊断撞主键（要显式 --replace）",
                         lambda: store.insert_diagnoses([r.params() for r in rows1]),
                         (Exception,))
            n = store.clear_diagnoses("syn-conc")
            check("clear_diagnoses 能按 run 清干净", n == len(rows1), f"清掉 {n} 条")

    print()
    print(f"共 {_ok + _fail} 项，PASS {_ok}，FAIL {_fail}")
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
