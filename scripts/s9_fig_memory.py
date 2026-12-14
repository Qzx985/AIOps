#!/usr/bin/env python3
"""scripts/s9_fig_memory.py — 图 7：12 组主实验的峰值显存（验收补充）。

任务书期望结果里写了「同时画每秒完成请求数、每秒输出 token 数和峰值显存」。
S8 的图 6 只画了前两条；峰值显存在 S3 报告里只有一句区间。这里补一张图。

口径与限制（必须写在图上）：
  - 数据来自 `artifacts/mem/<run>.csv`，`nvidia-smi` **200 ms 旁路采样**；
  - 峰值含桌面/其他进程占用（WSL2 与 Windows 共享显存），不是"本服务独占"；
  - 能看趋势，不能归因到单请求 / 单批（报告 §7 缺口 10）。

跑法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s9_fig_memory.py
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import s8_figs as s8  # noqa: E402


def peak(run_id: str) -> float | None:
    p = REPO / "artifacts" / "mem" / f"{run_id}.csv"
    if not p.exists():
        return None
    vals = []
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            vals.append(float(parts[1]))
        except ValueError:
            continue
    return max(vals) if vals else None


def main() -> int:
    runs = s8.main_runs()
    data = []
    for r in runs:
        pk = peak(r["run_id"])
        if pk is not None:
            data.append({**r, "peak": pk})
    if not data:
        raise SystemExit("没有显存采样文件")

    lo = min(d["peak"] for d in data) - 500
    hi = max(d["peak"] for d in data) + 500
    f = s8.Fig(960, 640)
    f.text((60, 24), "图 7　峰值显存：四条曲线贴在一起，显存不是这一轮的区分变量", 16,
           s8.C_TEXT, bold=True)
    box = (110, 100, 880, 450)
    ax = s8.Axes(f, box, (0.9, 3.6), (lo, hi), ytitle="峰值显存 (MiB，nvidia-smi 200 ms 采样)")
    ax.frame(xticks=[1.2, 2.67, 3.0, 3.4], yticks=[20000, 21000, 22000, 23000],
             xfmt="{:.2f}", yfmt="{:,}", xlabel="到达率 (rps)")

    for mix, pol, color, dash, marker in (
        ("short", "fcfs", s8.C_FCFS, None, "dot"),
        ("short", "budget", s8.C_BUDGET, None, "dot"),
        ("mixed", "fcfs", s8.C_FCFS, (7, 4), "square"),
        ("mixed", "budget", s8.C_BUDGET, (7, 4), "square"),
    ):
        pts = sorted([(d["rate"], d["peak"]) for d in data
                      if d["mix"] == mix and d["policy"] == pol])
        off = -0.045 if pol == "fcfs" else 0.045
        cross = [(ax.x(a + off), ax.y(b)) for a, b in pts]
        if len(cross) > 1:
            f.line(cross, color, 2.2, dash)
        for x, y in cross:
            (f.dot if marker == "dot" else f.square)((x, y), 3.4, color)

    s8.legend_swatch(f, 120, 525, "line", s8.C_FCFS, "fcfs ｜ short")
    s8.legend_swatch(f, 320, 525, "line", s8.C_BUDGET, "token 预算 ｜ short")
    s8.legend_swatch(f, 540, 525, "dash", s8.C_FCFS, "fcfs ｜ mixed")
    s8.legend_swatch(f, 740, 525, "dash", s8.C_BUDGET, "token 预算 ｜ mixed")
    main12 = [d for d in data if abs(d["rate"] - 3.4) > 1e-9]
    m_lo = min(d["peak"] for d in main12)
    m_hi = max(d["peak"] for d in main12)
    f.text((60, 565), f"12 组主实验峰值 {m_lo:,.0f}–{m_hi:,.0f} MiB（极差 {m_hi-m_lo:,.0f}）；"
                      f"含 2 组 3.4 rps 补测最高 {hi-500:,.0f}。KV 池钉死 32,256 token 后，"
                      "到达率与策略都不改变峰值。", 10, "#5A5A5A")
    f.text((60, 588), "采样 200 ms，含桌面占用（WSL2 共享显存）：能看趋势，不能归因到单请求/单批。",
           10, "#5A5A5A")
    f.save("fig7_memory.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
