"""打印一个（或几个）run 的协变量表，给人看。

    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s5_show_covariates.py \
        --run-id f-arrival-s101 --run-id f-conc-s101

只读 `requests` / `batches` / `config_changes`，不读 ground truth（B.12）。
存在的理由：归因的说服力全在"每个判定能追到一行协变量"，而人核对这件事
需要一个不夹带打分逻辑的纯表。`--json` 输出可以直接给报告附录。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import attrib  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402


def fmt(v: object) -> str:
    if v is None:
        return "  -  "
    if isinstance(v, bool):
        return " T " if v else " F "
    if isinstance(v, float):
        return f"{v:>5.2f}"
    return f"{v:>5}" if isinstance(v, int) else str(v)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", action="append", required=True)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    spec = attrib.load_spec()
    # (显示名, 协变量键)；cfg_low 与协变量键不同名，显式映射，别在打印逻辑里玩别名
    cols = [("rps比", "rps_ratio"), ("长占比Δpp", "long_share_delta_pp"),
            ("prompt_p95比", "prompt_p95_ratio"), ("批大小比", "batch_size_ratio"),
            ("批token比", "batch_token_p95_ratio"), ("排队p95", "queue_p95"),
            ("并发下调", "config_lowered_recent"), ("窗内无变更", "config_flat")]

    with obsdb.ObsDB() as store:
        for rid in args.run_id:
            feats = attrib.extract_run(store, rid, spec)
            if args.json:
                print(attrib.features_to_json(feats))
                continue
            print(f"\n=== {rid}  policy={feats.policy} mix={feats.prompt_mix} "
                  f"基线窗={feats.baseline_windows} ===")
            print(f"{'窗':>3} {'条数':>5} {'提交':>5} {'残':>2}  " + " ".join(
                f"{name:>11}" for name, _ in cols))
            for w in feats.windows:
                cells = " ".join(f"{fmt(w.cov.get(key)):>11}" for _name, key in cols)
                print(f"{w.index:>3} {w.n_planned:>5} {w.n_submitted:>5} "
                      f"{'~' if w.partial else ' ':>2}  {cells}")
            print("  说明：w0/w1 是基线窗，比值按 fallback=self 恒 1.0；"
                  "「并发下调」= 窗口前 15 s 内有 max_num_seqs 下调")
    return 0


if __name__ == "__main__":
    sys.exit(main())
