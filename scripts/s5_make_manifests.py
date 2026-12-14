"""生成 S5 混叠组的 manifest（c-burst / c-conc / pilot）。

预注册口径全部来自 `conf/s5.yaml::ablation`：

  base          short @ 2.67 rps / fcfs / batch_target=8 / max_wait=50 / 90 s / discard 6
  fault_onset   45 s
  c-conc        服务侧 max_num_seqs 15→8 @45 s（与 f-conc 同强度）
  c-burst       到达率 2.67→X @45 s（X 由 pilot 定，区间 [4.2, 6.0)）
  无关变更      两臂都插 policy_config.token_budget 16384→1536 @60 s

`token_budget` 那条在 fcfs 臂上是**可证明的 no-op**（`Batcher._pack()` 不读它，
ADR 0006 D-34）；它落在 w3，onset 在 w2，时间顺序上不可能是 w2 的原因。

manifest 里**不写这次变更属于哪一类故障**（B.12）。类别只进 `eval/ground_truth/`。

用法：

    python scripts/s5_make_manifests.py --conc
    python scripts/s5_make_manifests.py --burst 4.6 --dry-run
    python scripts/s5_make_manifests.py --burst 4.6
    python scripts/s5_make_manifests.py --pilot-burst 4.6 --seed 101
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

RUNS = REPO / "conf" / "runs"

BASE_RATE = 2.67
ONSET_S = 45.0
IRRELEVANT_AT_S = 60.0
X_MIN, X_MAX = 4.2, 6.0           # conf/s5.yaml::ablation.tuning 的扫描区间（开区间上界）

BODY = """\
run_id: {run_id}
policy: fcfs
seed: {seed}
workload:
  prompt_mix: short
  arrival_rate_rps: {base}
  duration_s: 90.0
  max_tokens: 64
  max_in_flight: 512
  long_ratio: 0.0
  discard_start_s: 6.0
  phases:
{phases}
policy_config:
  max_wait_ms: 50
  batch_target: 8
service_config: conf/service/pinned-kv.yaml
model_revision: b968826d9c46dd6066d109eabc6255188de91218
engine: vllm 0.34.0
{changes_block}notes: '{notes}'
"""


def phases_block(rates: list[tuple[float, float]]) -> str:
    return "\n".join(f"  - start_s: {s:g}\n    arrival_rate_rps: {r:g}\n    prompt_mix: short"
                     for s, r in rates)


def changes_block(changes: list[tuple[float, str, int]]) -> str:
    if not changes:
        return ""
    lines = ["config_changes:"]
    for at, key, val in changes:
        lines += [f"- at_s: {at:g}", f"  key: {key}", f"  value: {val}"]
    return "\n".join(lines) + "\n"


HEADER = """\
# {run_id}.yaml — S5 混叠组（seed={seed}）
#
# 本文件由 scripts/s5_make_manifests.py 生成，参数来自 conf/s5.yaml::ablation。
# 只声明"第 45 秒负载/配置变了一次、第 60 秒改了一个不生效的键"，
# 不写这次变更属于哪类故障 —— 那层信息在 eval/ground_truth/（AGENT.md B.12）。
# 预注册：必须在跑之前 commit（make run 拒脏 conf）。
# 一个 run_id 只跑一次，改任何参数 = 新 run_id（AGENT.md B.5）。
"""


def write(run_id: str, seed: int, phases: list[tuple[float, float]],
          changes: list[tuple[float, str, int]], notes: str, dry: bool,
          *, truth_class: str | None = None, fault_dim: str | None = None) -> Path:
    text = HEADER.format(run_id=run_id, seed=seed) + "\n" + BODY.format(
        run_id=run_id, seed=seed, base=BASE_RATE,
        phases=phases_block(phases), changes_block=changes_block(changes), notes=notes)
    p = RUNS / f"{run_id}.yaml"
    if dry:
        print(f"--- {p.name} ---\n{text}")
    else:
        p.write_text(text, encoding="utf-8")
        print(f"[write] {p.relative_to(REPO)}")
    if truth_class and not dry:
        # 两分法（ADR 0005 D-27）：manifest 只写中性调度，类别只进 ground truth。
        # 只有 eval/ 下程序能读它；src/p1/diag 与 src/p1/agent 一律不许（B.12）。
        gt = {
            "run_id": run_id,
            "label_version": 1,
            "fault_class": truth_class,
            "fault_dim": fault_dim,
            "fault_onset_s": ONSET_S,
            "fault_onset_ref": "runs.load_t0_ns + fault_onset_s * 1e9",
            "window_s": 15.0,
            "window_mode": "non_overlapping",
            "seed": seed,
            "injected": {
                "phases": [{"start_s": s, "arrival_rate_rps": r, "prompt_mix": "short"}
                           for s, r in phases],
                "config_changes": [{"at_s": a, "key": k, "value": v} for a, k, v in changes],
            },
            "strength_rule": ("c-burst：到达率阶跃到 X 并持续（与 f-arrival 同机制，只弱化强度）；"
                              "X 由 pilot 定档")
            if truth_class == "c-burst" else
            ("c-conc：服务侧并发上限 15→8（与 f-conc 同强度；8 == batch_target，"
             "退化为锁步串行批）"),
            "expected_signal": ("到达率上移 → 队列累积，服务侧 queue_wait 先动；"
                                "并发上限不变" if truth_class == "c-burst" else
                                "有效并发上限减半 → 队列累积；到达率不变"),
            "readable_by": "只有 eval/ 下程序（AGENT.md B.12）",
            "created_at": "2026-12-10T11:10:00+08:00",
        }
        gp = REPO / "eval" / "ground_truth" / f"{run_id}.json"
        gp.write_text(__import__("json").dumps(gt, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")
        print(f"[truth] {gp.relative_to(REPO)}")
    return p


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--conc", action="store_true", help="三组 c-conc-s{101,102,103}")
    ap.add_argument("--burst", type=float, help="三组 c-burst-s{101,102,103}，给定 X")
    ap.add_argument("--pilot-burst", type=float, help="单组 pilot（不占正式 id）")
    ap.add_argument("--seed", type=int, default=101)
    ap.add_argument("--seeds", nargs="+", type=int,
                    help="正式臂种子（默认 101 102 103；S10 用 907–911）")
    ap.add_argument("--tolerance-pct", type=float, default=10.0,
                    help="写进 notes 的对齐容差（仅说明，判定读 spec）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    seeds = args.seeds or [101, 102, 103]

    made = 0
    if args.conc:
        for seed in seeds:
            write(f"c-conc-s{seed}", seed,
                  phases=[(0.0, BASE_RATE)],
                  changes=[(ONSET_S, "max_num_seqs", 8),
                           (IRRELEVANT_AT_S, "token_budget", 1536)],
                  notes=(
                      f"S5 混叠组 conc 臂，seed={seed}。\n\n"
                      f"  基座：short@2.67 rps / fcfs / batch_target=8 / max_wait=50。\n\n"
                      f"  第 45 s 起并发上限与第 60 s 起一个不生效的键发生变化（见 config_changes）；\n"
                      f"  变更性质不在本文件里记录（AGENT.md B.12）。\n\n"
                      f"  对齐口径：故障段整窗 w2–w4 × 3 seed 池化的 short.ttft.p95，\n"
                      f"  容差 {args.tolerance_pct:g}%（conf/s5.yaml / s10.yaml::alignment）。"),
                  dry=args.dry_run, truth_class="c-conc",
                  fault_dim="batcher.max_num_seqs")
            made += 1

    def burst_rate_guard(x: float) -> None:
        if not (X_MIN <= x < X_MAX):
            raise SystemExit(f"X={x} 不在预注册扫描区间 [{X_MIN}, {X_MAX})："
                             f"4.0 已被 S4 证伪（未越过 short 容量），6.0 是上界")

    if args.burst is not None:
        burst_rate_guard(args.burst)
        for seed in seeds:
            write(f"c-burst-s{seed}", seed,
                  phases=[(0.0, BASE_RATE), (ONSET_S, args.burst)],
                  changes=[(IRRELEVANT_AT_S, "token_budget", 1536)],
                  notes=(
                      f"S5 混叠组 burst 臂，seed={seed}，X={args.burst:g} rps。\n\n"
                      f"  基座：short@2.67 rps / fcfs / batch_target=8 / max_wait=50。\n"
                      f"  第 45 s 起到达率阶跃到 {args.burst:g} 并持续到 run 结束\n"
                      f"  （与 f-arrival 同机制，只弱化强度）；第 60 s 改一个不生效的键。\n"
                      f"  变更性质不在本文件里记录（AGENT.md B.12）。\n\n"
                      f"  X 的定档依据写在 s5-pilot-c-burst*-s101 的结果与 ADR 0006 D-33 里。\n"
                      f"  对齐口径：故障段整窗 w2–w4 × {len(seeds)} seed 池化，容差 {args.tolerance_pct:g}%。"),
                  dry=args.dry_run, truth_class="c-burst",
                  fault_dim="workload.arrival_rate_rps")
            made += 1

    if args.pilot_burst is not None:
        burst_rate_guard(args.pilot_burst)
        tag = f"{args.pilot_burst * 10:.0f}".replace(".", "")
        rid = f"s5-pilot-c-burst{tag}-s{args.seed}"
        write(rid, args.seed,
              phases=[(0.0, BASE_RATE), (ONSET_S, args.pilot_burst)],
              changes=[(IRRELEVANT_AT_S, "token_budget", 1536)],
              notes=(
                  f"S5 pilot：burst 臂强度扫描（X={args.pilot_burst:g} rps），seed={args.seed}。\n\n"
                  f"  探索性数据，不构成实验数据、不进任何分母（同 S3/S4 的 pilot 口径）。\n"
                  f"  目的：找使故障段整窗池化 short.ttft.p95 与 c-conc 相差 ≤10% 的 X。"),
              dry=args.dry_run, truth_class="c-burst",
              fault_dim="workload.arrival_rate_rps")
        made += 1

    if not made:
        ap.error("给 --conc / --burst / --pilot-burst 之一")
    return 0


if __name__ == "__main__":
    sys.exit(main())
