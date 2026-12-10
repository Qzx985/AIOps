"""S5 / G5 评分：首选根因正确率。**唯一允许读 ground truth 的地方之一**（B.12）。

两个分母分开报，不合并（`conf/s5.yaml::evaluation.attribution.denominators`）：

  post_onset_accuracy       window_end > onset：真值类明确，这里才谈"对错"
  pre_onset_attribution     window_end <= onset：故障还没发生，任何根因都是编的

为什么分开：onset 前的事件没有真值类可对，混进正确率会把分母做花——
`f-len-s102` 的 w0 在故障前 24 s，它既不该算"判错"，也不该算"判对"。

盲化：逐事件表用 `case-<sha1(run_id)[:8]>` 代替 run_id。`f-arrival-*` 前缀泄漏类别
（S4 §8 第 5 条），看着 run_id 读表会不自觉地替诊断找理由。映射只在 --json 里出现。

跑法：

    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s5_score.py
    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s5_score.py --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import attrib  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

GT_DIR = REPO / "eval" / "ground_truth"

# 评估集 = 9 组正式 f-*（PLAN §6 的命名规则，与 scripts/s5_attribute.py::FORMAL_RUNS 一致）。
# 写成显式清单而不是"库里所有有真值的 run"：pilot 也有真值，但它是探索性数据，
# 混进来会让分母随"我们后来诊断了哪些 run"而变——分母必须由预注册决定（conf/s5.yaml）。
FORMAL_RUNS = tuple(f"f-{cls}-s{seed}" for cls in ("arrival", "len", "conc")
                    for seed in (101, 102, 103))
# 混叠组（S5 第 3–6 项）。它不是正确率的分母（conf/s5.yaml::evaluation 只认 9 组 f-*），
# 但"对齐之后还能不能判对"必须单独出数，否则混叠实验就只剩一个 P95 差值。
ABLATION_RUNS = tuple(f"c-{arm}-s{seed}" for arm in ("burst", "conc")
                      for seed in (101, 102, 103))
EVAL_SETS = {"formal": FORMAL_RUNS, "ablation": ABLATION_RUNS,
             "all": FORMAL_RUNS + ABLATION_RUNS}


def blind(run_id: str) -> str:
    return "case-" + hashlib.sha1(run_id.encode()).hexdigest()[:8]


def cause_map(spec: dict) -> dict[str, set[str]]:
    """cause → 它宣称对应的真值类集合（从 conf/s5.yaml 读，不在这里写死）。"""
    return {c["key"]: set(c.get("truth_class") or [])
            for c in spec["attribution"]["cause_vocabulary"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--set", choices=sorted(EVAL_SETS), default="formal",
                    help="评估集：formal=9 组 f-*（预注册分母，默认）；ablation=6 组 c-*")
    args = ap.parse_args()
    eval_set = EVAL_SETS[args.set]

    spec = attrib.load_spec()
    cmap = cause_map(spec)

    events: list[dict] = []
    excluded = {"not_in_eval_set": 0, "no_ground_truth": 0,
                "no_diagnosis": 0, "no_onset": 0}

    with obsdb.ObsDB() as store:
        rows = store.conn.execute(
            """SELECT i.incident_id, i.run_id, i.window_start_ns, i.window_end_ns,
                      i.rule_name, i.observed_value,
                      d.primary_cause, d.confidence, d.ranked_json, d.evidence_json
                 FROM incidents i LEFT JOIN diagnoses d ON d.incident_id = i.incident_id
                WHERE i.merged_into IS NULL
             ORDER BY i.run_id, i.window_start_ns""").fetchall()

        t0_cache: dict[str, int | None] = {}

        def run_t0(run_id: str) -> int | None:
            if run_id not in t0_cache:
                r = store.conn.execute("SELECT load_t0_ns FROM runs WHERE run_id=?",
                                       (run_id,)).fetchone()
                t0_cache[run_id] = None if r is None else r["load_t0_ns"]
            return t0_cache[run_id]

        for r in rows:
            if str(r["run_id"]) not in eval_set:
                # pilot / m-* / S3 的 run：不是评估集，包括进来会改分母
                excluded["not_in_eval_set"] += 1
                continue
            gt_path = GT_DIR / f"{r['run_id']}.json"
            if not gt_path.exists():
                excluded["no_ground_truth"] += 1
                continue
            gt = json.loads(gt_path.read_text(encoding="utf-8"))
            t0 = run_t0(str(r["run_id"]))
            if t0 is None:
                excluded["no_onset"] += 1
                continue
            onset = int(t0) + int(round(float(gt["fault_onset_s"]) * 1e9))
            if r["ranked_json"] is None:
                excluded["no_diagnosis"] += 1
                continue

            ev = json.loads(r["evidence_json"])
            truth = str(gt["fault_class"])
            chosen = r["primary_cause"]
            events.append({
                "case": blind(str(r["run_id"])),
                "run_id": str(r["run_id"]),
                "window": (ev.get("window") or {}).get("index"),
                "window_end_ns": int(r["window_end_ns"]),
                "onset_ns": onset,
                "phase": "post" if int(r["window_end_ns"]) > onset else "pre",
                "rule": str(r["rule_name"]),
                "observed": round(float(r["observed_value"]), 1),
                "truth": truth,
                "chosen": chosen,
                "confidence": r["confidence"],
                "correct": bool(chosen) and truth in cmap.get(str(chosen), set()),
            })

    post = [e for e in events if e["phase"] == "post"]
    pre = [e for e in events if e["phase"] == "pre"]
    correct = sum(1 for e in post if e["correct"])
    acc = (correct / len(post)) if post else None
    pre_filled = sum(1 for e in pre if e["chosen"])
    pre_rate = (pre_filled / len(pre)) if pre else None

    if args.json:
        print(json.dumps({
            "post_onset": {"n": len(post), "correct": correct, "accuracy": acc},
            "pre_onset": {"n": len(pre), "with_primary": pre_filled, "rate": pre_rate},
            "excluded": excluded,
            "events": events,
        }, ensure_ascii=False, indent=2))
        return 0

    print(f"{'case':<14} {'窗':>3} {'段':<9} {'规则':<26} {'观测':>8}  "
          f"{'真值':<9} {'首选':<22} {'分':>5} 判")
    for e in events:
        mark = "○" if e["phase"] == "pre" else ("✓" if e["correct"] else "✗")
        seg = "onset前" if e["phase"] == "pre" else "onset后"
        conf = "-" if e["confidence"] is None else f"{e['confidence']:.2f}"
        print(f"{e['case']:<14} {str(e['window'] or '-'):>3} {seg:<9} {e['rule']:<26} "
              f"{e['observed']:>8.1f}  {e['truth']:<9} {(e['chosen'] or '∅'):<22} "
              f"{conf:>5} {mark}")

    print()
    if post:
        print(f"首选根因正确率（onset 后）：{correct}/{len(post)} = {acc:.1%}")
    else:
        print("首选根因正确率：没有 onset 后的事件，无法报（不是 0）")
    print(f"onset 前事件上仍给出根因的比例：{pre_filled}/{len(pre)}"
          + (f" = {pre_rate:.0%}" if pre_rate is not None else "（无 pre 事件）"))
    print(f"排除：非评估集 {excluded['not_in_eval_set']}（pilot / m-* 等）、"
          f"无真值 {excluded['no_ground_truth']}、无诊断 {excluded['no_diagnosis']}、"
          f"无 onset {excluded['no_onset']}")
    if post:
        print("onset 后首选分布：" + "，".join(
            f"{k}×{v}" for k, v in Counter(e["chosen"] or "∅" for e in post).most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
