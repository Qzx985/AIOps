"""S6 判据 v2 自检（纯 CPU，无观测库依赖 —— 判据是纯函数，就应该能不连库验）。

守四件事：

  1. **四个实测 run 在 v2 下全部成立**，且在 v1 下有两个不成立 ——
     这不是"v2 更宽松"，是"v1 的分母不稳"。用例把两套数字都钉住。
  2. **"判不了"不等于"不通过"**：事件数据缺失时必须是 not_measured，
     不许坍缩成 fail（v1 把 arrival 五组的空 incidents 表读成了这个错）。
  3. **故障不成立时不许判效果**：否则"没坏过"会被写成"治好了"。
  4. 版本接线：`load_spec(1)` / `load_spec(2)` 都要能拿到，且 v1 文件没被动过；
     manifest 里 `judgement_spec_version: 2` 但没有 action_plan 必须被拒。

所有数字来自 `conf/s6_v2.yaml::evidence`（本轮从库里重算、与 S6 报告逐位吻合）。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import judge, propose  # noqa: E402
from p1.run import Manifest  # noqa: E402

_ok = 0
_fail = 0

# 本轮实测（conf/s6_v2.yaml::evidence.segments_p95_ms + 落库 incidents）
# 后两个数是**越线窗数**（段内有告警行的不同窗口数），不是事件头数。
MEASURED = {
    #                     base    fault    after    undo    after越线窗 undo越线窗
    "a-conc-s101":      (229.1,  509.5,   227.8,   654.1,  0,        1),
    "a-conc-s103":      (224.2, 1171.4,   232.4,  1212.7,  0,        2),
    "a-arrival-p17":    (221.8,  754.1,   230.6,  1018.1,  0,        2),
    "a-arrival-p32":    (216.4,  488.4,   231.2,   708.3,  0,        2),
    # 负结果：处置段两个窗都在越线、after 也没回到基线
    "a-len-p3":         (225.7,  796.9,  2141.0,  1806.9,  2,        2),
}


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok, _fail
    if cond:
        _ok += 1
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        _fail += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    v2 = propose.load_spec(version=2)

    print("=== 1. 实测四组在 v2 下成立、在 v1 的撤销判据下两组不成立 ===")
    v2_results = {}
    for run, (b, f, a, u, ic_a, ic_u) in MEASURED.items():
        r = judge.judge_run(v2, base_p95=b, fault_p95=f, after_p95=a, breach_after=ic_a,
                            undo_p95=u, breach_undo=ic_u)
        v2_results[run] = r
    for run in ("a-conc-s101", "a-conc-s103", "a-arrival-p17", "a-arrival-p32"):
        r = v2_results[run]
        check(f"{run} 在 v2 下整体成立", r["verdict"] == judge.PASS,
              f"verdict={r['verdict']} 效果={r['effect']['verdict']} "
              f"撤销={r['undo']['verdict']} after偏移={r['effect']['offset_pct']}%")
        check(f"{run} 撤销倍数 ≥1.5× 基线",
              r["undo"]["ratio_to_base"] >= 1.5, f"{r['undo']['ratio_to_base']}×")

    r = v2_results["a-len-p3"]
    check("a-len-p3（负结果）在 v2 下不通过，且失败点在**效果**不在撤销",
          r["verdict"] == judge.FAIL and r["effect"]["verdict"] == judge.FAIL
          and r["undo"]["verdict"] == judge.PASS,
          f"效果={r['effect']['verdict']}（{r['effect'].get('reason')}）"
          f" 撤销={r['undo']['verdict']}")

    # v1 的撤销判据：|undo−fault|/mean ≤ 25%，四组里两组越线
    v1_reg = {}
    for run, (b, f, a, u, _ia, _iu) in MEASURED.items():
        v1_reg[run] = abs(u - f) / ((u + f) / 2) * 100
    check("v1 的撤销回归在 p17/p32 上越 25%（这就是要改判据的原因）",
          v1_reg["a-arrival-p17"] > 25 and v1_reg["a-arrival-p32"] > 25,
          f"p17={v1_reg['a-arrival-p17']:.1f}% p32={v1_reg['a-arrival-p32']:.1f}%"
          f" s101={v1_reg['a-conc-s101']:.1f}% s103={v1_reg['a-conc-s103']:.1f}%")
    check("同一批数据在 v2 的撤销判据下 4/4 成立（换分母，不是放宽）",
          all(v2_results[r]["undo"]["verdict"] == judge.PASS
              for r in ("a-conc-s101", "a-conc-s103", "a-arrival-p17", "a-arrival-p32")))

    print("\n=== 2. 边界（闭区间）与阈值归属 ===")
    r = judge.effect(v2, base_p95=200.0, after_p95=220.0, breach_after=0)
    check("after 恰偏移 10% → 通过（判据写的是 <=）", r["verdict"] == judge.PASS,
          f"offset={r['offset_pct']}%")
    r = judge.effect(v2, base_p95=200.0, after_p95=220.2, breach_after=0)
    check("after 偏移 10.1% → 不通过", r["verdict"] == judge.FAIL,
          f"offset={r['offset_pct']}%")

    r = judge.fault_valid(v2, base_p95=200.0, fault_p95=350.0)
    check("fault 恰 350 → 故障成立（绝对线在起作用）",
          r["verdict"] == judge.PASS and r["governing"] == "abs_floor",
          f"因 {r['governing']}，门槛 {r['threshold_ms']}")
    r = judge.fault_valid(v2, base_p95=300.0, fault_p95=400.0)
    check("基座 300 ms 时相对线接管（400 < 1.5×300）→ 故障不成立",
          r["verdict"] == judge.FAIL and r["governing"] == "rel_floor",
          f"门槛 {r['threshold_ms']} ms，实测 {r['p95_fault_ms']} ms")

    r = judge.undo(v2, base_p95=200.0, undo_p95=300.0, breach_undo=1)
    check("撤销恰 1.5× 基线 → 成立", r["verdict"] == judge.PASS, f"{r['ratio_to_base']}×")
    r = judge.undo(v2, base_p95=200.0, undo_p95=299.0, breach_undo=1)
    check("撤销 1.495× → 不成立", r["verdict"] == judge.FAIL, f"{r['ratio_to_base']}×")

    print("\n=== 3. 「判不了」不许坍缩成「不通过」 ===")
    r = judge.effect(v2, base_p95=200.0, after_p95=210.0, breach_after=None)
    check("处置段事件数缺失（未诊断）→ not_measured，不是 fail",
          r["verdict"] == judge.NOT_MEASURED and r.get("event_ok") is None,
          r.get("reason", ""))
    r = judge.undo(v2, base_p95=200.0, undo_p95=600.0, breach_undo=None)
    check("撤销段事件数缺失 → not_measured（即使 P95 已达标）",
          r["verdict"] == judge.NOT_MEASURED, r.get("reason", ""))
    r = judge.effect(v2, base_p95=0.0, after_p95=210.0, breach_after=0)
    check("基线为 0 → not_measured（不做除零）", r["verdict"] == judge.NOT_MEASURED)

    print("\n=== 3b. 事件判据必须数「越线窗」，不能数「事件头」===")
    # 这一节是踩出来的：第一版用事件头数（merged_into IS NULL）判"处置段静默"，
    # 而 S4 的事件合并会把相邻窗并进同一条 event_key 链 —— a-len-p3 的处置段
    # 实测 2201/1349 ms（两个窗都在越线），事件头数却是 0，因为告警被并进了 w01。
    r = judge.effect(v2, base_p95=225.7, after_p95=225.7, breach_after=0)
    check("（反例）若按事件头数 0 来判 —— 一个实际在越线的处置段会被判成「静默」",
          r["verdict"] == judge.PASS,
          "a-len-p3 的处置段事件头数确实是 0；这就是不能数头的原因")
    r = judge.effect(v2, base_p95=225.7, after_p95=225.7, breach_after=2)
    check("同一段改按越线窗数 2 来判 → 拦下（同一份数据，两个结论相反）",
          r["verdict"] == judge.FAIL and r["event_ok"] is False, r.get("reason", ""))
    r = judge.effect(v2, base_p95=200.0, after_p95=205.0, breach_after=1)
    check("P95 已达标但处置段有 1 个越线窗 → 仍不通过（事件判据独立起作用）",
          r["verdict"] == judge.FAIL and r["p95_ok"] is True, r.get("reason", ""))
    r = judge.undo(v2, base_p95=200.0, undo_p95=400.0, breach_undo=0)
    check("撤销段 P95 已回到 2× 基线但没有越线窗 → 不通过（故障没重现）",
          r["verdict"] == judge.FAIL and r["p95_ok"] is True, r.get("reason", ""))

    print("\n=== 4. 故障不成立时不判效果（不许把「没坏过」写成「治好了」）===")
    r = judge.judge_run(v2, base_p95=222.0, fault_p95=240.0, after_p95=225.0,
                        breach_after=0, undo_p95=230.0, breach_undo=0)
    check("故障未成立 → fail_mode=no_fault，效果与撤销都记 not_measured",
          r["verdict"] == judge.NOT_MEASURED and r["fail_mode"] == "no_fault"
          and r["effect"]["verdict"] == judge.NOT_MEASURED
          and r["undo"]["verdict"] == judge.NOT_MEASURED,
          r.get("reason", ""))

    print("\n=== 5. 可复现性：比绝对值，不比相对故障段 ===")
    r = judge.reproducibility(v2, v2_results["a-conc-s101"], v2_results["a-conc-s103"])
    check("conc 两 seed（227.8 vs 232.4）→ 可复现",
          r["verdict"] == judge.PASS, f"after 相对差 {r['diff_pct']}%")
    r2 = judge.judge_run(v2, base_p95=229.1, fault_p95=509.5, after_p95=300.0, breach_after=0)
    r = judge.reproducibility(v2, v2_results["a-conc-s101"], r2)
    check("换成 after=300 的一侧 → 不可复现（绝对值差超过 10%）",
          r["verdict"] == judge.FAIL, f"after 相对差 {r['diff_pct']}%")

    # 反证：effect 的判定**不看** fault 的绝对值，只看 base/after/事件
    x = judge.effect(v2, base_p95=229.1, after_p95=227.8, breach_after=0)
    check("effect 判定与故障段大小无关（v1 的分母已退场）",
          x["verdict"] == judge.PASS and "p95_fault" not in x,
          "把 fault 从 509 换成 5000，effect 的结论不变")

    print("\n=== 6. 版本接线 ===")
    v1 = propose.load_spec(version=1)
    check("v1 仍是 conf/s6.yaml 且判据未改（effect_min_pct=15、undo 容差 25）",
          v1["version"] == 1
          and v1["judgement"]["effect"]["effect_min_pct"] == 15
          and v1["judgement"]["undo"]["tolerance_pct"] == 25)
    check("v2 声明 supersedes=v1 且 applies_to=new_runs_only",
          v2["supersedes"] == "conf/s6.yaml" and v2["applies_to"] == "new_runs_only")
    # 断言查结构，不查全文子串：v2 里专门有一段 `second_was_wrong` 引用旧措辞来解释
    # 它为什么错，全文搜"不再新发"会命中那段注释（第一次就踩了）。
    und = v2["judgement"]["undo"]
    check("v2 删除 v1 那条自相矛盾的 second（撤销后不再新发 incident）",
          "second" not in und
          and "second_was_wrong" in und            # 保留"为什么删"的记录
          and ">= 1" in str(und["event_criterion"]),
          f"v2 的 undo.event_criterion = {und['event_criterion']}")
    try:
        propose.load_spec(version=3)
        check("未知版本被拒", False, "竟然没抛")
    except ValueError as e:
        check("未知版本被拒", True, str(e)[:60])

    print("\n=== 7. manifest 的判据版本字段 ===")
    import tempfile  # noqa: PLC0415

    base = {
        "run_id": "x", "policy": "fcfs", "seed": 101,
        "workload": {"prompt_mix": "short", "arrival_rate_rps": 1.0,
                     "duration_s": 30, "max_tokens": 8, "max_in_flight": 8},
    }
    with tempfile.TemporaryDirectory() as td:
        def write(name: str, extra: dict) -> Path:
            import yaml  # noqa: PLC0415

            p = Path(td) / f"{name}.yaml"
            p.write_text(yaml.safe_dump({**base, **extra}, allow_unicode=True),
                         encoding="utf-8")
            return p

        m = Manifest.load(write("a", {}))
        check("缺省 = v1（历史 34 份 manifest 逐字不变）",
              m.judgement_spec_version == 1, f"{m.judgement_spec_version}")
        m = Manifest.load(write("b", {"judgement_spec_version": 2,
                                      "action_plan": [{"at_s": 51, "action_id": "x|apply"}]}))
        check("显式 v2 被读进 Manifest", m.judgement_spec_version == 2)
        try:
            Manifest.load(write("c", {"judgement_spec_version": 2}))
            check("v2 但没有 action_plan 必须被拒", False, "竟然没抛")
        except ValueError as e:
            check("v2 但没有 action_plan 必须被拒", True, str(e)[:70])
        try:
            Manifest.load(write("d", {"judgement_spec_version": 9}))
            check("非法版本号被拒", False, "竟然没抛")
        except ValueError as e:
            check("非法版本号被拒", True, str(e)[:70])

    print()
    print(f"共 {_ok + _fail} 项，PASS {_ok}，FAIL {_fail}")
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
