"""S4 故障注入计划生成器 —— 第一步只做"重建"，不执行注入。

用法（默认就是 dry-run：不写文件、不碰 GPU、不起服务）：

    python scripts/inject_fault.py --fault f-arrival --seed 101
    python scripts/inject_fault.py --fault f-len     --seed 102 --write
    python scripts/inject_fault.py --fault f-conc    --seed 101 --run-id s4-pilot-f-conc-s101 --write

## 为什么这个脚本生成的是"中性调度"而不是"故障"

G4 要求"每类可重放"，而 AGENT.md B.12 要求根因/注入时刻/类别只存在 `eval/ground_truth/`，
只有 `eval/` 下程序能读；`src/p1/diag/` 与 `src/p1/agent/` 里不许出现真值字段名。

`make run` 走的是 `src/p1/run.py`，它不在 `eval/` 下。所以 manifest 里**不能**写
`fault: f-arrival` 或 `fault_onset_s`——那等于把类别与注入时刻交给一个非 eval 程序读。

本脚本因此把一次故障拆成两半：

| 写在哪 | 内容 | 谁能读 |
|---|---|---|
| `conf/runs/<run_id>.yaml` | `workload.phases`（第 45 秒换率/换混合比）、`config_changes`（第 45 秒改并发上限） | 任何程序。**这是一次普通调度变更**，真实运维里本来就看得见（`config_changes` 表就是为它建的） |
| `eval/ground_truth/<run_id>.json` | "第 45 秒那次变更属于 f-arrival 类故障" | 只有 `eval/` 下程序 |

这样诊断侧永远拿不到"这是故障、是什么故障"，只能看到"45 秒时负载/配置变过一次"——
与真 SRE 的信息条件一致。S5 的误诊案例才有可能是真的。

## 三类故障各自改什么

| 类 | 维度 | manifest 里的落点 |
|---|---|---|
| `f-arrival` | 到达率 | `workload.phases[1].arrival_rate_rps` |
| `f-len` | 输入长度 | `workload.phases[1].prompt_mix` → mixed |
| `f-conc` | 并发上限 | `config_changes[0]`，改组批器 `max_num_seqs`（D-25） |

基座、onset、强度全部从 `conf/slo_v2.yaml::injection` 读，脚本里不写死任何数——
阈值与强度是预注册物证，改了要出 slo_v3（B.10）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.loadgen import open as lg  # noqa: E402

SLO_CONFIG = REPO / "conf/slo_v2.yaml"
RUNS_DIR = REPO / "conf/runs"
TRUTH_DIR = REPO / "eval/ground_truth"

# 三类故障的说明。**只在 --write 时进 ground_truth**，不进 manifest。
FAULT_DOC = {
    "f-arrival": {
        "dim": "arrival_rate_rps",
        "why": "到达率越过服务容量后队列持续累积；服务侧 queue_wait 与 short p95 同时抬头",
    },
    "f-len": {
        "dim": "prompt_mix",
        "why": "长请求混入同批，用它们自己的 prefill 拖住整批的 short 请求（S3 §4.4 机制）",
    },
    "f-conc": {
        "dim": "batcher.max_num_seqs",
        "why": "有效并发上限减半，容量随之下降；队列累积，服务侧 queue_wait 先动",
    },
}


# ============================================================================
# 配置
# ============================================================================


def load_injection(path: Path = SLO_CONFIG) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not raw.get("preregistered"):
        raise SystemExit(f"{path} 未标记 preregistered: true，拒绝据此生成注入计划")
    inj = raw.get("injection")
    if not inj:
        raise SystemExit(f"{path} 缺 injection 段")
    return {"injection": inj, "detection": raw.get("detection", {}),
            "version": raw.get("version")}


def schedule_for(inj: dict[str, Any], fault: str,
                 to_override: float | None = None) -> dict[str, Any]:
    """把一类故障翻译成"中性调度"：phases + config_changes。

    返回的两块直接进 manifest；不含任何类别名。

    `to_override` **只给 pilot 定档用**：`conf/slo_v2.yaml::injection` 里的 `to`
    是规则推出的起点值，ADR 0005 已写明"故障强度由 pilot 定"。
    正式 run 必须用配置值——否则强度就成了随手写的数字，失去预注册的意义。
    """
    base = inj["base"]
    onset = float(inj["fault_onset_s"])
    cls = inj["classes"][fault]
    to = cls["to"] if to_override is None else to_override

    phases = [{
        "start_s": 0.0,
        "arrival_rate_rps": float(base["arrival_rate_rps"]),
        "prompt_mix": str(base["prompt_mix"]),
    }]
    changes: list[dict[str, Any]] = []

    if fault == "f-arrival":
        phases.append({
            "start_s": onset,
            "arrival_rate_rps": float(to),
            "prompt_mix": str(base["prompt_mix"]),
        })
    elif fault == "f-len":
        phases.append({
            "start_s": onset,
            "arrival_rate_rps": float(base["arrival_rate_rps"]),
            "prompt_mix": str(to),
        })
    elif fault == "f-conc":
        # 不改负载：序列与正常 run 逐条相同，只在中途改一次并发上限。
        # 这样"检测到的是配置变更的影响"这件事没有别的解释（单因子）。
        changes.append({"at_s": onset, "key": "max_num_seqs", "value": int(to)})
    else:
        raise SystemExit(f"未知故障类 {fault!r}")

    return {"phases": phases, "config_changes": changes,
            "onset_s": onset, "to": to, "rule": cls.get("rule", ""),
            "to_overridden": to_override is not None}


def build_manifest(run_id: str, seed: int, fault: str, sched: dict[str, Any],
                   inj: dict[str, Any], *, pilot: bool) -> dict[str, Any]:
    base = inj["base"]
    # f-len 的故障段要抽长请求，long_ratio 必须真的装上；前段是 short，用不到它。
    long_ratio = 0.5 if fault == "f-len" else 0.0
    doc = {
        "run_id": run_id,
        "policy": str(base["policy"]),
        "seed": seed,
        "workload": {
            "prompt_mix": str(base["prompt_mix"]),
            "arrival_rate_rps": float(base["arrival_rate_rps"]),
            "duration_s": float(inj["duration_s"]),
            "max_tokens": 64,
            "max_in_flight": 512,
            "long_ratio": long_ratio,
            "discard_start_s": float(inj["discard_start_s"]),
            "phases": sched["phases"],
        },
        "policy_config": {
            "max_wait_ms": 50,
            "batch_target": 8,
        },
        "service_config": "conf/service/pinned-kv.yaml",
        "model_revision": "b968826d9c46dd6066d109eabc6255188de91218",
        "engine": "vllm 0.34.0",
        "notes": "",
    }
    if sched["config_changes"]:
        doc["config_changes"] = sched["config_changes"]

    kind = "pilot" if pilot else "正式"
    # 注意：这里**不许出现故障类别**。manifest 由 src/p1/run.py 读，
    # 而 run.py 不在 eval/ 下（B.12）。类别只写进 eval/ground_truth/。
    # run_id 本身按 PLAN §6 的命名规则带了 f- 前缀，这一点无法避免，
    # 已在 ADR 0005 §8 记为残余泄漏：诊断程序不得据 run_id 分支。
    doc["notes"] = (
        f"S4 {kind} run，seed={seed}。\n"
        f"基座：{base['prompt_mix']}@{base['arrival_rate_rps']} rps / {base['policy']}"
        f" / batch_target=8 / max_wait=50。\n"
        f"第 {sched['onset_s']:g} s 起负载或配置发生变化（见 phases / config_changes），"
        f"变更性质不在本文件里记录（AGENT.md B.12）。\n"
        f"阈值与检测口径：conf/slo_v2.yaml。run 只有 90 s，稳态窗扣掉 discard "
        f"{inj['discard_start_s']:g} s 后剩约 {float(inj['duration_s']) - float(inj['discard_start_s']):g} s。\n"
        f"统计口径：长短分列；P95 附 n；成功率分母 = 提交数（B.9）。"
    )
    return doc


def build_truth(run_id: str, seed: int, fault: str, sched: dict[str, Any],
                inj: dict[str, Any], det: dict[str, Any]) -> dict[str, Any]:
    """根因标签。只写在 eval/ground_truth/ 下，只有 eval/ 下程序能读（B.12）。"""
    return {
        "run_id": run_id,
        "label_version": 1,
        "fault_class": fault,
        "fault_dim": FAULT_DOC[fault]["dim"],
        "fault_onset_s": sched["onset_s"],
        # 绝对时刻要等 run 起来才知道 t0；这里只存相对量，由 eval 现算：
        #   fault_onset_ns = runs.load_t0_ns + fault_onset_s * 1e9
        "fault_onset_ref": "runs.load_t0_ns + fault_onset_s * 1e9",
        "window_s": float(det.get("window_s", 15)),
        "window_mode": det.get("window_mode", "non_overlapping"),
        "seed": seed,
        "injected": {
            "phases": sched["phases"],
            "config_changes": sched["config_changes"],
        },
        "strength_rule": sched["rule"],
        "expected_signal": FAULT_DOC[fault]["why"],
        "readable_by": "只有 eval/ 下程序（AGENT.md B.12）；"
                       "src/p1/diag 与 src/p1/agent 不得出现上述字段名",
        "created_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    }


# ============================================================================
# 重建与自检
# ============================================================================


def rebuild(man_doc: dict[str, Any], pool: lg.PromptPool) -> lg.Plan:
    """按 manifest 重建序列。**不消费任何运行时信息**，两次构建必须逐位相同。

    prompt 池由调用方建一次传进来：池子构建（拼句 + 逐句 tokenize）比生成序列贵得多，
    每次重建都重新建池会让"两次重建"慢到无法当常规自检跑。
    """
    wl = man_doc["workload"]
    phases = [lg.Phase(start_s=float(p["start_s"]),
                       rate=float(p["arrival_rate_rps"]),
                       prompt_mix=str(p["prompt_mix"]))
              for p in wl["phases"]]
    return lg.build_plan(
        seed=int(man_doc["seed"]),
        rate=float(wl["arrival_rate_rps"]),
        duration_s=float(wl["duration_s"]),
        pool=pool,
        prompt_mix=str(wl["prompt_mix"]),
        max_tokens=int(wl["max_tokens"]),
        long_ratio=float(wl["long_ratio"]),
        phases=phases,
    )


def windows_table(plan: lg.Plan, *, t_start_s: float, window_s: float,
                  duration_s: float, onset_s: float | None) -> list[dict[str, Any]]:
    """按非重叠 15 s 窗切计划，看诊断侧会拿到几个窗、哪些跨过 onset。

    这里用**计划到达时刻**切，不是实际到达：窗口是负载的属性（PLAN §7 v2）。
    实际跑起来会有 client_lag 抖动，但那是毫秒级，不改变窗口归属。
    """
    rows = []
    edge = t_start_s
    idx = 0
    while edge < duration_s:
        lo, hi = edge, min(edge + window_s, duration_s)
        items = [it for it in plan.items
                 if lo <= it.offset_ns / lg.NS_PER_S < hi]
        n_long = sum(1 for it in items if it.prompt_class == "long")
        straddle = onset_s is not None and lo < onset_s < hi
        rows.append({
            "win": idx,
            "start_s": round(lo, 2),
            "end_s": round(hi, 2),
            "n": len(items),
            "n_long": n_long,
            # 残窗：run 结束切短的窗（本例末窗只有 9 s）。它的样本按比例就少，
            # p95 的方差与 15 s 窗不同，**不能与非残窗同列比**。
            # 判据：窗长不足名义窗长的 90% 即视为残窗，单独报、不进误报率分母。
            "partial": (hi - lo) < 0.9 * window_s,
            "phase": ("pre" if onset_s is None or hi <= onset_s
                      else ("straddle" if straddle else "post")),
        })
        idx += 1
        edge += window_s
    return rows


def assert_no_label_leak(doc: dict[str, Any], fault: str,
                         *, allow_in: Iterable[str] = ("run_id:",)) -> None:
    """manifest 里不许出现故障类别（B.12 的可执行版本）。

    `allow_in` 是**豁免行**：PLAN §6 的命名规则要求 run_id（以及由它派生的文件名）
    带 `f-` 前缀，那处泄漏无法在脚本内消除，已记为残余风险（ADR 0005 §8）。
    除这几行外，notes / workload / config_changes / 头注释必须干净——
    "自觉遵守" 迟早会破，写成断言才守得住。
    """
    if "file" in doc and len(doc) == 1:
        lines = str(doc["file"]).splitlines()
    else:
        lines = yaml.safe_dump({k: v for k, v in doc.items() if k != "run_id"},
                               allow_unicode=True).splitlines()
    kept = [ln for ln in lines if not any(tok in ln for tok in allow_in)]
    text = "\n".join(kept)
    banned = [fault, "f-arrival", "f-len", "f-conc",
              "fault_class", "root_cause", "label", "is_holdout"]
    hits = sorted({b for b in banned if b in text})
    if hits:
        raise SystemExit(
            f"manifest 泄漏标签字段 {hits}：{TRUTH_DIR} 之外不许出现故障类别（AGENT.md B.12）")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="生成/重建 S4 故障注入计划（默认 dry-run，不写文件、不碰 GPU）")
    ap.add_argument("--fault", required=True,
                    choices=["f-arrival", "f-len", "f-conc"])
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--write", action="store_true",
                    help="写 conf/runs/<run_id>.yaml 与 eval/ground_truth/<run_id>.json")
    ap.add_argument("--dry-run", action="store_true",
                    help="（默认行为）只重建序列并自检，不写任何文件")
    ap.add_argument("--slo-config", default=str(SLO_CONFIG))
    ap.add_argument("--to", default=None,
                    help="pilot 定档专用：覆盖 conf/slo_v2.yaml 里的 to 值。"
                         "正式 run 不许用它（强度必须来自预注册配置）")
    args = ap.parse_args(argv)

    if args.write and args.dry_run:
        raise SystemExit("--write 与 --dry-run 不能同时给")

    cfg = load_injection(Path(args.slo_config))
    inj, det = cfg["injection"], cfg["detection"]
    to_override = None
    if args.to is not None:
        to_override = float(args.to) if args.fault != "f-len" else None
        if args.fault == "f-len":
            raise SystemExit("f-len 的 to 是 prompt_mix（字符串），不接数值覆盖")
    sched = schedule_for(inj, args.fault, to_override)

    run_id = args.run_id or f"{args.fault}-s{args.seed}"
    pilot = run_id.startswith("s4-pilot-")
    if sched["to_overridden"] and not pilot:
        raise SystemExit(
            f"--to 只给 pilot 用；run_id={run_id} 不是 pilot（应以 s4-pilot- 开头）。"
            f"正式 run 的强度必须来自 conf/slo_v2.yaml")
    man_doc = build_manifest(run_id, args.seed, args.fault, sched, inj, pilot=pilot)
    truth = build_truth(run_id, args.seed, args.fault, sched, inj, det)
    assert_no_label_leak(man_doc, args.fault)

    raw_cfg = yaml.safe_load((REPO / man_doc["service_config"]).read_text(encoding="utf-8"))
    tokenizer_id = raw_cfg.get("model", "Qwen/Qwen3-8B")
    tok = lg.load_tokenizer(tokenizer_id)
    pool = lg.PromptPool.build(tok, tokenizer_id=tokenizer_id)

    # ---- 重建（两次，证明可重放）
    plan_a = rebuild(man_doc, pool)
    plan_b = rebuild(man_doc, pool)
    sha_a, sha_b = plan_a.sha256(), plan_b.sha256()
    replayable = sha_a == sha_b

    print(f"[fault] {args.fault}  base={inj['base']['prompt_mix']}"
          f"@{inj['base']['arrival_rate_rps']}rps"
          f"  onset={sched['onset_s']:g}s  to={sched['to']}")
    print(f"[plan ] {len(plan_a.items)} 条  sha256={sha_a}")
    print(f"[replay] 两次重建 {'一致 ✓' if replayable else '不一致 ✗'}")

    # ---- 故障段与正常段的构成
    onset_ns = sched["onset_s"] * lg.NS_PER_S
    pre = [it for it in plan_a.items if it.offset_ns < onset_ns]
    post = [it for it in plan_a.items if it.offset_ns >= onset_ns]
    print(f"[split] onset 前 {len(pre)} 条（long {sum(1 for i in pre if i.prompt_class == 'long')}）"
          f" / 后 {len(post)} 条（long {sum(1 for i in post if i.prompt_class == 'long')}）")

    # ---- 单因子自检
    # 故障段的差异必须能唯一归因到"第 45 秒那一次变化"，前提是**之前完全一样**。
    # 做法：重建一份只有基座相位的计划（= 一个纯正常 run），比对 onset 前的子序列。
    single = {**man_doc, "workload": {
        **man_doc["workload"],
        "phases": [man_doc["workload"]["phases"][0]],
    }}
    base_plan = rebuild(single, pool)
    base_prefix = [it for it in base_plan.items if it.offset_ns < onset_ns]
    same_prefix = ([(it.seq, it.offset_ns, it.prompt_id) for it in base_prefix]
                   == [(it.seq, it.offset_ns, it.prompt_id) for it in pre])
    print(f"[single-factor] onset 前 {len(pre)} 条与纯正常 run 前缀"
          f"{'逐条相同 ✓' if same_prefix else '不同 ✗'}")
    if not same_prefix:
        print("  故障前的正常段不一致：故障段的差异无法唯一归因，先修这个", file=sys.stderr)
        return 2

    if args.fault == "f-conc":
        ok = base_plan.sha256() == sha_a
        print(f"[single-factor] f-conc 只改配置不改负载，整段序列与纯正常 run"
              f"{'逐条相同 ✓' if ok else '不同 ✗'}")
        if not ok:
            return 2

    # ---- 诊断侧会看到的窗口
    t_start = float(inj["discard_start_s"])
    win_rows = windows_table(plan_a, t_start_s=t_start,
                             window_s=float(det.get("window_s", 15)),
                             duration_s=float(inj["duration_s"]),
                             onset_s=sched["onset_s"])
    print(f"\n[windows] 稳态窗起点 {t_start:g}s，窗长 {det.get('window_s', 15)}s，非重叠")
    print(f"  {'#':>2s} {'区间':>14s} {'n':>4s} {'long':>4s}  归属")
    for w in win_rows:
        tag = w["phase"] + ("（残窗，不进误报分母）" if w["partial"] else "")
        print(f"  {w['win']:>2d} [{w['start_s']:>5.1f},{w['end_s']:>5.1f})"
              f" {w['n']:>4d} {w['n_long']:>4d}  {tag}")
    n_pre = sum(1 for w in win_rows if w["phase"] == "pre" and not w["partial"])
    n_full = sum(1 for w in win_rows if not w["partial"])
    print(f"  完整窗 {n_full} 个；其中故障前 {n_pre} 个（同 run 内正常对照）；"
          f"跨 onset {sum(1 for w in win_rows if w['phase'] == 'straddle')} 个；"
          f"故障后 {sum(1 for w in win_rows if w['phase'] == 'post' and not w['partial'])} 个")

    if not replayable:
        print("\n两次重建结果不同：seed 未真正固定，先修这个再谈注入", file=sys.stderr)
        return 2

    if not args.write:
        print("\n[dry-run] 未写任何文件。加 --write 生成 "
              f"conf/runs/{run_id}.yaml + eval/ground_truth/{run_id}.json")
        return 0

    man_path = RUNS_DIR / f"{run_id}.yaml"
    truth_path = TRUTH_DIR / f"{run_id}.json"
    for p in (man_path, truth_path):
        if p.exists():
            raise SystemExit(
                f"{p} 已存在，拒绝覆盖：一个 run_id 只跑一次（B.5），换 run_id 再来")

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    TRUTH_DIR.mkdir(parents=True, exist_ok=True)
    header = (
        f"# {man_path.name} — S4 故障 run（seed={args.seed}）\n"
        f"#\n"
        f"# 本文件由 scripts/inject_fault.py 生成，参数全部来自 conf/slo_v2.yaml::injection。\n"
        f"# 注意：这里只声明\"第 {sched['onset_s']:g} 秒负载/配置变了一次\"，\n"
        f"# 不写这次变更属于哪类故障 —— 那层信息在 eval/ground_truth/（AGENT.md B.12）。\n"
        f"# 预注册：必须在跑之前 commit（make run 拒脏 conf）。\n"
        f"# 一个 run_id 只跑一次，改任何参数 = 新 run_id（AGENT.md B.5）。\n\n"
    )
    man_text = header + yaml.safe_dump(man_doc, allow_unicode=True, sort_keys=False)
    # 头注释也一起查：注释对解析器不可见，但 `conf/` 是预注册物证，
    # grep 一下就能看到类别，等于把标签留在了 manifest 里。
    assert_no_label_leak({"file": man_text}, args.fault, allow_in={"run_id:", man_path.name})
    man_path.write_text(man_text, encoding="utf-8")
    truth_path.write_text(
        json.dumps(truth, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[write] {man_path.relative_to(REPO)}")
    print(f"[write] {truth_path.relative_to(REPO)}")
    print("下一步：git add 这两份并 commit，然后 make run MANIFEST=…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
