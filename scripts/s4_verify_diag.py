"""S4 规则诊断自检（纯 CPU，不占 GPU，不碰真实观测库）。

守四件事：
  1. 阈值只从**预注册**文件来（B.10），未标 preregistered 的配置直接拒绝
  2. 窗口切分与残窗规则（15 s 非重叠、末窗不评）
  3. 契约校验真的会挡坏行（缺 request_id、检测早于窗末、非法比较符）
  4. 端到端：合成库 → 诊断 → 落库 → 证据逐条 join 回 requests；事件合并成链

第 4 条用**临时库**造数据，不依赖 artifacts/obs/p1.db 是否存在——
一条自检要求"先跑过实验才能过"，等于没写。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import rules as dg  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import incident_row, request_row  # noqa: E402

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
        check(name, True, f"{type(e).__name__}: {str(e)[:80]}")
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了非预期异常 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


# ============================================================================
# 合成 run：4 个整窗，前 2 窗正常、后 2 窗劣化
# ============================================================================

T0 = 10**15            # 任意非零的单调钟原点
DUR = 60.0             # 4 个 15 s 整窗
PER_WIN = 25


def insert_run(store: obsdb.ObsDB, run_id: str) -> None:
    store.start_run(obsdb.RunSpec(
        run_id=run_id, policy="fcfs", arrival_rate_rps=2.67, seed=101,
        prompt_mix="short", duration_s=DUR, manifest_path="conf/runs/x.yaml",
        manifest_sha256="0" * 64, config_sha256="0" * 64, git_commit="0" * 40,
        git_dirty=0, model="m", model_revision="r", engine_version="e",
        dtype="bfloat16", discard_start_s=0.0,
    ))
    store.set_load_t0(run_id, T0)


def make_rows(run_id: str, *, bad_from_win: int) -> tuple[list, dict]:
    """造请求行。窗口 i 的 ttft = 100 ms（i < bad_from_win）或 400 ms。

    另外在窗 1 塞 3 条 client_overflow：它们必须**不进 error_rate 分母**（B.9），
    所以窗 1 的 error_rate 应该仍然是 0，而不是 3/28。
    """
    rows = []
    expected = {"ttft_bad_windows": [], "win1_submitted": 0}
    span = 15 * 10**9
    for w in range(4):
        ttft_ms = 400 if w >= bad_from_win else 100
        for k in range(PER_WIN):
            seq = w * PER_WIN + k
            planned = T0 + w * span + int(k * (span / PER_WIN))
            arrived = planned + 1_000_000                     # +1 ms
            enq = arrived + 1_000_000
            pstart = enq + int(5 * 1e6)                       # queue_wait 5 ms
            first = pstart + int(ttft_ms * 1e6)
            finish = first + int(50 * 1e6)
            rows.append(request_row(
                run_id=run_id, request_id=f"{run_id}-{seq:05d}", prompt_class="short",
                max_tokens=64, planned_ns=planned, sent_ns=planned + 500_000,
                done={"arrived_ns": arrived, "enqueued_ns": enq,
                      "processing_start_ns": pstart, "first_token_ns": first,
                      "finish_ns": finish, "prompt_tokens": 202, "output_tokens": 64,
                      "tokenize_ms": 0.2, "finish_reason": "length"},
                status="success").params())
            if w == 1:
                expected["win1_submitted"] += 1
        if w >= bad_from_win:
            expected["ttft_bad_windows"].append(w)

    # 窗 1 的 3 条 client_overflow：不计提交、不进分母
    for k in range(3):
        planned = T0 + span + int((k + 1) * 1e8)
        rows.append(request_row(
            run_id=run_id, request_id=f"{run_id}-ovf-{k}", prompt_class="short",
            max_tokens=64, planned_ns=planned, sent_ns=planned, status="client_overflow",
            error="in-flight 上限已达").params())
    return rows, expected


def main() -> int:
    # ---------------------------------------------------------------- 1 阈值来源
    rules, det = dg.load_rules()
    check("从 conf/slo_v3.yaml 读到 3 条规则", len(rules) == 3,
          ", ".join(f"{r.name}{r.comparator}{r.threshold:g}" for r in rules))
    check("检测口径：15 s 非重叠、最少样本 20",
          float(det["window_s"]) == 15 and det["window_mode"] == "non_overlapping"
          and int(det["min_samples_per_window"]) == 20)
    check("engine 死规则不在当前版本里",
          all("engine." not in r.metric for r in rules),
          "v1 的 engine.queue_wait_ms.p95>50 已被服务侧规则取代")
    ttft = next(r for r in rules if r.metric == "short.ttft_ms.p95")
    check("TTFT 告警阈值 350 与 SLO 250 解耦（窗级 vs 整段口径）",
          ttft.threshold == 350.0,
          "v2 的 250 是整段 p95 阈值，用在 15 s 窗上会在故障前误报（4/4 pilot）")

    with tempfile.TemporaryDirectory() as td:
        bad = Path(td) / "slo_nopre.yaml"
        bad.write_text("version: 9\nalerts: []\n", encoding="utf-8")
        expect_raise("未标 preregistered 的配置被拒绝", lambda: dg.load_rules(bad),
                     (ValueError,))

    # ---------------------------------------------------------------- 2 窗口
    wins = dg.build_windows(T0, 0.0, 90.0, 15.0)
    full = [w for w in wins if not w.partial]
    part = [w for w in wins if w.partial]
    check("90 s / discard 0 / 15 s → 6 个窗，末窗 15 s 整窗",
          len(wins) == 6 and not part, f"{len(wins)} 个，残窗 {len(part)}")
    wins = dg.build_windows(T0, 6.0, 90.0, 15.0)
    full = [w for w in wins if not w.partial]
    part = [w for w in wins if w.partial]
    check("90 s / discard 6 → 5 整窗 + 1 残窗(9 s)",
          len(full) == 5 and len(part) == 1 and abs(part[0].length_s - 9.0) < 1e-6,
          f"整窗 {len(full)}、残窗长 {part[0].length_s:.1f}s")
    check("窗口首尾相接、无缝隙无重叠",
          all(wins[i].end_ns == wins[i + 1].start_ns for i in range(len(wins) - 1)))
    check("第一窗从稳态窗起点起算（= t0 + discard）",
          wins[0].start_ns == T0 + 6 * 10**9)

    # ---------------------------------------------------------------- 3 契约校验
    base = dict(incident_id="x", run_id="r", window_start_ns=0, window_end_ns=10,
                detected_at_ns=10, rule_name="n", metric="m", comparator=">",
                threshold=1.0, observed_value=2.0, severity="warn",
                evidence={"affected_request_ids": ["a"], "window_index": 0})
    check("合法的 incident 行能构造", incident_row(**base).params()[0] == "x")
    expect_raise("缺 affected_request_ids 被拒（C 红线）",
                 lambda: incident_row(**{**base, "evidence": {}}), (ValueError,))
    expect_raise("affected_request_ids 为空被拒",
                 lambda: incident_row(**{**base, "evidence": {"affected_request_ids": []}}),
                 (ValueError,))
    expect_raise("detected_at 早于窗末被拒（检测器读未来）",
                 lambda: incident_row(**{**base, "detected_at_ns": 5}), (ValueError,))
    expect_raise("窗口倒挂被拒",
                 lambda: incident_row(**{**base, "window_start_ns": 20}), (ValueError,))
    expect_raise("非法比较符被拒",
                 lambda: incident_row(**{**base, "comparator": "=="}), (ValueError,))
    expect_raise("非法 severity 被拒",
                 lambda: incident_row(**{**base, "severity": "fatal"}), (ValueError,))
    expect_raise("标了 truncated 但 n_affected 不大于列出的条数被拒",
                 lambda: incident_row(**{**base, "evidence": {
                     "affected_request_ids": [str(i) for i in range(200)],
                     "truncated": True, "n_affected": 200}}), (ValueError,))

    # ---------------------------------------------------------------- 4 合并语义
    def mk(iid: str, w0: int, w1: int, key: str = "k") -> object:
        return incident_row(**{**base, "incident_id": iid, "event_key": key,
                               "window_start_ns": w0, "window_end_ns": w1,
                               "detected_at_ns": w1,
                               "evidence": {**base["evidence"],
                                            "window_index": w0 // 10}})

    merged = dg.merge_events([mk("a", 0, 10), mk("b", 10, 20), mk("c", 30, 40)])
    by_id = {r.incident_id: r for r in merged}
    check("相邻窗口合并：第 2 条指向首条",
          by_id["b"].merged_into == "a", f"b.merged_into={by_id['b'].merged_into}")
    check("断档后的窗口另起一个事件（c 不并进 a）",
          by_id["c"].merged_into is None)
    check("首条自己不带 merged_into", by_id["a"].merged_into is None)
    check("合并后仍保留每窗证据（不丢行）", len(merged) == 3)
    ev_b = json.loads(by_id["b"].evidence_json)
    check("被合并的行留了原始窗口号", ev_b.get("merged_from_window") == 1,
          f"merged_from_window={ev_b.get('merged_from_window')}")

    # ---------------------------------------------------------------- 5 端到端
    with tempfile.TemporaryDirectory() as td:
        dbp = Path(td) / "t.db"
        store = obsdb.ObsDB(dbp)
        try:
            rid = "t-s4-normal"
            insert_run(store, rid)
            rows, exp = make_rows(rid, bad_from_win=99)      # 全程正常
            store.insert_requests(rows)
            reps, inc = dg.evaluate_run(store, rid, rules, det)
            check("正常 run：4 整窗、零告警", len(reps) == 4 and not inc,
                  f"{len(reps)} 窗 / {len(inc)} 告警")

            rid2 = "t-s4-degraded"
            insert_run(store, rid2)
            rows2, exp2 = make_rows(rid2, bad_from_win=2)    # 后 2 窗劣化
            store.insert_requests(rows2)
            reps2, inc2 = dg.evaluate_run(store, rid2, rules, det)
            check("劣化 run：后 2 窗越线、合并成 1 个事件",
                  len(inc2) == 2 and sum(1 for r in inc2 if r.merged_into) == 1,
                  f"{len(inc2)} 条告警 / 1 个事件头")

            # 窗 1 的 3 条 client_overflow 不许进分母
            w1 = reps2[1]
            err = w1.metrics["error_rate_high"]
            check("client_overflow 不进 error_rate 分母（B.9）",
                  err["value"] == 0.0 and err["n"] == exp2["win1_submitted"],
                  f"error_rate={err['value']}, n={err['n']}（应为 {exp2['win1_submitted']}）")

            n = store.insert_incidents([i.params() for i in inc2])
            check("告警落库", n == 2)
            chk = dg.verify_evidence_joinable(store.conn, rid2)
            check("evidence 里每个 request_id 都能 join 回 requests",
                  chk["missing"] == 0 and chk["request_ids"] > 0,
                  f"{chk['request_ids']} 个 id，缺 {chk['missing']}")

            # 重复写入应撞主键（不是静默覆盖）
            expect_raise("同一 run 重复写告警撞主键（要显式 --replace）",
                         lambda: store.insert_incidents([i.params() for i in inc2]),
                         (Exception,))

            # 反例：把一条 evidence 改成不存在的 request_id，校验必须报出来
            store.conn.execute(
                "UPDATE incidents SET evidence_json=? WHERE incident_id=?",
                (json.dumps({"affected_request_ids": ["no-such-request"]}),
                 inc2[0].incident_id))
            store.conn.commit()
            chk2 = dg.verify_evidence_joinable(store.conn, rid2)
            check("负向测试：伪造的 request_id 会被校验抓到",
                  chk2["missing"] == 1, f"missing={chk2['missing']}")

            n = store.clear_incidents(rid2)
            check("--replace 用的清空接口可用", n == 2, f"删了 {n} 条")
        finally:
            store.close()

    print(f"\n共 {_ok + _fail} 项，PASS {_ok}，FAIL {_fail}")
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
