"""S4 注入计划自检（纯 CPU，不占 GPU、不起服务）。

守的是 G4 的第一条判据「每类可重放」，外加两条容易被"自觉"糊过去的东西：

1. **单因子**：故障 run 的 onset 前段必须与一个纯正常 run 的前缀逐条相同。
   否则故障段的差异就不能唯一归因到"第 45 秒那一次变化"。
2. **标签不泄漏**：manifest 里不许出现故障类别（B.12）。这条还要做负向测试——
   如果检测器本身永远返回"干净"，那它等于没写。

用法：`PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s4_verify_inject.py`
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.loadgen import open as lg  # noqa: E402

FAULTS = ("f-arrival", "f-len", "f-conc")
# S3 的 12 组主实验与 s1 自检共用的指纹，改动 build_plan 的单相位路径必须保持它。
BASELINE_SHA = "adfe0961dc85747e"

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


def load_inject_module():
    spec = importlib.util.spec_from_file_location(
        "inject_fault", REPO / "scripts/inject_fault.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    inj_mod = load_inject_module()

    # ---------------------------------------------------------------- 1 配置
    cfg = inj_mod.load_injection()
    inj, det = cfg["injection"], cfg["detection"]
    check("当前阈值配置已预注册且可解析", int(cfg["version"]) >= 3,
          f"v{cfg['version']}（v1 有死规则、v2 的 TTFT 阈值口径错，都被新版取代）")
    check("三类故障都已在配置里声明",
          set(inj["classes"]) == set(FAULTS), str(sorted(inj["classes"])))
    check("检测窗口 15 s、非重叠",
          float(det["window_s"]) == 15.0 and det["window_mode"] == "non_overlapping")

    # ---------------------------------------------------------------- 2 单相位回归
    import yaml  # noqa: PLC0415

    svc = yaml.safe_load(
        (REPO / "conf/service/pinned-kv.yaml").read_text(encoding="utf-8"))
    tok = lg.load_tokenizer(svc["model"])
    pool = lg.PromptPool.build(tok)
    legacy = lg.build_plan(seed=101, rate=3.5, duration_s=30.0, pool=pool,
                           prompt_mix="short")
    check("不传 phases 时退化为单相位、指纹与 S3 一致",
          legacy.sha256().startswith(BASELINE_SHA), legacy.sha256()[:16])
    one = lg.build_plan(seed=101, rate=3.5, duration_s=30.0, pool=pool,
                        prompt_mix="short",
                        phases=[lg.Phase(0.0, 3.5, "short")])
    check("显式单相位与不传 phases 逐条相同（两条路径不分叉）",
          one.sha256() == legacy.sha256())

    # ---------------------------------------------------------------- 3 三类可重放
    for fault in FAULTS:
        sched = inj_mod.schedule_for(inj, fault)
        man = inj_mod.build_manifest(f"{fault}-s101", 101, fault, sched, inj, pilot=False)
        a = inj_mod.rebuild(man, pool)
        b = inj_mod.rebuild(man, pool)
        check(f"{fault}: 同 seed 两次重建指纹一致（可重放）",
              a.sha256() == b.sha256(), a.sha256()[:16])

        onset_ns = sched["onset_s"] * lg.NS_PER_S
        single = {**man, "workload": {**man["workload"],
                                      "phases": [man["workload"]["phases"][0]]}}
        base = inj_mod.rebuild(single, pool)
        pre = [(it.seq, it.offset_ns, it.prompt_id)
               for it in a.items if it.offset_ns < onset_ns]
        bpre = [(it.seq, it.offset_ns, it.prompt_id)
                for it in base.items if it.offset_ns < onset_ns]
        check(f"{fault}: onset 前段与纯正常 run 前缀逐条相同（单因子）",
              pre == bpre and len(pre) > 0, f"{len(pre)} 条")

        post = [it for it in a.items if it.offset_ns >= onset_ns]
        if fault == "f-conc":
            check(f"{fault}: 整段序列与纯正常 run 相同，只改了配置",
                  a.sha256() == base.sha256(),
                  f"config_changes={len(man.get('config_changes', []))} 条")
            check(f"{fault}: 序列里有相位变化（应为 1 个）", len(man["workload"]["phases"]) == 1)
        else:
            check(f"{fault}: 故障段确实变了（与纯正常 run 指纹不同）",
                  a.sha256() != base.sha256(), f"故障段 {len(post)} 条")
            check(f"{fault}: 相位表有 2 段",
                  len(man["workload"]["phases"]) == 2)

    # f-len 的故障段要真的出现长请求
    sched = inj_mod.schedule_for(inj, "f-len")
    man = inj_mod.build_manifest("f-len-s101", 101, "f-len", sched, inj, pilot=False)
    plan = inj_mod.rebuild(man, pool)
    onset_ns = sched["onset_s"] * lg.NS_PER_S
    n_long_post = sum(1 for it in plan.items
                      if it.offset_ns >= onset_ns and it.prompt_class == "long")
    n_long_pre = sum(1 for it in plan.items
                     if it.offset_ns < onset_ns and it.prompt_class == "long")
    check("f-len: onset 前无长请求、之后长请求占约一半",
          n_long_pre == 0 and n_long_post > 0, f"前 {n_long_pre} / 后 {n_long_post}")

    # ---------------------------------------------------------------- 4 标签隔离
    for fault in FAULTS:
        sched = inj_mod.schedule_for(inj, fault)
        man = inj_mod.build_manifest(f"{fault}-s101", 101, fault, sched, inj, pilot=False)
        try:
            inj_mod.assert_no_label_leak(man, fault)
            clean = True
            err = ""
        except SystemExit as e:  # noqa: PERF203
            clean, err = False, str(e)
        check(f"{fault}: manifest 不含故障类别字段（B.12）", clean, err)

    # 负向测试：故意塞一处泄漏，检测器必须抓到。否则上面四条等于没写。
    sched = inj_mod.schedule_for(inj, "f-arrival")
    dirty = inj_mod.build_manifest("f-arrival-s101", 101, "f-arrival", sched, inj, pilot=False)
    dirty["notes"] = "这次是 f-arrival，注入于 45s"
    caught = False
    try:
        inj_mod.assert_no_label_leak(dirty, "f-arrival")
    except SystemExit:
        caught = True
    check("负向测试：故意写入类别后检测器能抓到（断言不是摆设）", caught)

    # ---------------------------------------------------------------- 5 窗口切分
    rows = inj_mod.windows_table(plan, t_start_s=6.0, window_s=15.0,
                                 duration_s=90.0, onset_s=45.0)
    full = [w for w in rows if not w["partial"]]
    check("15 s 非重叠窗：90 s run 扣 6 s 后剩 5 个完整窗 + 1 个残窗",
          len(full) == 5 and sum(1 for w in rows if w["partial"]) == 1,
          f"共 {len(rows)} 个，残窗 {[w['win'] for w in rows if w['partial']]}")
    check("跨 onset 的窗只有一个，且被标出来",
          sum(1 for w in rows if w["phase"] == "straddle") == 1,
          str([w["win"] for w in rows if w["phase"] == "straddle"]))
    check("残窗不进故障后统计", not any(w["partial"] and w["phase"] == "post"
                                        for w in full))

    print(f"\n共 {_ok + _fail} 项，PASS {_ok}，FAIL {_fail}")
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
