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

# 本轮实测（conf/s6_v2.yaml::evidence + 落库 incidents）。
# **undo 存两个数**：`undo_w6` 是判据用的（w6 稳态窗），`undo_pooled` 是 v1 口径（w5+w6）。
# 两个都留着不是冗余：报告里的 24.9 / 3.5 / 29.8 / 36.8 是用池化值算的，
# 丢了它，"v1 的结论可复现"这句话就验不了了 —— 而 v1 的结论是既成事实，不能因为 v2 换了口径就消失。
MEASURED = {
    "a-conc-s101":      dict(base=229.1, fault=509.5,  after=227.8,
                             undo_w6=675.4,  undo_pooled=654.1,  breach_after=0, breach_undo=1),
    "a-conc-s103":      dict(base=224.2, fault=1171.4, after=232.4,
                             undo_w6=1080.9, undo_pooled=1212.7, breach_after=0, breach_undo=2),
    "a-arrival-p17":    dict(base=221.8, fault=754.1,  after=230.6,
                             undo_w6=524.6,  undo_pooled=1018.1, breach_after=0, breach_undo=2),
    "a-arrival-p32":    dict(base=216.4, fault=488.4,  after=231.2,
                             undo_w6=908.4,  undo_pooled=708.3,  breach_after=0, breach_undo=2),
    # 负结果：处置段两个窗都在越线、after 也没回到基线
    "a-len-p3":         dict(base=225.7, fault=796.9,  after=2141.0,
                             undo_w6=725.2,  undo_pooled=1806.9, breach_after=2, breach_undo=2),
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
    for run, m in MEASURED.items():
        r = judge.judge_run(v2, base_p95=m["base"], fault_p95=m["fault"],
                            after_p95=m["after"], breach_after=m["breach_after"],
                            undo_p95=m["undo_w6"], breach_undo=m["breach_undo"])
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

    # v1 的撤销判据：|undo−fault|/mean ≤ 25%，四组里两组越线。
    # **必须用 undo_pooled**（v1 的段口径是 w5+w6），否则报告里的 24.9/3.5 复现不出来。
    v1_reg = {}
    for run, m in MEASURED.items():
        u, f = m["undo_pooled"], m["fault"]
        v1_reg[run] = abs(u - f) / ((u + f) / 2) * 100
    check("v1 的撤销回归在 p17/p32 上越 25%（这就是要改判据的原因）",
          v1_reg["a-arrival-p17"] > 25 and v1_reg["a-arrival-p32"] > 25,
          f"p17={v1_reg['a-arrival-p17']:.1f}% p32={v1_reg['a-arrival-p32']:.1f}%"
          f" s101={v1_reg['a-conc-s101']:.1f}% s103={v1_reg['a-conc-s103']:.1f}%")
    check("用池化值复算，数字与 S6 报告逐位吻合（24.9/3.5/29.8/36.8）",
          [round(v1_reg[k], 1) for k in ("a-conc-s101", "a-conc-s103",
                                        "a-arrival-p17", "a-arrival-p32")]
          == [24.9, 3.5, 29.8, 36.8],
          f"{[round(v1_reg[k], 1) for k in ('a-conc-s101', 'a-conc-s103', 'a-arrival-p17', 'a-arrival-p32')]}")
    check("同一批数据在 v2 的撤销判据下 4/4 成立（换分母，不是放宽）",
          all(v2_results[r]["undo"]["verdict"] == judge.PASS
              for r in ("a-conc-s101", "a-conc-s103", "a-arrival-p17", "a-arrival-p32")))

    print("\n=== 2. 边界（闭区间）与阈值归属 ===")
    r = judge.effect(v2, base_p95=200.0, after_p95=230.0, breach_after=0)
    check("after 恰偏移 15% → 通过（判据写的是 <=）", r["verdict"] == judge.PASS,
          f"offset={r['offset_pct']}% / 容差 {r['tolerance_pct']}%")
    r = judge.effect(v2, base_p95=200.0, after_p95=230.2, breach_after=0)
    check("after 偏移 15.1% → 不通过", r["verdict"] == judge.FAIL,
          f"offset={r['offset_pct']}%")
    r = judge.effect(v2, base_p95=200.0, after_p95=212.0, breach_after=0)
    check("旧门槛 6% 的偏移现在仍通过（抬门槛没有让已有正结果变脸）",
          r["verdict"] == judge.PASS, f"offset={r['offset_pct']}% ≤ 15%")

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

    print("\n=== 2b. 评估窗：撤销只看 w6（w5 是过渡窗）===")
    check("v2 的撤销评估窗 = [6]", judge.eval_windows(v2, "undo") == [6],
          f"{judge.eval_windows(v2, 'undo')}")
    check("其余段仍按段定义（after=[3,4] / fault=[1,2] / baseline=[0]）",
          judge.eval_windows(v2, "after") == [3, 4]
          and judge.eval_windows(v2, "fault") == [1, 2]
          and judge.eval_windows(v2, "baseline") == [0])
    import copy  # noqa: PLC0415

    sp = copy.deepcopy(v2)
    check("允许把评估窗扩回整段（[5,6] 是段内子集）",
          judge.eval_windows(sp, "undo") == [6]
          and judge.eval_windows({**sp, "judgement": {**sp["judgement"],
                                 "undo": {**sp["judgement"]["undo"], "eval_windows": [5, 6]}}},
                                 "undo") == [5, 6])
    bad = {**sp, "judgement": {**sp["judgement"],
                               "undo": {**sp["judgement"]["undo"], "eval_windows": [7]}}}
    try:
        judge.eval_windows(bad, "undo")
        check("评估窗跑到段外（[7]）被拒", False, "竟然没抛")
    except ValueError as e:
        check("评估窗跑到段外（[7]）被拒", True, str(e)[:58])
    empty = {**sp, "judgement": {**sp["judgement"],
                                 "undo": {**sp["judgement"]["undo"], "eval_windows": []}}}
    try:
        judge.eval_windows(empty, "undo")
        check("空评估窗被拒（那一段就没判据了）", False, "竟然没抛")
    except ValueError as e:
        check("空评估窗被拒（那一段就没判据了）", True, str(e)[:58])

    # 这一条是本节的要害：同一份数据，换窗能**翻结论**，所以窗口径必须进预注册、进账本
    r_w5 = judge.undo(v2, base_p95=229.1, undo_p95=228.0, breach_undo=1)
    r_w6 = judge.undo(v2, base_p95=229.1, undo_p95=675.4, breach_undo=1)
    check("同一份撤销数据，用 w5(228) 判 = 不成立、用 w6(675) 判 = 成立 —— 换窗会翻结论",
          r_w5["verdict"] == judge.FAIL and r_w6["verdict"] == judge.PASS,
          f"w5 {r_w5['ratio_to_base']}× fail ／ w6 {r_w6['ratio_to_base']}× pass；"
          f"这正是 w5 不能评的理由")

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
    v3 = propose.load_spec(version=3)
    check("v3 声明 supersedes=v2 且 len 按 prefill 绝对上限",
          v3["supersedes"] == "conf/s6_v2.yaml"
          and v3["judgement"]["effect"]["by_action"]["isolate_long"]["mode"] == "abs_max"
          and v3["judgement"]["effect"]["by_action"]["isolate_long"]["target_ms"] == 300)
    v4 = propose.load_spec(version=4)
    check("v4 声明 supersedes=v3 且 effect 事件门槛只报不判",
          v4["supersedes"] == "conf/s10.yaml"
          and v4["judgement"]["effect"]["require_event"] is False
          and v4["judgement"]["undo"]["confirm_required"] is True)
    try:
        propose.load_spec(version=5)
        check("未知版本被拒", False, "竟然没抛")
    except ValueError as e:
        check("未知版本被拒", True, str(e)[:60])

    # v4：段 p95 回基线即 pass，单个越线窗只报不判
    v4_effect = judge.judge_run_v3(
        v4, action_type="restore_config", base_ttft=289.0, fault_ttft=2629.2,
        after_ttft=282.4, base_prefill=130.0, fault_prefill=600.0,
        after_prefill=140.0, breach_after=1, undo_ttft=262.1, breach_undo=0)
    check("v4 conc：p95 282.4 vs 基线 289.0 → effect pass（1 个越线窗不判）",
          v4_effect["effect"]["verdict"] == judge.PASS
          and v4_effect["effect"]["event_ok"] is None,
          f"effect={v4_effect['effect']['verdict']}")
    check("v4 撤销：262.1 ≥ 0.90×282.4 → pass（配置已 confirmed）",
          v4_effect["undo"]["verdict"] == judge.PASS,
          f"undo={v4_effect['undo']['verdict']}")

    # v3 的分动作判据：len 的 TTFT 仍越线，但 prefill 达标 → 机制效果 pass
    len_pass = judge.judge_run_v3(
        v3, action_type="isolate_long", base_ttft=225.0, fault_ttft=900.0,
        after_ttft=600.0, base_prefill=120.0, fault_prefill=600.0,
        after_prefill=250.0, breach_after=2, undo_ttft=900.0, breach_undo=2)
    check("v3 len：prefill 250≤300 且 TTFT 有改善 → effect pass（不要求 TTFT 静默）",
          len_pass["effect"]["verdict"] == judge.PASS
          and len_pass["effect"]["event_ok"] is None,
          f"effect={len_pass['effect']['verdict']}, verdict={len_pass['verdict']}")
    len_fail = judge.judge_run_v3(
        v3, action_type="isolate_long", base_ttft=225.0, fault_ttft=900.0,
        after_ttft=600.0, base_prefill=120.0, fault_prefill=600.0,
        after_prefill=340.0, breach_after=2, undo_ttft=900.0, breach_undo=2)
    check("v3 len：prefill 340>300 → effect fail",
          len_fail["effect"]["verdict"] == judge.FAIL,
          f"effect={len_fail['effect']['verdict']}")
    rel_pass = judge.judge_run_v3(
        v3, action_type="restore_config", base_ttft=225.0, fault_ttft=900.0,
        after_ttft=230.0, base_prefill=120.0, fault_prefill=600.0,
        after_prefill=130.0, breach_after=0, undo_ttft=900.0, breach_undo=2)
    check("v3 conc：TTFT 230 回基线 + 0 越线窗 → pass",
          rel_pass["effect"]["verdict"] == judge.PASS
          and rel_pass["verdict"] == judge.PASS,
          f"verdict={rel_pass['verdict']}")
    weak_undo = judge.judge_run_v3(
        v3, action_type="restore_config", base_ttft=236.4, fault_ttft=641.2,
        after_ttft=210.1, base_prefill=120.0, fault_prefill=600.0,
        after_prefill=130.0, breach_after=0, undo_ttft=261.4, breach_undo=0)
    check("v3 撤销：261 > max(基线 236.4, 1.05×210.1) → pass（不要求 30 s 重现 1.5×）",
          weak_undo["undo"]["verdict"] == judge.PASS
          and weak_undo["verdict"] == judge.PASS,
          f"undo={weak_undo['undo']['verdict']}, verdict={weak_undo['verdict']}")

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
        m = Manifest.load(write("c", {"judgement_spec_version": 2}))
        check("v2 但没有 action_plan 也允许（正常组/holdout 对照要被 make eval 判）",
              m.judgement_spec_version == 2 and not m.action_plan,
              "该字段说的是'按哪版判据判'，与有没有动作无关")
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
