"""生成 S6 处置组 manifest（`a-{conc|arrival|len}-s{101,102}`）。

时段结构来自 `conf/s6.yaml::timeline`（预注册）：

    duration 111 = 6 + 7×15 → 7 个整窗、无残窗
    w0 [6,21) 基线 ｜ w1-w2 [21,51) 故障 ｜ w3-w4 [51,81) 处置 ｜ w5-w6 [81,111) 撤销

manifest 里写三样东西，都不含"这次变更属于哪类故障"（B.12）：

1. `workload.phases` / `config_changes` —— 故障的**中性调度**（第 21 s 换脸）；
2. `action_plan` —— 第 51 s 执行 apply、第 81 s 执行 undo；
3. `notes` —— 中性描述。

`action_plan` 里**只写 action_id**，不写要改什么：改什么只能从账本读，
这样"批准"才是执行的前提（ADR 0007 D-38）。

用法：

    python scripts/s6_make_manifests.py --class conc --seeds 101 102
    python scripts/s6_make_manifests.py --class conc --seeds 101 --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

RUNS = REPO / "conf" / "runs"
GT = REPO / "eval" / "ground_truth"
BASE_RATE = 2.67

# arrival 类必须单独定负载：基座 10 槽在 2.67 rps 下 w0 p95 已达 638 ms
# （a-arrival-s101 实测），既过不了"基座 < 300"的门槛，也谈不上"处置有余量"。
# 所以 arrival 的基座率与阶跃强度由命令行给，值写进 manifest（可追溯）。
ARRIVAL_DEFAULT_BASE = 1.7
ARRIVAL_DEFAULT_SURGE = 3.5
ONSET_S = 21.0
ACTION_AT_S = 51.0
UNDO_AT_S = 81.0
DURATION_S = 111.0
DISCARD_S = 6.0

# 每类的故障换脸方式（中性调度）。基座槽位见 conf/s6.yaml::actions.*.base_slots
CLASSES = {
    "conc": {
        "phases": [(0.0, BASE_RATE)],
        "changes": [(ONSET_S, "max_num_seqs", 8)],
        "base_slots": 15,
        "fault_desc": "第 21 s 起服务侧并发上限下调",
        "action_type": "restore_config",
        "action_desc": "第 51 s 起把并发上限调回基座",
        "undo_desc": "第 81 s 起撤销那次恢复（调回下调值）",
    },
    "arrival": {
        "phases": None,      # 由 --base-rate / --surge 填（见 ARRIVAL_DEFAULT_*）
        "changes": [(0.5, "max_num_seqs", 10)],   # 基座 10：给"调容量"留方向
        "base_slots": 10,
        "fault_desc": "第 21 s 起到达率阶跃到 5.0 rps",
        "action_type": "resize_capacity",
        "action_desc": "第 51 s 起把并发上限上调到 15",
        "undo_desc": "第 81 s 起撤销那次上调（调回 10）",
    },
    "len": {
        "phases": [(0.0, BASE_RATE), (ONSET_S, BASE_RATE)],
        "changes": [],
        "long_ratio": 0.5,      # mixed 相位按它抽长请求；0.0 会得到"混合但没有长请求"
        "base_slots": 15,
        "fault_desc": "第 21 s 起输入从纯短切成长短混合",
        "action_type": "isolate_long",
        "action_desc": "第 51 s 起长请求转独立队列",
        "undo_desc": "第 81 s 起并回单队列",
    },
}

HEADER = """\
# {run_id}.yaml — S6 处置组（seed={seed}）
#
# 本文件由 scripts/s6_make_manifests.py 生成，参数来自 conf/s6.yaml::timeline/actions。
# 只声明"第 21 s 换脸、第 51 s 执行某个已批准动作、第 81 s 撤销"，
# 不写这次变更属于哪类故障 —— 那层信息在 eval/ground_truth/（AGENT.md B.12）。
# 预注册：必须在跑之前 commit（make run 拒脏 conf）。
# 一个 run_id 只跑一次，改任何参数 = 新 run_id（AGENT.md B.5）。
"""


def phases_block(rates: list[tuple[float, float]], mix_switch: bool) -> str:
    out = []
    for i, (s, r) in enumerate(rates):
        mix = "mixed" if (mix_switch and i > 0) else "short"
        out.append(f"  - start_s: {s:g}\n    arrival_rate_rps: {r:g}\n    prompt_mix: {mix}")
    return "\n".join(out)


def changes_block(changes: list[tuple[float, str, int]]) -> str:
    if not changes:
        return ""
    lines = ["config_changes:"]
    for at, key, val in changes:
        lines += [f"- at_s: {at:g}", f"  key: {key}", f"  value: {val}"]
    return "\n".join(lines) + "\n"


def plan_block(run_id: str) -> str:
    apply_id, undo_id = f"{run_id}|apply", f"{run_id}|undo"
    return ("action_plan:\n"
            f"- at_s: {ACTION_AT_S:g}\n  action_id: '{apply_id}'\n"
            f"- at_s: {UNDO_AT_S:g}\n  action_id: '{undo_id}'\n"
            f"  undo_of: '{apply_id}'\n")


def notes(cls: dict, seed: int, base_rate: float = BASE_RATE,
          batch_target: int = 8) -> str:
    return (f"S6 处置组，seed={seed}。\n\n"
            f"  基座：short@{base_rate:g} rps / fcfs / batch_target={batch_target} / max_wait=50 / "
            f"并发上限 {cls['base_slots']}。\n"
            f"  {cls['fault_desc']}；{cls['action_desc']}；{cls['undo_desc']}。\n"
            f"  变更与动作的中性调度见 phases / config_changes / action_plan；\n"
            f"  变更性质不在本文件里记录（AGENT.md B.12）。\n\n"
            f"  时段：duration {DURATION_S:g}s，稳态窗扣掉 discard {DISCARD_S:g}s 后 7 个整窗；\n"
            f"  w0 基线 ｜ w1-w2 故障 ｜ w3-w4 处置 ｜ w5-w6 撤销（conf/s6.yaml::timeline）。\n\n"
            f"  action_plan 里只写 action_id，改什么只能从账本读；\n"
            f"  开跑前必须两个 action 都已在账本里 approved（ADR 0007 D-38）。")


def write(run_id: str, seed: int, name: str, cls: dict, dry: bool,
          *, base_rate: float = BASE_RATE, spec_version: int = 2,
          batch_target: int = 8) -> None:
    text = HEADER.format(run_id=run_id, seed=seed) + "\n" + (
        f"run_id: {run_id}\n"
        "policy: fcfs\n"
        f"seed: {seed}\n"
        "workload:\n"
        "  prompt_mix: short\n"
        f"  arrival_rate_rps: {base_rate:g}\n"
        f"  duration_s: {DURATION_S:g}\n"
        "  max_tokens: 64\n"
        "  max_in_flight: 512\n"
        f"  long_ratio: {cls.get('long_ratio', 0.0):g}\n"
        f"  discard_start_s: {DISCARD_S:g}\n"
        "  phases:\n"
        f"{phases_block(cls['phases'], mix_switch=(name == 'len'))}\n"
        "policy_config:\n"
        "  max_wait_ms: 50\n"
        f"  batch_target: {batch_target}\n"
        "service_config: conf/service/pinned-kv.yaml\n"
        "model_revision: b968826d9c46dd6066d109eabc6255188de91218\n"
        "engine: vllm 0.34.0\n"
        f"{changes_block(cls['changes'])}"
        f"{plan_block(run_id)}"
        # 判据版本进 manifest：它决定"这个处置算不算成功"，属于跑之前就该定死的东西。
        # 默认 v2（conf/s6_v2.yaml）；S10 用 --spec-version 3（conf/s10.yaml）。
        # 历史 34 份缺省即 1，逐字不变。
        f"judgement_spec_version: {int(spec_version)}\n"
        f"notes: '{notes(cls, seed, base_rate, batch_target)}'\n")
    p = RUNS / f"{run_id}.yaml"
    if dry:
        print(f"--- {p.name} ---\n{text}")
    else:
        p.write_text(text, encoding="utf-8")
        print(f"[write] {p.relative_to(REPO)}")

    # 两分法（D-27）：manifest 只写中性调度，类别只进 ground truth
    gt = {
        "run_id": run_id, "label_version": 1,
        "fault_class": f"a-{name}", "fault_dim": {
            "conc": "batcher.max_num_seqs", "arrival": "workload.arrival_rate_rps",
            "len": "workload.prompt_mix"}[name],
        "fault_onset_s": ONSET_S,
        "fault_onset_ref": "runs.load_t0_ns + fault_onset_s * 1e9",
        "window_s": 15.0, "window_mode": "non_overlapping", "seed": seed,
        "injected": {
            "phases": [{"start_s": s, "arrival_rate_rps": r,
                        "prompt_mix": ("mixed" if (name == "len" and i > 0) else "short")}
                       for i, (s, r) in enumerate(cls["phases"])],
            "config_changes": [{"at_s": a, "key": k, "value": v}
                               for a, k, v in cls["changes"]],
        },
        "remediation": {"apply_at_s": ACTION_AT_S, "undo_at_s": UNDO_AT_S,
                        "action_type": cls["action_type"]},
        "strength_rule": f"{cls['fault_desc']}；处置= {cls['action_desc']}",
        "expected_signal": "故障段 P95 上升 → 处置段回落 → 撤销段回到故障段水平",
        "readable_by": "只有 eval/ 下程序（AGENT.md B.12）",
        "created_at": "2026-12-10T17:20:00+08:00",
    }
    if not dry:
        gp = GT / f"{run_id}.json"
        gp.write_text(json.dumps(gt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[truth] {gp.relative_to(REPO)}")


def write_normal(run_id: str, seed: int, dry: bool,
                 *, base_rate: float = BASE_RATE, base_slots: int = 15,
                 spec_version: int = 2) -> None:
    """**正常组**：不注入故障、不执行处置，只跑基座。

    为什么要单独一组：holdout 的处置组判"处置有效"，正常组判"**误报为 0**"。
    如果一个"什么都没发生"的 run 也能报出告警，那前面所有事件判据都要打折。
    所以这一组**不注入任何变化**——注入一点都会污染这个命题。

    与处置组的三处不同：
      · 单相位（没有 21 s 换脸），config_changes 空；
      · 没有 action_plan（所以不需要人工 approve，也走不到 observe）；
      · ground truth 里**没有 `remediation` 键**——`make eval` 就是靠这个分派到"正常组"。

    `judgement_spec_version` 默认 2：该字段说的是"这个 run 按哪版判据判"，
    正常组也要被判（误报为 0），只是不走 `execute.observe`。
    """
    text = f"""\
# {run_id}.yaml — S7 holdout **正常组**（seed={seed}）
#
# 本文件由 scripts/s6_make_manifests.py --normal 生成。
# 不注入故障、不执行处置：它用来验证"健康系统上规则不误报"（G7 的一部分）。
# 注入任何变化都会污染这个命题，所以这里是单相位、config_changes 空、action_plan 空。
# 预注册：必须在跑之前 commit（make run 拒脏 conf）。
# 一个 run_id 只跑一次，改任何参数 = 新 run_id（AGENT.md B.5）。

run_id: {run_id}
policy: fcfs
seed: {seed}
workload:
  prompt_mix: short
  arrival_rate_rps: {base_rate:g}
  duration_s: {DURATION_S:g}
  max_tokens: 64
  max_in_flight: 512
  long_ratio: 0.0
  discard_start_s: {DISCARD_S:g}
  phases:
  - start_s: 0
    arrival_rate_rps: {base_rate:g}
    prompt_mix: short
policy_config:
  max_wait_ms: 50
  batch_target: 8
service_config: conf/service/pinned-kv.yaml
model_revision: b968826d9c46dd6066d109eabc6255188de91218
engine: vllm 0.34.0
judgement_spec_version: {int(spec_version)}
notes: 'S7 holdout 正常组，seed={seed}。

  基座：short@{base_rate:g} rps / fcfs / batch_target=8 / max_wait=50 / 并发上限 {base_slots}。
  **不注入故障、不执行处置**：单相位、config_changes 空、action_plan 空。

  判据（跑前写死）：**所有 7 个稳态窗都不许越线**（误报为 0）。
  判法见 `eval/s7_score.py::score_normal`：用 `dg.evaluate_run` **离线现算**，
  不读 incidents 表——空表分不清"跑过没越线"与"从没跑过"（S6 就栽在这）。
  有窗口因样本不足判不了 → 记 not_measured，不许当成"零误报"。

  时段：duration {DURATION_S:g}s，扣掉 discard {DISCARD_S:g}s 后 7 个整窗，与 holdout 其它组同构。'
"""
    p = RUNS / f"{run_id}.yaml"
    if dry:
        print(f"--- {p.name} ---\n{text}")
    else:
        p.write_text(text, encoding="utf-8")
        print(f"[write] {p.relative_to(REPO)}")

    # 真值里**故意没有 `remediation` 键**：make eval 靠它分派到"正常组"。
    gt = {
        "run_id": run_id, "label_version": 1,
        "fault_class": None, "fault_dim": None,
        "fault_onset_s": None, "fault_onset_ref": None,
        "window_s": 15.0, "window_mode": "non_overlapping", "seed": seed,
        "injected": {"phases": [{"start_s": 0.0, "arrival_rate_rps": base_rate,
                                 "prompt_mix": "short"}],
                     "config_changes": []},
        "strength_rule": "不注入：全程 short、恒定到达率",
        "expected_signal": "正常组：任何稳态窗都不应越线（误报为 0）",
        "readable_by": "只有 eval/ 下程序（AGENT.md B.12）",
        "created_at": "2026-12-10T21:10:00+08:00",
    }
    if not dry:
        gp = GT / f"{run_id}.json"
        gp.write_text(json.dumps(gt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[truth] {gp.relative_to(REPO)}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--class", dest="klass", choices=sorted(CLASSES),
                    help="故障类别；--normal 时可省略")
    ap.add_argument("--seeds", nargs="+", type=int, default=[101, 102])
    ap.add_argument("--base-rate", type=float, help="arrival 类的基座到达率（默认 1.7）")
    ap.add_argument("--surge", type=float, help="arrival 类的阶跃到达率（默认 3.5）")
    ap.add_argument("--base-slots", type=int,
                    help="arrival 类的基座并发槽（默认 10；第二 pilot 用 8）")
    ap.add_argument("--batch-target", type=int, default=8,
                    help="policy_config.batch_target（默认 8；6 槽 pilot 必须 ≤6）")
    ap.add_argument("--tag", help="run_id 里加一段标签（pilot 用，如 p17）")
    ap.add_argument("--prefix", choices=("a", "h"), default="a",
                    help="run_id 前缀：a=处置组（S6），h=holdout（S7）")
    ap.add_argument("--normal", action="store_true",
                    help="生成正常组（不注入、不处置、真值里无 remediation）")
    ap.add_argument("--spec-version", type=int, default=2, choices=(1, 2, 3, 4),
                    help="judgement_spec_version：2=S7（默认），3=S10")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.normal:
        for seed in args.seeds:
            write_normal(f"h-normal-s{seed}", seed, args.dry_run,
                         spec_version=args.spec_version)
        return 0
    cls = dict(CLASSES[args.klass])
    base_rate = BASE_RATE
    if args.klass == "conc" and args.base_rate is not None:
        base_rate = args.base_rate
        cls["phases"] = [(0.0, base_rate)]
        cls["fault_desc"] = f"第 21 s 起并发上限下调（基座 {base_rate:g} rps）"
    if args.klass == "arrival":
        base_rate = args.base_rate if args.base_rate is not None else ARRIVAL_DEFAULT_BASE
        surge = args.surge if args.surge is not None else ARRIVAL_DEFAULT_SURGE
        slots = args.base_slots if args.base_slots is not None else cls["base_slots"]
        cls["base_slots"] = slots
        cls["phases"] = [(0.0, base_rate), (ONSET_S, surge)]
        # 基座槽位在 0.5 s 热改到 slots；fault 只动到达率，动作 8/10→15。
        cls["changes"] = [(0.5, "max_num_seqs", slots)]
        cls["fault_desc"] = (f"基座 {slots} 槽；第 21 s 起到达率从 {base_rate:g} "
                             f"阶跃到 {surge:g} rps")
        cls["undo_desc"] = f"第 81 s 起撤销那次上调（调回 {slots}）"
        cls["base_rate"] = base_rate
    tag = f"-{args.tag}" if args.tag else ""
    for seed in args.seeds:
        write(f"{args.prefix}-{args.klass}{tag}-s{seed}", seed, args.klass, cls,
              args.dry_run, base_rate=base_rate, spec_version=args.spec_version,
              batch_target=args.batch_target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
