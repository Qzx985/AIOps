#!/usr/bin/env python3
"""client_lag 低到达率探针（S1 第 5 步，G1 第二条判据的补测）。

S0 在 0.5 rps 的 8 个样本里见过一次 5.30 ms 的 client_lag（ADR 0001 D-13），
当时判断是 `asyncio.sleep` 的唤醒抖动。现在的负载器改成"睡到点前 1 ms 再自旋"，
需要实测确认它是否真的把上界压下来了——而且要在**≥30 s 窗口**里测，
不能用 8 个样本的 max 冒充 p99。

做法：起一次服务，跑两组同 seed 的 0.5 rps × 60 s：
  A. spin_us=1000（当前默认）
  B. spin_us=0（纯 sleep，复现 S0 的状态）
只测客户端链路，不写 run 行（没有 manifest，就没有预注册的 run）；
产物落在 artifacts/logs/s1_lagprobe/，和 S0 的标定产物同级。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s1_lag_probe.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from p1.loadgen import open as lg  # noqa: E402
from p1.run import start_service, stop_service, wait_ready  # noqa: E402

OUT = ROOT / "artifacts/logs/s1_lagprobe"
RATE = 0.5
DURATION_S = 60.0
SEED = 101


def lag_stats(results: list[lg.ReqResult]) -> dict:
    lags = [r.client_lag_ms() for r in results if r.client_lag_ms() is not None]
    return {
        "n": len(lags),
        "p50": lg.percentile(lags, 0.50),
        "p95": lg.percentile(lags, 0.95),
        "p99": lg.percentile(lags, 0.99),
        "max": max(lags) if lags else None,
        "over_5ms": sum(1 for v in lags if v > 5.0),
        "over_2ms": sum(1 for v in lags if v > 2.0),
    }


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="只跑这些配置，逗号分隔：sleep,spin1,spin5,spin10")
    ap.add_argument("--duration", type=float, default=DURATION_S)
    args = ap.parse_args()

    configs = [("sleep", 0), ("spin1", 1_000), ("spin5", 5_000), ("spin10", 10_000)]
    if args.only:
        want = {s.strip() for s in args.only.split(",") if s.strip()}
        configs = [c for c in configs if c[0] in want]

    OUT.mkdir(parents=True, exist_ok=True)
    cfg = yaml.safe_load((ROOT / "conf/service/default.yaml").read_text(encoding="utf-8"))
    base = f"http://{cfg['host']}:{cfg['port']}"

    tok = lg.load_tokenizer(str(cfg["model"]))
    pool = lg.PromptPool.build(tok, tokenizer_id=str(cfg["model"]))
    plan = lg.build_plan(seed=SEED, rate=RATE, duration_s=args.duration,
                         pool=pool, prompt_mix="short")

    # 已有结果就合并，不覆盖别的配置（反复调参时不用重跑全部）
    report_path = OUT / "lagprobe.json"
    report: dict = {}
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
    report.update({"rate_rps": RATE, "duration_s": args.duration, "seed": SEED,
                   "plan_sha256": plan.sha256()})
    report.setdefault("runs", {})

    log = ROOT / "artifacts/logs/runs/s1-lagprobe.service.log"
    proc = start_service("conf/service/default.yaml", int(cfg["port"]), log)
    try:
        health = wait_ready(base, proc, log)
        report["startup_seconds"] = health.get("startup_seconds")
        asyncio.run(lg.warmup(base, pool, n=1, max_tokens=8))

        for tag, spin in configs:
            loop = lg.OpenLoop(base, plan, pool, run_id=f"probe-{tag}",
                               max_in_flight=32, spin_us=spin, drain_s=30.0)
            results = asyncio.run(loop.run())
            st = lag_stats(results)
            report["runs"][tag] = {"spin_us": spin, "counts": loop.counts(),
                                   "lag": st, "n": len(results)}
            loop.dump(OUT / f"records-{tag}.jsonl")
            print(f"[{tag:6}] n={st['n']} p50={st['p50']} p95={st['p95']} "
                  f"p99={st['p99']} max={st['max']} >5ms={st['over_5ms']}", flush=True)
    finally:
        stop_service(proc)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")

    for key in ("sleep", "spin1", "spin5", "spin10"):
        if key in report["runs"]:
            lag = report["runs"][key]["lag"]
            print(f"{key:>6}: p95={lag['p95']} p99={lag['p99']} max={lag['max']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
