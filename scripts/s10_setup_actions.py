#!/usr/bin/env python3
"""scripts/s10_setup_actions.py — 为 S10 处置组预置 proposed + approved 行。

对每个处置 run（a-* 902/903 与 h-* 904/905），用**已发生过的同类故障**
（f-conc/f-arrival/f-len s101 的告警）出一份提案，再取逆生成撤销方案，
最后写 approved。执行仍由 `make run` 在 51 s / 81 s 自动做（run.py::apply_action_plan）。

为什么证据 run 不是目标 run：批准必须发生在目标 run 开跑之前（D-38），
所以只能基于历史同类故障；这也是 S7 的做法。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s10_setup_actions.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PY = sys.executable
ACTOR = "human:Qzx985"
SPEC = "4"

EVIDENCE = {
    "conc": "f-conc-s101:service_queue_wait_p95_high:w002",
    "arrival": "f-arrival-s101:service_queue_wait_p95_high:w002",
    "len": "f-len-s101:service_queue_wait_p95_high:w002",
}

INSTR = {
    "conc": "restore_config max_num_seqs=15",
    "arrival": "resize_capacity max_num_seqs=15",
    "len": "isolate_long long_max_num_seqs=4",
}

MAIN_RUNS = ([(f"a-{c}-s{s}", c, s) for c in ("conc", "arrival", "len") for s in (912, 913, 914)]
             + [(f"h-{c}-s{s}", c, s) for c in ("conc", "arrival", "len") for s in (915, 916, 917)])
PILOT_RUNS = ([(f"a-conc-{tag}-s{s}", "conc", s) for tag in ("r267", "r300", "r320")
               for s in (961, 962)]
              + [(f"a-arrival-{tag}-s{s}", "arrival", s) for tag in ("r32", "r335")
                 for s in (963, 964)])
PILOT2_RUNS = [(f"a-arrival-{tag}-s{s}", "arrival", s)
               for tag in ("r30b8", "r32b8") for s in (971, 972, 973)]
PILOT3_RUNS = [(f"a-arrival-{tag}-s{s}", "arrival", s)
               for tag in ("r26b8", "r28b8") for s in (974, 975, 976)]
PILOT4_RUNS = [(f"a-arrival-{tag}-s{s}", "arrival", s)
               for tag in ("r28b6", "r30b6") for s in (977, 978, 979)]


def call(args: list[str]) -> None:
    r = subprocess.run([PY, *args], cwd=REPO, capture_output=True, text=True,
                       env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"})
    if r.returncode != 0:
        raise SystemExit(f"失败：{' '.join(args)}\n{r.stdout[-800:]}\n{r.stderr[-800:]}")
    tail = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    print(f"  ok  {tail}")


def main() -> int:
    import argparse  # noqa: PLC0415

    ap = argparse.ArgumentParser()
    ap.add_argument("--set", dest="which", choices=("main", "pilot", "pilot2", "pilot3", "pilot4"), default="main")
    args = ap.parse_args()
    runs = {"main": MAIN_RUNS, "pilot": PILOT_RUNS, "pilot2": PILOT2_RUNS, "pilot3": PILOT3_RUNS, "pilot4": PILOT4_RUNS}[args.which]
    for rid, cls, _seed in runs:
        print(f"[{rid}]")
        apply_id, undo_id = f"{rid}|apply", f"{rid}|undo"
        instr = f"{EVIDENCE[cls]} {INSTR[cls]}"
        from_val = 8 if args.which in ("pilot2", "pilot3") else (6 if args.which == "pilot4" else 10)
        extra = ["--from", str(from_val)] if cls == "arrival" else []
        call(["scripts/s6_propose.py", instr, "--action-id", apply_id,
              "--write", "--spec-version", SPEC, *extra])
        call(["scripts/s6_propose.py", "--invert-of", apply_id,
              "--invert-to", undo_id, "--write", "--spec-version", SPEC])
        call(["scripts/s6_act.py", "approve", "--action-id", apply_id, "--actor", ACTOR])
        call(["scripts/s6_act.py", "approve", "--action-id", undo_id, "--actor", ACTOR])
    print(f"done: {len(runs)} runs × 2 actions proposed + approved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
