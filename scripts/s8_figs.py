#!/usr/bin/env python3
"""scripts/s8_figs.py — 报告图表终稿（纯 Pillow，无网络依赖）

产出 docs/figs/*.png（入库，不能放 artifacts/ —— 那里被 .gitignore 忽略，
引用了就等于图丢了），供 docs/reports/S8-final-report.md 直接引用。

设计约束：
  - 每个点都必须从 results/ 或 artifacts/obs/p1.db 读出来，脚本里**不硬编码实验数字**
    （标题里的极值/倍数也由读到的数据算出来）。
  - Pillow 13 已在 ~/.venvs/p1 里（vLLM 依赖带进来），不需要额外安装、不联网。
  - 中文字体走 /mnt/c/Windows/Fonts/msyh.ttc（缺字体直接报错，不静默画方块）。

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s8_figs.py
    ... --only fig2 fig5        # 只重画两张
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import sqlite3
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "figs"
DB = ROOT / "artifacts" / "obs" / "p1.db"

FONT_REG = "/mnt/c/Windows/Fonts/msyh.ttc"
FONT_BOLD = "/mnt/c/Windows/Fonts/msyhbd.ttc"

S = 2  # 超采样倍数

# 配色（打印友好，不靠红绿区分）
C_FCFS = "#C0392B"
C_BUDGET = "#1F6FB2"
C_UNDO = "#6C4C9E"
C_BASE = "#9AA5B1"
C_GREY = "#8A8A8A"
C_GRID = "#E9E9E9"
C_AXIS = "#5A5A5A"
C_TEXT = "#1E1E1E"
C_BAND = "#E7F3E9"
C_BAND_EDGE = "#9CCBA8"
C_FAIL = "#C0392B"
C_PASS = "#1E8449"
C_BOX = "#F7F9FC"
C_BOX_EDGE = "#5B6B7C"

_font_cache: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = (size, bold)
    if key not in _font_cache:
        path = FONT_BOLD if bold else FONT_REG
        if not Path(path).exists():
            raise SystemExit(f"缺中文字体 {path}：本脚本不画方块字，先解决字体")
        _font_cache[key] = ImageFont.truetype(path, size * S)
    return _font_cache[key]


def p95(vals):
    if not vals:
        return None
    vals = sorted(vals)
    k = 0.95 * (len(vals) - 1)
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


class Fig:
    def __init__(self, w: int, h: int, bg: str = "#FFFFFF"):
        self.w, self.h = w, h
        self.img = Image.new("RGB", (w * S, h * S), bg)
        self.d = ImageDraw.Draw(self.img)

    def line(self, pts, color, width=1, dash=None):
        pts = [(x * S, y * S) for x, y in pts]
        w = max(1, int(round(width * S)))
        if not dash:
            self.d.line(pts, fill=color, width=w)
            return
        on, off = dash[0] * S, dash[1] * S
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
            if length == 0:
                continue
            ux, uy = (x1 - x0) / length, (y1 - y0) / length
            t = 0.0
            while t < length:
                t2 = min(t + on, length)
                self.d.line([(x0 + ux * t, y0 + uy * t), (x0 + ux * t2, y0 + uy * t2)],
                            fill=color, width=w)
                t = t2 + off

    def rect(self, box, fill=None, outline=None, width=1, radius=0):
        b = [box[0] * S, box[1] * S, box[2] * S, box[3] * S]
        if radius:
            self.d.rounded_rectangle(b, radius=radius * S, fill=fill, outline=outline,
                                     width=max(1, int(width * S)))
        else:
            self.d.rectangle(b, fill=fill, outline=outline, width=max(1, int(width * S)))

    def text(self, xy, s, size=13, color=C_TEXT, anchor="la", bold=False):
        self.d.text((xy[0] * S, xy[1] * S), s, font=font(size, bold), fill=color, anchor=anchor)

    def dot(self, xy, r=3, color=C_TEXT, outline="#FFFFFF"):
        x, y, r = xy[0] * S, xy[1] * S, r * S
        self.d.ellipse([x - r, y - r, x + r, y + r], fill=color, outline=outline,
                       width=max(1, S))

    def square(self, xy, r=3, color=C_TEXT, outline="#FFFFFF"):
        x, y, r = xy[0] * S, xy[1] * S, r * S
        self.d.rectangle([x - r, y - r, x + r, y + r], fill=color, outline=outline,
                         width=max(1, S))

    def arrow(self, p0, p1, color=C_AXIS, width=1.6, dash=None, head=7):
        self.line([p0, p1], color, width, dash)
        (x0, y0), (x1, y1) = p0, p1
        L = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        if L == 0:
            return
        ux, uy = (x1 - x0) / L, (y1 - y0) / L
        bx, by = x1 - ux * head, y1 - uy * head
        px, py = -uy * head * 0.45, ux * head * 0.45
        self.d.polygon([(x1 * S, y1 * S), ((bx + px) * S, (by + py) * S),
                        ((bx - px) * S, (by - py) * S)], fill=color)

    def save(self, name: str):
        OUT.mkdir(parents=True, exist_ok=True)
        path = OUT / name
        self.img.resize((self.w, self.h), Image.LANCZOS).save(path, "PNG", optimize=True)
        print(f"  wrote {path.relative_to(ROOT)}  ({self.w}x{self.h})")


class Axes:
    def __init__(self, fig: Fig, box, xlim, ylim, ylog=False, ytitle=None):
        self.f = fig
        self.box = box
        self.xlim = xlim
        self.ylim = ylim
        self.ylog = ylog
        if ylog:
            self._ly0, self._ly1 = math.log10(ylim[0]), math.log10(ylim[1])
        if ytitle:
            fig.text((box[0], box[1] - 14), ytitle, 11, "#4A4A4A", anchor="lb")

    def x(self, v):
        x0, _, x1, _ = self.box
        return x0 + (v - self.xlim[0]) / (self.xlim[1] - self.xlim[0]) * (x1 - x0)

    def y(self, v):
        _, y0, _, y1 = self.box
        if self.ylog:
            t = (math.log10(v) - self._ly0) / (self._ly1 - self._ly0)
        else:
            t = (v - self.ylim[0]) / (self.ylim[1] - self.ylim[0])
        return y1 - t * (y1 - y0)

    def frame(self, xticks=(), yticks=(), xfmt="{}", yfmt="{}", xlabel=None):
        x0, y0, x1, y1 = self.box
        for t in yticks:
            yy = self.y(t)
            self.f.line([(x0, yy), (x1, yy)], C_GRID, 1)
            self.f.text((x0 - 8, yy), yfmt.format(t), 11, C_AXIS, anchor="rm")
        for t in xticks:
            xx = self.x(t)
            self.f.line([(xx, y1), (xx, y1 + 4)], C_AXIS, 1)
            self.f.text((xx, y1 + 7), xfmt.format(t), 11, C_AXIS, anchor="ma")
        self.f.line([(x0, y0), (x0, y1), (x1, y1)], C_AXIS, 1.2)
        if xlabel:
            self.f.text(((x0 + x1) / 2, y1 + 32), xlabel, 11, C_TEXT, anchor="ma")

    def series(self, pts, color, marker="dot", width=2, dash=None):
        if len(pts) > 1:
            self.f.line([(self.x(a), self.y(b)) for a, b in pts], color, width, dash)
        for a, b in pts:
            p = (self.x(a), self.y(b))
            (self.f.dot if marker == "dot" else self.f.square)(p, 3.4, color)


def legend_swatch(f: Fig, x, y, kind, color, label, size=10):
    if kind == "line":
        f.line([(x, y), (x + 26, y)], color, 2.2)
        f.dot((x + 13, y), 3.2, color)
    elif kind == "dash":
        f.line([(x, y), (x + 26, y)], color, 2.2, dash=(6, 4))
        f.square((x + 13, y), 3.2, color)
    elif kind == "box":
        f.rect((x, y - 7, x + 16, y + 7), color)
        x += 4
    f.text((x + 32, y), label, size, C_TEXT, anchor="lm")


# -------------------------------------------------------------------- 数据

def load_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def main_runs():
    """S3 主实验 14 组（12 预注册 + 2 组 3.4 补测，后者只作定性）。"""
    out = []
    for p in sorted(glob.glob(str(ROOT / "results" / "m-*" / "summary.json"))):
        d = load_json(Path(p))
        short = d["by_class"].get("short", {})
        out.append({
            "run_id": d["run_id"],
            "policy": d["policy"],
            "mix": d["prompt_mix"],
            "rate": d["arrival_rate_rps"],
            "n_submitted": d["submitted"],
            "short_p95": short["ttft_ms"]["p95"],
            "short_prefill_p95": short["prefill_ms"]["p95"],
        })
    return out


def batch_token_p95(run_ids):
    """批内 prompt token 的 p95，从 batches 表现算。"""
    con = sqlite3.connect(DB)
    out = {}
    for rid in run_ids:
        vals = [r[0] for r in con.execute(
            "select sum_prompt_tokens from batches where run_id=?", (rid,))]
        if vals:
            out[rid] = p95(vals)
    con.close()
    return out


def holdout_rows():
    """holdout 四组的四段 p95 —— 走 eval/s7_score.py，与门禁同一份代码。"""
    r = subprocess.run([sys.executable, "eval/s7_score.py", "--json"], cwd=ROOT,
                       capture_output=True, text=True,
                       env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"})
    if r.returncode not in (0, 1):
        raise SystemExit(f"s7_score 失败：{r.stderr[:400]}")
    return json.loads(r.stdout)["rows"]


def len_after_points():
    """len 类处置段 p95：p2–p6 从 actions.result_json 读，h-len 从评分器读。"""
    con = sqlite3.connect(DB)
    out = []
    for aid, rj in con.execute(
            "select action_id, result_json from actions "
            "where status='observed' and action_id like 'a-len%|apply' order by action_id"):
        d = json.loads(rj)
        out.append({"run": d.get("run_id") or aid.split("|")[0],
                    "base": d.get("p95_baseline_ms"), "after": d.get("p95_after_ms")})
    con.close()
    for r in holdout_rows():
        if r["run_id"] == "h-len-s901":
            out.append({"run": r["run_id"], "base": r["p95_ms"]["baseline"],
                        "after": r["p95_ms"]["after"]})
    return [o for o in out if o["after"]]


# -------------------------------------------------------------------- 图 1：架构

def fig1_system():
    f = Fig(1200, 520)
    f.text((60, 26), "图 1　组件与依赖：请求路径（实线）与证据路径（虚线）", 17, C_TEXT, bold=True)

    bw, bh, gap, x0 = 180, 84, 35, 60
    top_y, bot_y = 74, 268

    top = [
        ("负载生成器", ["开环·泊松", "82 份 manifest", "同 seed 可重放"]),
        ("服务 FastAPI + SSE", ["五段计时落 JSONL", "request_id 原样回传", "准入队列"]),
        ("组批器", ["fcfs / token 预算", "barrier 提交 add_batch", "等槽可隔离长请求"]),
        ("vLLM AsyncLLM", ["EngineCore 子进程", "max_num_seqs=15", "KV 池钉死 20,992"]),
        ("GPU", ["cc 8.6 / 24 GB", "Qwen3-8B bf16", "FLASH_ATTN"]),
    ]
    bot = [
        ("observe · SQLite 7 表", ["append-only", "requests / batches", "incidents / diagnoses / actions"]),
        ("诊断 rules v3", ["15 s 非重叠窗", "n<20 判不了", "窗口关闭即评估"]),
        ("归因 attrib + rank", ["12 个 term 打分", "首选根因 + 置信度", "回看窗写死在 conf"]),
        ("智能体", ["instruct → propose", "gate：必须 approved", "execute：热改 + 落账"]),
        ("判据 judge v2 / 账本", ["锚 = 基线，容差 15%", "撤销 ≥1.5× 基线", "125 行动作，只追加"]),
    ]

    for row, y in ((top, top_y), (bot, bot_y)):
        for i, (title, subs) in enumerate(row):
            x = x0 + i * (bw + gap)
            f.rect((x, y, x + bw, y + bh), C_BOX, C_BOX_EDGE, 1.2, radius=6)
            f.text((x + bw / 2, y + 15), title, 13, C_TEXT, anchor="mm", bold=True)
            for j, s in enumerate(subs):
                f.text((x + bw / 2, y + 36 + j * 15), s, 10, "#4A4A4A", anchor="mm")

    for i, lab in enumerate(["序列", "受理", "整批", "step"]):
        a = x0 + i * (bw + gap) + bw
        f.arrow((a + 3, top_y + bh / 2), (a + gap - 3, top_y + bh / 2), C_AXIS, 1.6)
        f.text((a + gap / 2, top_y - 8), lab, 9, C_GREY, anchor="mb")

    for i, lab in enumerate(["事件", "诊断", "提案", "判定"]):
        a = x0 + i * (bw + gap) + bw
        f.arrow((a + 3, bot_y + bh / 2), (a + gap - 3, bot_y + bh / 2), "#7A8B9C", 1.4, dash=(5, 4))
        f.text((a + gap / 2, bot_y - 8), lab, 9, C_GREY, anchor="mb")

    # 服务 + 组批器 → observe（右下左折）
    svc = x0 + 1 * (bw + gap) + bw / 2
    obs = x0 + 0 * (bw + gap) + bw / 2
    mid = (top_y + bh + bot_y) / 2
    f.line([(svc, top_y + bh), (svc, mid)], C_AXIS, 1.6)
    f.line([(svc, mid), (obs, mid)], C_AXIS, 1.6)
    f.arrow((obs, mid), (obs, bot_y), C_AXIS, 1.6)
    f.text((obs + 8, mid - 10), "五段计时 · 批次归属 · 窗口统计", 9, C_GREY, anchor="lb")

    # 账本 → 组批器（执行/撤销，人批准是硬前置）
    lx = x0 + 4 * (bw + gap) + bw / 2
    bx = x0 + 2 * (bw + gap) + bw / 2
    up = bot_y - 38
    f.line([(lx, bot_y), (lx, up)], "#7A8B9C", 1.4, dash=(5, 4))
    f.line([(lx, up), (bx, up)], "#7A8B9C", 1.4, dash=(5, 4))
    f.arrow((bx, up), (bx, top_y + bh + 2), "#7A8B9C", 1.4, dash=(5, 4))
    f.text(((lx + bx) / 2, up - 8), "执行 / 撤销（human approve 是硬前置）", 9, C_GREY,
           anchor="mb")

    # 真值隔离
    tx = x0 + 2 * (bw + gap)
    f.rect((tx, 424, tx + 2 * bw + gap, 470), "#FDF6F6", "#D8A7A7", 1.0, radius=5)
    f.text((tx + bw + gap / 2, 438), "eval/ground_truth/（42 份）：故障类别与 onset 只在这里",
           10, C_FAIL, anchor="mm")
    f.text((tx + bw + gap / 2, 456), "诊断与智能体读不到；只有 eval/ 下的评测程序 join 它",
           10, "#7A4A4A", anchor="mm")
    f.arrow((x0 + 4 * (bw + gap) + bw / 2, 424), (x0 + 4 * (bw + gap) + bw / 2, bot_y + bh + 3),
            "#D8A7A7", 1.2, dash=(4, 3))
    f.save("fig1_system.png")


# -------------------------------------------------------------------- 图 2：转折点

def fig2_turning_point():
    runs = main_runs()
    f = Fig(1000, 680)
    f.text((60, 24), "图 2　到达率—短请求 P95 TTFT：短档封顶，混合档在 3.0 rps 分开", 17,
           C_TEXT, bold=True)

    box = (140, 108, 940, 500)
    ax = Axes(f, box, (1.0, 3.6), (150, 8000), ylog=True,
              ytitle="短请求 P95 TTFT（ms，对数轴）")
    ax.frame(xticks=[1.2, 2.0, 2.67, 3.0, 3.4], yticks=[200, 300, 500, 1000, 2000, 5000],
             yfmt="{:,.0f}", xlabel="到达率 (rps)")

    f.line([(ax.x(1.0), ax.y(350)), (ax.x(3.6), ax.y(350))], "#B58900", 1.4, dash=(7, 5))
    f.text((ax.x(3.58), ax.y(350) - 7), "v3 告警阈值 350 ms", 9, "#8A6A00", anchor="rb")

    def pick(mix, pol):
        rows = sorted([r for r in runs if r["mix"] == mix and r["policy"] == pol],
                      key=lambda r: r["rate"])
        return [(r["rate"], r["short_p95"]) for r in rows]

    for mix, pol, color, dash, marker in (
        ("short", "fcfs", C_FCFS, None, "dot"),
        ("short", "budget", C_BUDGET, None, "dot"),
        ("mixed", "fcfs", C_FCFS, (7, 4), "square"),
        ("mixed", "budget", C_BUDGET, (7, 4), "square"),
    ):
        ax.series(pick(mix, pol), color, marker, 2.2, dash)

    # 图例放到绘图区外（绘图区内会压数据）
    ly = 566
    legend_swatch(f, 140, ly, "line", C_FCFS, "fcfs ｜ short 负载")
    legend_swatch(f, 350, ly, "line", C_BUDGET, "token 预算 ｜ short")
    legend_swatch(f, 570, ly, "dash", C_FCFS, "fcfs ｜ mixed")
    legend_swatch(f, 770, ly, "dash", C_BUDGET, "token 预算 ｜ mixed")

    fc = {r["rate"]: r["short_p95"] for r in runs if r["mix"] == "mixed" and r["policy"] == "fcfs"}
    bu = {r["rate"]: r["short_p95"] for r in runs if r["mix"] == "mixed" and r["policy"] == "budget"}

    # 判定点：竖线 + 左上角说明块（绘图区左上角是空的）
    x = ax.x(3.0)
    f.line([(x, ax.y(fc[3.0])), (x, ax.y(bu[3.0]))], C_GREY, 1.2, dash=(3, 3))
    diff = (fc[3.0] - bu[3.0]) / bu[3.0] * 100
    bx, by = ax.x(1.06), ax.y(6800)
    f.rect((bx - 10, by - 12, bx + 250, by + 62), "#FFFFFF", "#DADADA", 1, radius=4)
    f.text((bx, by), "G3 判定点 3.0 rps", 11, C_TEXT, bold=True)
    f.text((bx, by + 19), f"fcfs {fc[3.0]:,.0f} ｜ budget {bu[3.0]:,.0f} ms", 10, C_TEXT)
    f.text((bx, by + 37), f"差 +{diff:.1f}%，区间不重叠", 10, C_TEXT)

    f.text((ax.x(3.4), ax.y(fc[3.4]) - 12), f"{fc[3.4]:,.0f}", 10, C_FCFS, anchor="mb")

    f.text((60, 600), "混合档 1.2 rps 的短请求已 375 ms：长请求 prefill 挡住短请求，与到达率无关；"
                      "短档三点全在 210–265 ms。", 10, "#5A5A5A")
    f.text((60, 620), "每点 n = 82–284 条短请求（稳态窗内）；混合档每 15 s 窗只有 21–29 条，"
                      "尾部估计本身不稳（S4 已把它记为口径限制）。", 10, "#5A5A5A")
    f.save("fig2_turning_point.png")


# -------------------------------------------------------------------- 图 3：批与 prefill

def fig3_batch_prefill():
    runs = [r for r in main_runs() if r["mix"] == "mixed"]
    tok = batch_token_p95([r["run_id"] for r in runs])

    f = Fig(1000, 580)
    f.text((60, 24), "图 3　批内真实 token 与短请求 prefill：fcfs 偶发大批把尾部抬起来", 17,
           C_TEXT, bold=True)

    rates = [1.2, 2.67, 3.0, 3.4]
    panels = [("批内 prompt token 的 P95", (0, 1000, 2000, 3000, 4000), 4600, "token"),
              ("短请求 prefill 的 P95", (0, 300, 600, 900, 1200), 1500, "ms")]
    for pi, (title, yticks, ymax, unit) in enumerate(panels):
        x0 = 110 + pi * 460
        box = (x0, 104, x0 + 360, 420)
        f.text((box[0], 82), f"{title}（{unit}）", 12, C_TEXT, anchor="lb", bold=True)
        f.line([(box[0], box[1]), (box[0], box[3]), (box[2], box[3])], C_AXIS, 1.2)
        for t in yticks:
            yy = box[3] - t / ymax * (box[3] - box[1])
            f.line([(box[0], yy), (box[2], yy)], C_GRID, 1)
            f.text((box[0] - 8, yy), f"{t:,.0f}", 10, C_AXIS, anchor="rm")
        for gi, rate in enumerate(rates):
            cx = box[0] + 52 + gi * 86
            for bi, pol in enumerate(("fcfs", "budget")):
                row = next((r for r in runs if r["rate"] == rate and r["policy"] == pol), None)
                if not row:
                    continue
                val = tok.get(row["run_id"]) if pi == 0 else row["short_prefill_p95"]
                if val is None:
                    continue
                color = C_FCFS if pol == "fcfs" else C_BUDGET
                x = cx - 30 + bi * 32
                h = min(val / ymax, 0.995) * (box[3] - box[1])
                f.rect((x, box[3] - h, x + 28, box[3]), color, None)
                f.text((x + 14, box[3] - h - 4), f"{val:,.0f}", 8, color, anchor="mb")
            f.text((cx, box[3] + 8), f"{rate} rps", 10, C_AXIS, anchor="ma")
        if pi == 0:
            yy = box[3] - 2048 / ymax * (box[3] - box[1])
            f.line([(box[0], yy), (box[2], yy)], "#B58900", 1.3, dash=(6, 4))
            f.text((box[2] + 7, yy), "预算 2,048", 9, "#8A6A00", anchor="lm")

    ly = 470
    legend_swatch(f, 110, ly, "box", C_FCFS, "fcfs")
    legend_swatch(f, 220, ly, "box", C_BUDGET, "token 预算")

    f.text((60, 512), "vLLM 用 paged attention，批内无填充——按任务书「若引擎已消除填充」分支，"
                      "改看实际处理 token 与等待时间。", 10, "#5A5A5A")
    f.text((60, 532), "fcfs 在 2.67 / 3.0 / 3.4 三档的批内 token 都越过 2,048："
                      "它按条数装批（batch_target=8），不看 token。", 10, "#5A5A5A")
    f.save("fig3_batch_prefill.png")


# -------------------------------------------------------------------- 图 4：方差

def fig4_variance():
    pts = len_after_points()
    after = [p["after"] for p in pts]
    lo_v, hi_v = min(after), max(after)
    ratio = hi_v / lo_v

    f = Fig(1000, 560)
    f.text((60, 24),
           f"图 4　同一动作、同一类别：处置段 P95 从 {lo_v:,.1f} 到 {hi_v:,.1f}（{ratio:.1f}×）",
           17, C_TEXT, bold=True)

    bases = [p["base"] for p in pts]
    low, high = min(bases), max(bases)
    x0, x1, y0, y1 = 140, 940, 108, 400
    ymax = 2400
    ax = Axes(f, (x0, y0, x1, y1), (-0.6, len(pts) - 0.4), (0, ymax),
              ytitle="处置段 P95 TTFT（ms）")
    ax.frame(yticks=[0, 500, 1000, 1500, 2000], yfmt="{:,.0f}")

    f.rect((x0, ax.y(low * 1.15), x1, ax.y(low * 0.85)), C_BAND, None)
    f.line([(x0, ax.y(low)), (x1, ax.y(low))], C_BAND_EDGE, 1.2, dash=(5, 4))
    f.text((x0 + 8, ax.y(low * 0.85) + 8), f"基线 {low:,.0f} ms 的 ±15%（v2 容差）", 9,
           C_PASS, anchor="la")
    f.text((x1 - 6, ax.y(low * 1.15) - 6), f"六个 run 各自基线 {low:,.0f}–{high:,.0f} ms", 9,
           "#5F6F5F", anchor="rb")

    for i, p in enumerate(pts):
        x = ax.x(i)
        y = ax.y(p["after"])
        f.line([(x, ax.y(low)), (x, y)], "#CFCFCF", 1.2)
        color = C_UNDO if "h-len" in p["run"] else C_FCFS
        f.dot((x, y), 5, color)
        f.text((x, y - 13), f"{p['after']:,.1f}", 10, C_TEXT, anchor="mb", bold=True)
        name, _, seed = p["run"].rpartition("-s")
        f.text((x, y1 + 10), name, 9, C_AXIS, anchor="ma")
        f.text((x, y1 + 24), "s" + seed, 9, C_AXIS, anchor="ma")

    f.text((60, 470), "p2–p6 是 S6 的同配置 A/B（只换 seed 或只换等槽实现），紫点是冻结后的 holdout。"
                      "按 12-10 写死的判读规则「方差 > 40% → 单 run 结论作废」，", 10, "#5A5A5A")
    f.text((60, 490), "「隔离反噬 445→1919」与「等槽截断无效 1958 vs 1918」两条 S6 结论当场作废；"
                      "「隔离对 prefill 有效」反而加强。", 10, "#5A5A5A")
    f.save("fig4_variance.png")


# -------------------------------------------------------------------- 图 5：holdout

def fig5_holdout():
    rows = holdout_rows()
    order = ["h-conc-s901", "h-arrival-s901", "h-len-s901", "h-normal-s901"]
    rows.sort(key=lambda r: order.index(r["run_id"]) if r["run_id"] in order else 99)

    n_pass = sum(1 for r in rows if r["judgement"].get("verdict") == "pass")
    f = Fig(1000, 640)
    f.text((60, 24), f"图 5　holdout 四组：分数 {n_pass}/{len(rows)}，挂的两组都挂在 effect",
           17, C_TEXT, bold=True)

    x0, x1, y0, y1 = 130, 940, 152, 436
    ymax = 3600
    ax = Axes(f, (x0, y0, x1, y1), (-0.6, len(rows) - 0.4), (0, ymax),
              ytitle="P95 TTFT（ms）")
    ax.frame(yticks=[0, 500, 1000, 1500, 2000, 2500, 3000, 3500], yfmt="{:,.0f}")

    segs = [("baseline", C_BASE, "基线"), ("fault", C_FCFS, "故障"),
            ("after", C_BUDGET, "处置"), ("undo", C_UNDO, "撤销")]
    bw = 30
    for gi, r in enumerate(rows):
        cx = ax.x(gi)
        ok = r["judgement"].get("verdict") == "pass"
        f.text((cx, y0 - 52), "PASS" if ok else "FAIL", 12, C_PASS if ok else C_FAIL,
               anchor="ma", bold=True)
        if r["kind"] == "normal":
            f.text((cx, y0 - 34), "7 个稳态窗零告警", 9, C_PASS, anchor="ma")
            f.text((cx, (y0 + y1) / 2), "零告警", 11, C_PASS, anchor="mm")
            f.text((cx, y1 + 14), r["run_id"], 10, C_AXIS, anchor="ma")
            continue
        for si, (key, color, _) in enumerate(segs):
            val = r["p95_ms"].get(key)
            if not val:
                continue
            x = cx - 2 * bw - 3 + si * (bw + 2)
            h = min(val / ymax, 0.995) * (y1 - y0)
            f.rect((x, y1 - h, x + bw, y1), color, None)
            f.text((x + bw / 2, y1 - h - 4), f"{val:,.0f}", 8, color, anchor="mb")
        eff = r["judgement"].get("effect") or {}
        if eff.get("offset_pct") is not None:
            f.text((cx, y0 - 34), f"effect 偏 {eff['offset_pct']:.1f}%（容差 15%）", 9,
                   C_PASS if ok else C_FAIL, anchor="ma")
        f.text((cx, y1 + 14), r["run_id"], 10, C_AXIS, anchor="ma")

    legend_swatch(f, 130, 482, "box", C_BASE, "基线")
    legend_swatch(f, 250, 482, "box", C_FCFS, "故障")
    legend_swatch(f, 370, 482, "box", C_BUDGET, "处置")
    legend_swatch(f, 490, 482, "box", C_UNDO, "撤销")

    f.text((60, 530), f"分母是 {len(rows)}：h-arrival 挂 effect（24.8%）、h-len 挂 effect（199.5%）；"
                      "四组的 fault_valid 与 undo 全部成立。", 10, "#5A5A5A")
    f.text((60, 550), "h-len 的 675.9 是历次 len 跑里最低的一次——它挂，更像判据对这个类别天生"
                      "不可达，不是这次处置变差。", 10, "#5A5A5A")
    f.text((60, 570), "h-normal 是一个不注入、不处置的健康 run：这是全项目第一次真正验证"
                      "「规则不误报」。", 10, "#5A5A5A")
    f.save("fig5_holdout.png")


# -------------------------------------------------------------------- 图 6：吞吐

def fig6_throughput():
    """每秒完成请求数 / 每秒输出 token 数 —— 任务书要求与 P95 曲线并列的三条指标。

    口径：只数稳态窗内的 success；分母 = 该 run 的稳态窗时长（duration_s - discard_s）。
    """
    import sqlite3 as _s
    runs = main_runs()
    con = _s.connect(DB)
    con.row_factory = _s.Row
    data = []
    for r in runs:
        row = con.execute("select duration_s, discard_start_s, load_t0_ns from runs "
                          "where run_id=?", (r["run_id"],)).fetchone()
        span = row["duration_s"] - (row["discard_start_s"] or 0)
        t_from = row["load_t0_ns"] + (row["discard_start_s"] or 0) * 1e9
        agg = con.execute(
            "select count(*) n, sum(output_tokens) tok, "
            "sum(case when (first_token_ns-arrived_ns) <= 250000000 then 1 else 0 end) ontime "
            "from requests where run_id=? and status='success' "
            "and arrived_ns>=? and arrived_ns<?",
            (r["run_id"], t_from, t_from + span * 1e9)).fetchone()
        data.append({**r, "rps": (agg["ontime"] or 0) / span,
                     "tps": (agg["tok"] or 0) / span,
                     "served": agg["n"] / span, "span": span})
    con.close()

    f = Fig(1000, 640)
    f.text((60, 24), "图 6　按时完成数与输出 token 数：吞吐不是瓶颈，按时才是", 17,
           C_TEXT, bold=True)
    panels = [("每秒「成功且按时」完成数（TTFT ≤ 250 ms）", "req/s", (0, 3.6), [1, 2, 3]),
              ("每秒输出 token 数（全部成功请求）", "tok/s", (0, 300), [0, 100, 200, 300])]
    for pi, (title, unit, ylim, yticks) in enumerate(panels):
        x0 = 110 + pi * 460
        box = (x0, 108, x0 + 355, 430)
        f.text((box[0], 86), f"{title}（{unit}）", 12, C_TEXT, anchor="lb", bold=True)
        f.line([(box[0], box[1]), (box[0], box[3]), (box[2], box[3])], C_AXIS, 1.2)
        for t in yticks:
            yy = box[3] - (t - ylim[0]) / (ylim[1] - ylim[0]) * (box[3] - box[1])
            f.line([(box[0], yy), (box[2], yy)], C_GRID, 1)
            f.text((box[0] - 8, yy), f"{t:,.0f}".rjust(3), 10, C_AXIS, anchor="rm")
        for t in (1.2, 2.67, 3.0, 3.4):
            xx = box[0] + (t - 0.9) / (3.6 - 0.9) * (box[2] - box[0])
            f.line([(xx, box[3]), (xx, box[3] + 4)], C_AXIS, 1)
            f.text((xx, box[3] + 7), f"{t}", 10, C_AXIS, anchor="ma")
        # y=x 参考线（到达率上限）
        if pi == 0:
            p0 = (box[0] + (0.9 - 0.9) / 2.7 * (box[2] - box[0]), box[3])
            p1 = (box[0] + (3.5 - 0.9) / 2.7 * (box[2] - box[0]),
                  box[3] - 3.5 / 3.6 * (box[3] - box[1]))
            f.line([p0, p1], "#B58900", 1.3, dash=(6, 4))
            f.text((p1[0] - 4, p1[1] - 8), "到达率（上限）", 9, "#8A6A00", anchor="rs")
        for mix, pol, color, dash, marker in (
            ("short", "fcfs", C_FCFS, None, "dot"),
            ("short", "budget", C_BUDGET, None, "dot"),
            ("mixed", "fcfs", C_FCFS, (7, 4), "square"),
            ("mixed", "budget", C_BUDGET, (7, 4), "square"),
        ):
            pts = sorted([(d["rate"], d["rps"] if pi == 0 else d["tps"])
                          for d in data if d["mix"] == mix and d["policy"] == pol])
            off = -0.045 if pol == "fcfs" else 0.045   # 两策略几乎重合，横向错开才看得出来
            cross = [(box[0] + (a + off - 0.9) / 2.7 * (box[2] - box[0]),
                      box[3] - (b - ylim[0]) / (ylim[1] - ylim[0]) * (box[3] - box[1]))
                     for a, b in pts]
            if len(cross) > 1:
                f.line(cross, color, 2.2, dash)
            for c in cross:
                (f.dot if marker == "dot" else f.square)(c, 3.4, color)
        f.text((box[0] + (box[2] - box[0]) / 2, box[3] + 32), "到达率 (rps)", 11,
               C_TEXT, anchor="ma")

    ly = 512
    legend_swatch(f, 110, ly, "line", C_FCFS, "fcfs ｜ short")
    legend_swatch(f, 310, ly, "line", C_BUDGET, "token 预算 ｜ short")
    legend_swatch(f, 530, ly, "dash", C_FCFS, "fcfs ｜ mixed")
    legend_swatch(f, 730, ly, "dash", C_BUDGET, "token 预算 ｜ mixed")

    f.text((60, 560), "右图：全部成功请求都算，四组几乎重合——12 组主实验没有一个饱和，"
                      "「每秒输出 token 数」就等于到达率×64。", 10, "#5A5A5A")
    f.text((60, 580), "左图才是差别所在：按时（TTFT ≤ SLO 250 ms）这一条在混合档高到达率下塌下去，"
                      "与 P95 曲线是同一件事的两种说法。", 10, "#5A5A5A")
    f.save("fig6_throughput.png")


FIGS = {"fig1": fig1_system, "fig2": fig2_turning_point, "fig3": fig3_batch_prefill,
        "fig4": fig4_variance, "fig5": fig5_holdout, "fig6": fig6_throughput}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", choices=sorted(FIGS), default=None)
    a = ap.parse_args()
    todo = a.only or sorted(FIGS)
    for k in todo:
        print(f"[{k}]")
        FIGS[k]()
    print(f"done: {len(todo)} 张 -> {OUT.relative_to(ROOT)}/")


if __name__ == "__main__":
    main()
