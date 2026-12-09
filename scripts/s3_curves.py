"""S3 曲线与表格：到达率–P95 TTFT（长短分开）、吞吐/输出 token、批大小与批内离散度。

只读 DB 与 results/<run_id>/summary.json，不重算指标公式（B.8）：
P50/P95 直接取 summary，吞吐与显存峰值从原始量算，口径写在图注里。

输出（都是交付物，会被提交）：
  results/s3_table.csv    每组一行的数表
  results/s3_curves.html  自包含 SVG 图（不依赖 matplotlib）

跑法：PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_curves.py
"""

from __future__ import annotations

import csv
import html
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

DB = REPO / "artifacts/obs/p1.db"
RESULTS = REPO / "results"

COLORS = {
    ("mixed", "short", "fcfs"): "#c0392b",
    ("mixed", "short", "budget"): "#e67e22",
    ("mixed", "long", "fcfs"): "#8e44ad",
    ("mixed", "long", "budget"): "#2980b9",
    ("short", "short", "fcfs"): "#16a085",
    ("short", "short", "budget"): "#27ae60",
}


def load(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = []
    for d in sorted(RESULTS.glob("m-*/summary.json")):
        s = json.loads(d.read_text(encoding="utf-8"))
        rid = s["run_id"]
        # 吞吐：首到达 -> 末完成（S2 §4.6 的口径，避免 n/时长 被启动与排空污染）
        r = conn.execute(
            "SELECT min(arrived_ns) a, max(finish_ns) f, count(*) n, sum(output_tokens) tok "
            "FROM requests WHERE run_id=? AND is_warmup=0 AND finish_ns IS NOT NULL",
            (rid,)).fetchone()
        span = (r["f"] - r["a"]) / 1e9 if r["f"] and r["a"] else None
        mem = REPO / "artifacts/mem" / f"{rid}.csv"
        peak = None
        if mem.exists():
            vals = [int(x.split(",")[1]) for x in mem.read_text(encoding="utf-8").splitlines()
                    if x.count(",") >= 2]
            peak = max(vals) if vals else None
        rows.append({
            "run_id": rid, "mix": s["prompt_mix"], "policy": s["policy"],
            "rate": s["arrival_rate_rps"], "submitted": s["submitted"],
            "success": s["success"], "counts": s["counts"],
            "short": s["by_class"]["short"], "long": s["by_class"]["long"],
            "batch": s["batches"],
            "throughput_rps": round(r["n"] / span, 2) if span else None,
            "out_tok_per_s": round(r["tok"] / span, 1) if span and r["tok"] else None,
            "peak_mem_mib": peak,
        })
    return rows


def svg_chart(series: list[dict[str, Any]], *, title: str, ylabel: str,
              width: int = 620, height: int = 380) -> str:
    """手绘折线图：点 + 误差棒 + 轴 + 图例。series 每项 {name,color,points:[(x,y,lo,hi)]}。"""
    pad_l, pad_r, pad_t, pad_b = 62, 14, 34, 44
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    xs = [p[0] for s in series for p in s["points"]]
    ys = [p[1] for s in series for p in s["points"]]
    los = [p[2] for s in series for p in s["points"] if p[2] is not None]
    his = [p[3] for s in series for p in s["points"] if p[3] is not None]
    x0, x1 = min(xs) * 0.9, max(xs) * 1.06
    y0, y1 = 0.0, max(ys + his) * 1.12
    if x1 <= x0 or y1 <= y0:
        return "<svg/>"

    def px(x: float) -> float:
        return pad_l + (x - x0) / (x1 - x0) * w

    def py(y: float) -> float:
        return pad_t + h - (y - y0) / (y1 - y0) * h

    out = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img">',
           f'<text x="{pad_l}" y="20" font-size="13" font-weight="600">{html.escape(title)}</text>']
    # 网格与 y 轴刻度
    for i in range(6):
        v = y0 + (y1 - y0) * i / 5
        y = py(v)
        out.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l+w}" y2="{y:.1f}" '
                   f'stroke="#e8e8e8" stroke-width="1"/>')
        out.append(f'<text x="{pad_l-8}" y="{y+4:.1f}" font-size="10" text-anchor="end" '
                   f'fill="#666">{v:.0f}</text>')
    # x 轴刻度（到达率）
    ticks = sorted({round(p[0], 2) for s in series for p in s["points"]})
    for t in ticks:
        x = px(t)
        out.append(f'<line x1="{x:.1f}" y1="{pad_t}" x2="{x:.1f}" y2="{pad_t+h}" '
                   f'stroke="#f0f0f0" stroke-width="1"/>')
        out.append(f'<text x="{x:.1f}" y="{pad_t+h+16}" font-size="10" text-anchor="middle" '
                   f'fill="#666">{t:g}</text>')
    out.append(f'<line x1="{pad_l}" y1="{pad_t+h}" x2="{pad_l+w}" y2="{pad_t+h}" stroke="#999"/>')
    out.append(f'<line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t+h}" stroke="#999"/>')
    out.append(f'<text x="{pad_l+w/2}" y="{height-6}" font-size="11" text-anchor="middle" '
               f'fill="#444">到达率 (rps)</text>')
    out.append(f'<text x="14" y="{pad_t+h/2}" font-size="11" text-anchor="middle" fill="#444" '
               f'transform="rotate(-90 14 {pad_t+h/2})">{html.escape(ylabel)}</text>')

    for s in series:
        pts = sorted(s["points"])
        d = " ".join(f"{'M' if i == 0 else 'L'}{px(p[0]):.1f},{py(p[1]):.1f}"
                     for i, p in enumerate(pts))
        out.append(f'<path d="{d}" fill="none" stroke="{s["color"]}" stroke-width="2"/>')
        for x, y, lo, hi in pts:
            if lo is not None and hi is not None:
                out.append(f'<line x1="{px(x):.1f}" y1="{py(lo):.1f}" x2="{px(x):.1f}" '
                           f'y2="{py(hi):.1f}" stroke="{s["color"]}" stroke-width="1.6" '
                           f'opacity="0.55"/>')
                out.append(f'<line x1="{px(x)-3:.1f}" y1="{py(lo):.1f}" x2="{px(x)+3:.1f}" '
                           f'y2="{py(lo):.1f}" stroke="{s["color"]}" opacity="0.55"/>')
                out.append(f'<line x1="{px(x)-3:.1f}" y1="{py(hi):.1f}" x2="{px(x)+3:.1f}" '
                           f'y2="{py(hi):.1f}" stroke="{s["color"]}" opacity="0.55"/>')
            out.append(f'<circle cx="{px(x):.1f}" cy="{py(y):.1f}" r="3.2" fill="{s["color"]}"/>')
    # 图例
    for i, s in enumerate(series):
        lx, ly = pad_l + 8, pad_t + 12 + i * 15
        out.append(f'<line x1="{lx}" y1="{ly}" x2="{lx+16}" y2="{ly}" stroke="{s["color"]}" '
                   f'stroke-width="2.4"/>')
        out.append(f'<text x="{lx+21}" y="{ly+3.5}" font-size="10" fill="#333">'
                   f'{html.escape(s["name"])}</text>')
    out.append("</svg>")
    return "\n".join(out)


def main() -> int:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = load(conn)
    if not rows:
        raise SystemExit("没有 m-* 的 summary.json")

    g3 = json.loads((RESULTS / "s3_g3.json").read_text(encoding="utf-8"))
    ci = {(c["rate"], c["prompt_mix"], c["class"], p): c[p]
          for c in g3["conditions"] for p in ("fcfs", "budget")}

    # ---- 数表
    with (RESULTS / "s3_table.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["run_id", "mix", "policy", "rate_rps", "submitted", "success",
                    "cls", "n", "ttft_p50_ms", "ttft_p95_ms", "ttft_p99_ms",
                    "queue_wait_p50_ms", "prefill_p50_ms", "prefill_p95_ms",
                    "batch_mean", "fill_ratio", "batch_tok_p50", "batch_tok_p95",
                    "batch_wait_p50_ms", "throughput_rps", "out_tok_per_s", "peak_mem_mib"])
        for r in rows:
            for cls in ("short", "long"):
                x = r[cls]
                if not x["ttft_ms"]["n"]:
                    continue
                w.writerow([r["run_id"], r["mix"], r["policy"], r["rate"],
                            r["submitted"], r["success"], cls, x["ttft_ms"]["n"],
                            x["ttft_ms"]["p50"], x["ttft_ms"]["p95"], x["ttft_ms"]["p99"],
                            x["queue_wait_ms"]["p50"], x["prefill_ms"]["p50"],
                            x["prefill_ms"]["p95"],
                            r["batch"]["size"]["mean"], r["batch"]["fill_ratio"],
                            r["batch"]["sum_prompt_tokens"]["p50"],
                            r["batch"]["sum_prompt_tokens"]["p95"],
                            r["batch"]["max_wait_ms"]["p50"],
                            r["throughput_rps"], r["out_tok_per_s"], r["peak_mem_mib"]])

    # ---- 图 1：P95 TTFT（mixed 长短分开）
    def series_for(mix: str, cls: str, policy: str) -> dict[str, Any] | None:
        pts = []
        for r in rows:
            if r["mix"] != mix or r["policy"] != policy:
                continue
            x = r[cls]
            if not x["ttft_ms"]["n"]:
                continue
            c = ci.get((r["rate"], mix, cls, policy), {})
            pts.append((r["rate"], x["ttft_ms"]["p95"], c.get("lo"), c.get("hi")))
        if not pts:
            return None
        return {"name": f"{mix}/{cls}/{policy}", "color": COLORS[(mix, cls, policy)],
                "points": pts}

    s1 = [s for s in (series_for("mixed", c, p) for c in ("short", "long")
                      for p in ("fcfs", "budget")) if s]
    s2 = [s for s in (series_for("short", "short", p) for p in ("fcfs", "budget")) if s]

    # ---- 图 2：吞吐与输出 token/s
    s3 = []
    for policy, color in (("fcfs", "#c0392b"), ("budget", "#2980b9")):
        pts = [(r["rate"], r["throughput_rps"], None, None) for r in rows
               if r["mix"] == "mixed" and r["policy"] == policy]
        if pts:
            s3.append({"name": f"mixed/{policy} 吞吐", "color": color, "points": pts})

    # ---- 图 3：批大小
    s4 = []
    for policy, color in (("fcfs", "#c0392b"), ("budget", "#2980b9")):
        pts = [(r["rate"], r["batch"]["size"]["mean"], None, None) for r in rows
               if r["mix"] == "mixed" and r["policy"] == policy]
        if pts:
            s4.append({"name": f"mixed/{policy} 批大小", "color": color, "points": pts})

    def table_html() -> str:
        head = ("<tr><th>run</th><th>mix</th><th>policy</th><th>rps</th><th>class</th>"
                "<th>n</th><th>p50</th><th>p95</th><th>qwait p50</th><th>prefill p50/p95</th>"
                "<th>批均值</th><th>批token p50/p95</th><th>吞吐</th><th>峰值显存</th></tr>")
        body = []
        for r in rows:
            for cls in ("short", "long"):
                x = r[cls]
                if not x["ttft_ms"]["n"]:
                    continue
                body.append(
                    f"<tr><td>{r['run_id']}</td><td>{r['mix']}</td><td>{r['policy']}</td>"
                    f"<td>{r['rate']:g}</td><td>{cls}</td><td>{x['ttft_ms']['n']}</td>"
                    f"<td>{x['ttft_ms']['p50']:.0f}</td><td><b>{x['ttft_ms']['p95']:.0f}</b></td>"
                    f"<td>{x['queue_wait_ms']['p50']:.0f}</td>"
                    f"<td>{x['prefill_ms']['p50']:.0f} / {x['prefill_ms']['p95']:.0f}</td>"
                    f"<td>{r['batch']['size']['mean']:.2f}</td>"
                    f"<td>{r['batch']['sum_prompt_tokens']['p50']:.0f} / "
                    f"{r['batch']['sum_prompt_tokens']['p95']:.0f}</td>"
                    f"<td>{r['throughput_rps']:.2f} rps / {r['out_tok_per_s']:.0f} tok/s</td>"
                    f"<td>{r['peak_mem_mib']} MiB</td></tr>")
        return f"<table><thead>{head}</thead><tbody>{''.join(body)}</tbody></table>"

    verdict = g3["verdict"]
    best = max((c for c in g3["conditions"] if c["g3_pass"]),
               key=lambda c: abs(c["diff_pct"]), default=None)
    note = (f"G3 {verdict}：{best['rate']:g} rps / {best['prompt_mix']} / {best['class']}，"
            f"差 {best['diff_pct']:+.1f}%，CI 不重叠" if best else f"G3 {verdict}")
    excl = sorted({c["rate"] for c in g3["conditions"] if c.get("excluded")})
    if excl:
        note += ("；" + "、".join(f"{r:g} rps" for r in excl) +
                 " 为补测档（临界点，conf/g3.yaml 预注册排除，只作定性）")

    doc = f"""<!DOCTYPE html><html lang="zh"><meta charset="utf-8">
<title>S3 主实验曲线</title>
<style>
 body{{font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;margin:24px;color:#222}}
 h1{{font-size:19px;margin:0 0 4px}} .sub{{color:#666;margin-bottom:18px}}
 .grid{{display:grid;grid-template-columns:1fr 1fr;gap:18px}}
 .card{{border:1px solid #e5e5e5;border-radius:8px;padding:10px}}
 table{{border-collapse:collapse;width:100%;font-size:12px;margin-top:18px}}
 th,td{{border-bottom:1px solid #eee;padding:4px 6px;text-align:right}}
 th:first-child,td:first-child{{text-align:left}}
 thead th{{background:#fafafa;font-weight:600}}
 .cap{{color:#666;font-size:12px;margin-top:6px}}
</style>
<h1>S3 主实验：到达率–P95 TTFT、吞吐与批构成</h1>
<div class="sub">12 组，seed 101，90 s/组，<code>batch_target=8</code>，
budget 臂 <code>token_budget=2048</code>；误差棒 = 单 run 内 block bootstrap 95% CI。
{html.escape(note)}</div>
<div class="grid">
 <div class="card">{svg_chart(s1, title="mixed 负载：P95 TTFT（长短分开）", ylabel="P95 TTFT (ms)")}
  <div class="cap">长短分开：同一批里 short 请求被 fcfs 的混合大批拖累，long 请求两版都受自身 prefill 支配。</div></div>
 <div class="card">{svg_chart(s2, title="short 负载：P95 TTFT", ylabel="P95 TTFT (ms)")}
  <div class="cap">short 负载在 1.2–3.0 rps 全程 ~210 ms，未到拐点（容量在 3.0 右侧，未测到）。</div></div>
 <div class="card">{svg_chart(s3, title="mixed 吞吐（首到达→末完成）", ylabel="rps")}
  <div class="cap">吞吐口径同 S2 §4.6；过载组仍 100% success，说明测的是可持续吞吐而非丢弃后的假象。</div></div>
 <div class="card">{svg_chart(s4, title="mixed 批大小", ylabel="条/批")}
  <div class="cap">批大小 ← 队列深度：不接近饱和就没有批，也就没有策略差异。</div></div>
</div>
{table_html()}
<div class="cap">口径：P50/P95 取自 summary（timing.py 唯一出处）；吞吐 = 完成数 /（首到达→末完成）；
峰值显存 = nvidia-smi 200 ms 旁路采样的最大值（不进指标口径）。</div>
</html>"""
    (RESULTS / "s3_curves.html").write_text(doc, encoding="utf-8")
    print(f"写出 {RESULTS/'s3_table.csv'}")
    print(f"写出 {RESULTS/'s3_curves.html'}")
    print(note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
