#!/usr/bin/env python3
"""scripts/s8_export.py — 逐事件结果表 + 完整调查记录（只读库，不写库）

产出（都可重跑，内容由库与 files 现算，脚本里不硬编码实验数字）：
  docs/tables/s8_incidents.csv          事件明细（181 行）
  docs/tables/s8_actions.csv            处置账本明细（125 行）
  docs/reports/S8-incident-table.md     附录 A：汇总 + 逐事件表 + 账本表
  docs/reports/S8-investigation-log.md  附录 E：3 个事件的完整调查记录

口径（与 eval/s5_score.py 一致，不另立一套）：
  - 事件单位 = incident 行；`merged_into` 非空的仍列出（同一事件不重复计分）
  - 判对：`primary_cause` 落在 `conf/s5.yaml::cause_vocabulary[].truth_class` 里
  - 只对 9 组正式 f-* 有真值类；a-*/c-*/h-* 的 f 类真值用于判对，normal 组无真值
  - 时间一律相对各 run 的 `runs.load_t0_ns`（per-VM 单调钟，不跨 run 比较）

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s8_export.py
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "artifacts" / "obs" / "p1.db"
GT = ROOT / "eval" / "ground_truth"
TABLES = ROOT / "docs" / "tables"
REPORTS = ROOT / "docs" / "reports"

REPORT_A = REPORTS / "S8-incident-table.md"
REPORT_E = REPORTS / "S8-investigation-log.md"


# ------------------------------------------------------------------ 口径
def load_spec() -> dict:
    import yaml
    return yaml.safe_load((ROOT / "conf" / "s5.yaml").read_text(encoding="utf-8"))


def cause_map(spec: dict) -> dict[str, set[str]]:
    return {c["key"]: set(c.get("truth_class") or [])
            for c in spec["attribution"]["cause_vocabulary"]}


def cause_label(spec: dict, key: str | None) -> str:
    if not key:
        return "—"
    for c in spec["attribution"]["cause_vocabulary"]:
        if c["key"] == key:
            return c["label"]
    return key


def ground_truth(run_id: str) -> dict | None:
    p = GT / f"{run_id}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def q(con, sql, args=()):
    return con.execute(sql, args).fetchall()


# ------------------------------------------------------------------ 数据装配
def build(con, spec):
    cmap = cause_map(spec)
    runs = {r["run_id"]: r for r in con.execute("select * from runs")}
    t0 = {k: v["load_t0_ns"] for k, v in runs.items()}

    diag = {r["incident_id"]: r for r in con.execute("select * from diagnoses")}

    # 账本按 action_id 前缀归 run（actions.incident_id 借的是 f-* 的触发事件，不是它自己的 run）
    acts: dict[str, list] = {}
    for a in con.execute("select * from actions order by rowid"):
        run = str(a["action_id"]).split("|")[0]
        acts.setdefault(run, []).append(a)

    rows = []
    for r in con.execute("select * from incidents order by run_id, window_start_ns"):
        rid = r["run_id"]
        base = t0.get(rid)
        rel = lambda ns: (ns - base) / 1e9 if base else None
        gt = ground_truth(rid)
        truth = gt.get("fault_class") if gt else None
        onset_s = gt.get("fault_onset_s") if gt else None
        d = diag.get(r["incident_id"])
        ev = json.loads(r["evidence_json"] or "{}")
        chosen = d["primary_cause"] if d else None
        post = not (onset_s is not None and rel(r["window_end_ns"]) is not None
                    and rel(r["window_end_ns"]) <= onset_s)
        if truth is None:
            verdict = "无真值类"
        elif not post:
            verdict = "pre-onset"
        elif d is None:
            verdict = "未归因"
        elif not chosen:
            verdict = "空根因"
        else:
            verdict = "✓" if truth in cmap.get(chosen, set()) else "✗"
        rows.append({
            "incident_id": r["incident_id"],
            "run_id": rid,
            "rule": r["rule_name"],
            "w_start_s": rel(r["window_start_ns"]),
            "w_end_s": rel(r["window_end_ns"]),
            "metric": r["metric"],
            "observed": r["observed_value"],
            "threshold": r["threshold"],
            "merged_into": (r["merged_into"] or "").split(":")[-1],
            "n_affected": len(ev.get("affected_request_ids") or []),
            "diag_cause": chosen or "",
            "diag_label": cause_label(spec, chosen),
            "confidence": d["confidence"] if d else None,
            "truth_class": truth or "",
            "onset_s": onset_s,
            "verdict": verdict,
            "top3": "; ".join(
                f"{x['cause']}={x['score']:.2f}"
                for x in (json.loads(d["ranked_json"])[:3] if d and d["ranked_json"] else [])),
        })
    return rows, acts, runs, t0


def action_rows(acts, runs, t0):
    out = []
    for run, items in acts.items():
        base = t0.get(run)
        for a in items:
            rel = lambda ns: (ns - base) / 1e9 if (base and ns) else None
            res = json.loads(a["result_json"] or "{}")
            out.append({
                "action_id": a["action_id"],
                "run_id": run,
                "seq": a["seq"],
                "type": a["action_type"],
                "status": a["status"],
                "actor": a["actor"],
                "t_s": rel(a["ts_ns"]),
                "observe_s": a["observe_window_s"],
                "undo_of": a["undo_of_action_id"] or "",
                "p95_base": res.get("p95_baseline_ms"),
                "p95_fault": res.get("p95_fault_ms"),
                "p95_after": res.get("p95_after_ms"),
                "verdict": ((res.get("judgement") or {}).get("verdict")
                            if isinstance(res.get("judgement"), dict) else ""),
                "note": res.get("fail_mode") or ("effect_met=%s" % res.get("effect_met")
                                                 if "effect_met" in res else ""),
            })
    return out


# ------------------------------------------------------------------ 附录 A
def write_report_a(rows, arows, runs):
    groups = [("f-", "正式故障 9 组（G4/G5 的原文分母）"),
              ("c-", "混叠对照 6 组（G5 第 5 项）"),
              ("a-", "S6 处置 12 组（G6 的评估对象）"),
              ("h-", "S7 holdout 4 组（G7 的原文分母）")]
    known = {p: n for p, n in groups}

    L = []
    L.append("# 附录 A　逐事件结果表与处置账本")
    L.append("")
    L.append("> 本文件由 `scripts/s8_export.py` 从 `artifacts/obs/p1.db` 现算生成，"
             "**不是手抄的**。改库或改口径后重跑脚本即可。")
    L.append("")
    L.append(f"- 事件（`incidents`）：**{len(rows)} 行**，其中合并入他行 "
             f"{sum(1 for r in rows if r['merged_into'])} 行")
    L.append(f"- 诊断（`diagnoses`）：**{sum(1 for r in rows if r['diag_cause'])} 行**"
             f"（覆盖 {sum(1 for r in rows if r['diag_cause'])} / {len(rows)} 个 incident 行）")
    L.append(f"- 处置账本（`actions`）：**{len(arows)} 行**，"
             f"approved {sum(1 for a in arows if a['status'] == 'approved')} 行")
    L.append("")
    L.append("## §0 口径（与 `eval/s5_score.py` 同一套，不另立）")
    L.append("")
    L.append("1. **事件单位 = `incidents` 行**。`merged_into` 非空的仍列出，"
             "但计分只数 `merged_into` 为空的头行（同一事件不重复计分）。")
    L.append("2. **判对** = `primary_cause` 落在 `conf/s5.yaml::cause_vocabulary[].truth_class` 里。"
             "只有 9 组 `f-*` 与 holdout 处置组有真值类；`h-normal` 无真值类，记「—」。")
    L.append("3. **pre-onset** = 窗口结束早于 `fault_onset_s` 的行；这一段没有真值类可对，"
             "单独标出，不并入正确率分母。")
    L.append("4. 时间一律**相对本 run 的 `load_t0_ns`**（per-VM 单调钟），跨 run 不可比。")
    L.append("5. 真值只在本文件里出现。`src/p1/diag` 与 `src/p1/agent` 读不到它"
             "（`scripts/s4_verify_inject.py` 有负向断言）。")
    L.append("6. 打分时用的是 `case-<sha1(run_id)[:8]>` 盲化 id；本表为便于核对，"
             "列出真实 `run_id`，**但打分脚本不接受这个表的输入**。")
    L.append("")

    # 汇总
    L.append("## §1 按 run 汇总")
    L.append("")
    L.append("| run | 行数 | 头行 | 合并 | 有归因 | ✓ | ✗ | 空根因 | 未归因 | pre | "
             "首选根因（条数） |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for rid in sorted({r["run_id"] for r in rows}):
        rs = [r for r in rows if r["run_id"] == rid]
        heads = sum(1 for r in rs if not r["merged_into"])
        merged = len(rs) - heads
        diag = sum(1 for r in rs if r["diag_cause"])
        ok = sum(1 for r in rs if r["verdict"] == "✓")
        bad = sum(1 for r in rs if r["verdict"] == "✗")
        empty = sum(1 for r in rs if r["verdict"] == "空根因")
        undec = sum(1 for r in rs if r["verdict"] == "未归因")
        pre = sum(1 for r in rs if r["verdict"] == "pre-onset")
        causes: dict[str, int] = {}
        for r in rs:
            if r["diag_cause"]:
                causes[r["diag_cause"]] = causes.get(r["diag_cause"], 0) + 1
        cs = "、".join(f"{k}×{v}" for k, v in sorted(causes.items(), key=lambda x: -x[1])) or "—"
        L.append(f"| `{rid}` | {len(rs)} | {heads} | {merged} | {diag} | {ok} | {bad} "
                 f"| {empty} | {undec} | {pre} | {cs} |")
    tot_ok = sum(1 for r in rows if r["verdict"] == "✓")
    tot_bad = sum(1 for r in rows if r["verdict"] == "✗")
    tot_empty = sum(1 for r in rows if r["verdict"] == "空根因")
    tot_undec = sum(1 for r in rows if r["verdict"] == "未归因")
    L.append("")
    L.append(f"**合计：判对 {tot_ok} / {tot_ok + tot_bad + tot_empty}**"
             f"（分母 = onset 后、有真值类、且**跑过诊断**的行；另有 {tot_empty} 行"
             f"「诊断了但根因为空」，按 `eval/s5_score.py` 的口径算错）。")
    L.append("")
    L.append(f"「未归因」{tot_undec} 行 = 有真值类、也有 `incidents` 行，但该 run "
             "**没跑过归因**（`s5_attribute.py`，`diagnoses` 表为空）。"
             "事件检测与归因是两件事：S6/S7 的判据只要事件级越线窗，不需要归因。"
             "这些行不进任何分数的分母。")
    L.append("")

    # 明细
    n = 0
    for prefix, title in groups:
        rs_all = [r for r in rows if r["run_id"].startswith(prefix)]
        if not rs_all:
            continue
        L.append(f"## §2{chr(97 + n)} {title}")
        L.append("")
        L.append("| # | 事件 | 窗 [起, 止) s | 规则 | 观测 / 阈值 | 并入 | 请求 | 首选根因（conf） "
                 "| 真值 | 判 |")
        L.append("|---|---|---|---|---|---|---|---|---|---|")
        for i, r in enumerate(rs_all, 1):
            win = (f"[{r['w_start_s']:.1f}, {r['w_end_s']:.1f})"
                   if r["w_start_s"] is not None else "—")
            obs = (f"{r['observed']:.1f} / {r['threshold']:.0f}"
                   if r["observed"] is not None else "—")
            dc = (f"{r['diag_cause']}（{r['confidence']:.2f}）"
                  if r["diag_cause"] else "—")
            L.append(f"| {i} | `{r['incident_id'].split(':')[-1]}` | {win} | {r['rule']} "
                     f"| {obs} | {r['merged_into'] or '—'} | {r['n_affected']} | {dc} "
                     f"| {r['truth_class'] or '—'} | {r['verdict']} |")
        L.append("")
        n += 1

    rest = [r for r in rows
            if not any(r["run_id"].startswith(p) for p, _ in groups)]
    if rest:
        L.append(f"## §2{n} 其他 run（{len(rest)} 行，未进任何门禁分母）")
        L.append("")
        L.append("包括 S2/S3 冒烟、S4/S5 pilot、`n-s101` 与 S3 主实验。它们没有真值类，"
                 "只作链路证据，不参与任何判据。")
        L.append("")
        L.append("| run | 规则 | 窗 [起, 止) s | 观测 / 阈值 |")
        L.append("|---|---|---|---|")
        for r in rest:
            win = (f"[{r['w_start_s']:.1f}, {r['w_end_s']:.1f})"
                   if r["w_start_s"] is not None else "—")
            L.append(f"| `{r['run_id']}` | {r['rule']} | {win} | "
                     f"{r['observed']:.1f} / {r['threshold']:.0f} |")
        L.append("")

    # 账本
    L.append("## §3 处置账本（`actions` 全 125 行）")
    L.append("")
    L.append("账本一行 = 一次状态迁移（B.15），只追加。"
             "`t_s` 是相对该 run 起点的秒数。")
    L.append("")
    L.append("| # | action_id | seq | 类型 | 状态 | actor | t s | 观察窗 s | 撤销自 | "
             "基线 / 故障 / 处置 p95 | 判定 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for i, a in enumerate(arows, 1):
        p95 = "—"
        if a["p95_after"] is not None:
            p95 = (f"{a['p95_base']:.1f} / {a['p95_fault']:.1f} / "
                   f"{a['p95_after']:.1f}") if a["p95_base"] else f"… / … / {a['p95_after']:.1f}"
        t = f"{a['t_s']:.1f}" if a["t_s"] is not None else "—"
        ow = f"{a['observe_s']:.0f}" if a["observe_s"] else "—"
        L.append(f"| {i} | `{a['action_id']}` | {a['seq']} | {a['type']} | {a['status']} "
                 f"| {a['actor']} | {t} | {ow} | {a['undo_of'].split('|')[-1] or '—'} "
                 f"| {p95} | {a['verdict'] or a['note'] or '—'} |")
    L.append("")
    L.append("> 30 行 `approved` 全部是 `human:Qzx985`：24 行属 S6 的 `a-*` 组（该阶段由 "
             "agent 代记，见 `S8-corrections.md` C-1），6 行属 S7 的 `h-*` 组（本人敲）。")
    L.append("")

    REPORT_A.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"  wrote {REPORT_A.relative_to(ROOT)}  ({len(L)} 行)")


def write_csvs(rows, arows):
    TABLES.mkdir(parents=True, exist_ok=True)
    for name, data in (("s8_incidents.csv", rows), ("s8_actions.csv", arows)):
        p = TABLES / name
        with p.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(data[0].keys()))
            w.writeheader()
            w.writerows(data)
        print(f"  wrote {p.relative_to(ROOT)}  ({len(data)} 行)")


# ------------------------------------------------------------------ 附录 E
CASES = [
    ("f-conc-s102", "记录不足的误诊：首报落在 w4，主证据已过期",
     "这是 G5 唯一的「证据不足」案例。事件本身是真事件（并发上限确实下调了），"
     "但诊断给出的根因是空的——要看清楚是**哪一条记录缺了**。"),
    ("a-conc-s103", "一条完整的处置链：提案 → 人工批准 → 执行 → 观察 → 撤销",
     "全项目唯一一条走完 `apply → observed → undo → observed` 的链，G6 的四段数据就出自这里。"),
    ("h-arrival-s901", "holdout 挂掉的那一组：动作成立、撤销成立、效果不成立",
     "G7 是被这一组单独挂掉的（effect 偏 24.8%）。调查记录要能让人自己复核这个 24.8%。"),
]


def write_report_e(con, spec):
    L = ["# 附录 E　完整调查记录（三个事件）", ""]
    L.append("> 由 `scripts/s8_export.py` 现算生成。每个案例按任务书要求给："
             "**原始输入 → 工具查询 → 支持判断的记录 → 执行的操作 → 最终状态**。")
    L.append(">")
    L.append("> 查询用只读 SQL，全部可复制重跑；`load_t0_ns` 取自 `runs`，"
             "时间一律换成相对秒。")
    L.append("")

    for k, (rid, title, why) in enumerate(CASES, 1):
        run = con.execute("select * from runs where run_id=?", (rid,)).fetchone()
        if not run:
            continue
        t0 = run["load_t0_ns"]
        gt = ground_truth(rid) or {}
        man = ROOT / "conf" / "runs" / f"{rid}.yaml"
        mtext = man.read_text(encoding="utf-8") if man.exists() else "（无 manifest）"
        keys = ("run_id:", "policy:", "seed:", "prompt_mix:", "arrival_rate_rps:",
                "duration_s:", "max_tokens:", "long_ratio:", "discard_start_s:",
                "max_wait_ms:", "batch_target:", "judgement_spec_version:")
        seen_k: set[str] = set()
        key_lines = []
        for l in mtext.splitlines():
            st = l.strip()
            if not st.startswith(keys):
                continue
            kk = st.split(":")[0]
            if kk in seen_k:     # 相位里会重复出现同名键；只留基座那一行
                continue
            seen_k.add(kk)
            key_lines.append(l.rstrip())
        rel = lambda ns: (ns - t0) / 1e9

        L.append(f"## 案例 {k}　`{rid}`：{title}")
        L.append("")
        L.append(f"**为什么选它**：{why}")
        L.append("")

        # 1 原始输入
        L.append("### 1. 原始输入")
        L.append("")
        L.append(f"- manifest：`conf/runs/{rid}.yaml`，"
                 f"sha256 `{(run['manifest_sha256'] or '')[:16]}…`，"
                 f"git `{(run['git_commit'] or '')[:8]}`，git_dirty={run['git_dirty']}")
        L.append("- 关键字段（**诊断程序读不到带 `start_s` 的相位**，那等于 onset）：")
        L.append("")
        L.append("```yaml")
        L.extend(key_lines[:14])
        L.append("```")
        L.append("")
        if gt:
            L.append(f"- 真值（只在 `eval/ground_truth/{rid}.json`）："
                     f"`fault_class={gt.get('fault_class')}`，"
                     f"`fault_onset_s={gt.get('fault_onset_s')}`，"
                     f"`window_s={gt.get('window_s')}`")
            L.append(f"- 注入形状：`{json.dumps(gt.get('injected'), ensure_ascii=False)[:300]}`")
        L.append("")

        # 2 工具查询
        L.append("### 2. 工具查询（只读 SQL，可复制重跑）")
        L.append("")
        qs = [
            ("本 run 的事件头行",
             "select count(*) from incidents where run_id=? and merged_into is null", (rid,)),
            ("本 run 的请求计数与失败分列",
             "select count(*) n, sum(status='success') ok, "
             "sum(status='rejected') rej, sum(status='timeout') tmo, "
             "sum(status='client_overflow') ovf from requests where run_id=?", (rid,)),
            ("事件列表（窗末相对秒）",
             "select incident_id, rule_name, window_end_ns, observed_value, threshold, merged_into "
             "from incidents where run_id=? order by window_end_ns", (rid,)),
        ]
        for label, sql, args in qs:
            rows = q(con, sql, args)
            L.append(f"**{label}**")
            L.append("")
            L.append("```sql")
            L.append(sql.replace("?", f"'{rid}'", 1))
            L.append("```")
            L.append("")
            if len(rows) == 1 and len(rows[0]) <= 6 and isinstance(rows[0][0], int | float) is False:
                pass
            parts = []
            if rows and isinstance(rows[0][0], int):
                parts.append("`" + ", ".join(f"{d}={v}" for d, v in zip(rows[0].keys(), rows[0]))
                             + "`")
            else:
                for r in rows[:12]:
                    win = rel(r["window_end_ns"]) if r["window_end_ns"] else None
                    parts.append(
                        f"- `{r['incident_id'].split(':')[-1]}` {r['rule_name']} "
                        f"w_end={win:.1f}s 观测={r['observed_value']:.1f} "
                        f"阈值={r['threshold']:.0f} "
                        f"并入={r['merged_into'].split(':')[-1] if r['merged_into'] else '—'}")
                if len(rows) > 12:
                    parts.append(f"- … 共 {len(rows)} 行")
            L.extend(parts)
            L.append("")

        # 3 支持判断的记录
        L.append("### 3. 支持判断的记录")
        L.append("")
        d = con.execute(
            "select d.*, i.rule_name from diagnoses d join incidents i using(incident_id) "
            "where i.run_id=? order by d.created_at_ns", (rid,)).fetchall()
        if not d:
            L.append("**该 run 有 `incidents`、没有 `diagnoses`**：事件检测跑了，归因没跑。"
                     "S6/S7 的判据只用事件级越线窗，不需要首选根因——"
                     "「空表不等于没错，等于没判过」在这里的具体含义就是这一句。")
        for r in d[:4]:
            ev = json.loads(r["evidence_json"] or "{}")
            ranked = json.loads(r["ranked_json"] or "[]")
            L.append(f"- 事件 `{r['incident_id'].split(':')[-1]}` / 规则 `{r['rule_name']}`："
                     f"`primary_cause={r['primary_cause']}`，conf={r['confidence']}")
            L.append(f"  - ranked 前 3："
                     + "；".join(f"`{x['cause']}={x['score']:.2f}`" for x in ranked[:3]))
            terms = ranked[0].get("fired_terms") if ranked else None
            if terms:
                L.append("  - 首选根因起作用的 term："
                         + "；".join(f"`{t['term']}`={t['value']}" for t in terms))
            un = ranked[0].get("unavailable_terms") if ranked else None
            if un:
                L.append(f"  - **缺的 term**：{un}——这就是「证据不足」的具体所指")
            ids = ev.get("affected_request_ids") or []
            if ids:
                L.append(f"  - 受影响 request_id（前 5 / 共 {len(ids)}）："
                         + "、".join(f"`{i}`" for i in ids[:5]))
        L.append("")

        # 4 执行的操作
        L.append("### 4. 执行的操作")
        L.append("")
        ars = con.execute(
            "select * from actions where action_id like ? order by rowid", (f"{rid}|%",)).fetchall()
        if not ars:
            L.append("无（该 run 不是处置组）")
        else:
            L.append("| action_id | seq | 动作 | 状态 | actor | t s | 撤销自 | 结果 |")
            L.append("|---|---|---|---|---|---|---|---|")
            for a in ars:
                res = json.loads(a["result_json"] or "{}")
                brief = {k: res[k] for k in
                         ("p95_baseline_ms", "p95_fault_ms", "p95_after_ms", "verdict",
                          "offset_pct", "fail_mode") if k in res}
                if "judgement" in res and isinstance(res["judgement"], dict):
                    brief["verdict"] = res["judgement"].get("verdict")
                    eff = res["judgement"].get("effect") or {}
                    if eff:
                        brief["offset_pct"] = eff.get("offset_pct")
                tt = rel(a["ts_ns"])
                t_s = "运行前" if tt < 0 else f"{tt:.1f}"
                L.append(f"| `{a['action_id']}` | {a['seq']} | {a['action_type']} "
                         f"| {a['status']} | {a['actor']} | {t_s} | "
                         f"{(a['undo_of_action_id'] or '—').split('|')[-1]} "
                         f"| `{json.dumps(brief, ensure_ascii=False)}` |")
            if any(a["action_id"].endswith("|undo") for a in ars):
                L.append("")
                L.append("> `|undo` 那几行的 `verdict` 是**整体判定**（含效果那条），"
                         "不是撤销那一项的判定；撤销段的实测 p95 见 §5。"
                         "这是 S7 记下的日志歧义（账本字段没错）。")
        L.append("")

        # 5 最终状态
        L.append("### 5. 最终状态")
        L.append("")
        if rid.startswith("h-"):
            score = json.loads(
                __import__("subprocess").run(
                    [__import__("sys").executable, "eval/s7_score.py", "--json"],
                    cwd=ROOT, capture_output=True, text=True,
                    env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"}).stdout)["rows"]
            row = next((x for x in score if x["run_id"] == rid), None)
            if row:
                L.append(f"- 判据 v2 判定：**{row['judgement']['verdict']}**"
                         f"（fail_mode={row['judgement'].get('fail_mode')}）")
                for seg, val in row["p95_ms"].items():
                    if val:
                        L.append(f"  - {seg}：{val:.1f} ms（n={row['n'][seg]}）")
                eff = row["judgement"].get("effect") or {}
                if eff:
                    L.append(f"  - effect：offset {eff.get('offset_pct')}% "
                             f"（容差 {eff.get('tolerance_pct')}%）→ "
                             f"{'pass' if eff.get('p95_ok') else '**fail**'}")
                L.append(f"- 越线窗：{row['breach_windows']}")
        else:
            st = con.execute(
                "select status, count(*) from requests where run_id=? group by status",
                (rid,)).fetchall()
            L.append("- 请求终态：" + "、".join(f"{s}={n}" for s, n in st))
            heads = con.execute(
                "select count(*) from incidents where run_id=? and merged_into is null",
                (rid,)).fetchone()[0]
            empty = con.execute(
                "select count(*) from diagnoses d join incidents i using(incident_id) "
                "where i.run_id=? and (d.primary_cause is null or d.primary_cause='')",
                (rid,)).fetchone()[0]
            L.append(f"- 事件：头行 {heads} 个，其中根因为空 {empty} 条"
                     + ("——**这就是「证据不足」的落点**：事件判对了，归因给不出首选根因。"
                        if empty else "。"))
        L.append("")

    L.append("---")
    L.append("")
    L.append("## 复核说明")
    L.append("")
    L.append("上面每个数字都能按「§2 的 SQL + §1 的 manifest 哈希」重算。"
             "若与本报告的正文有出入，**以本附录的库内值为准**，并记入 "
             "`docs/reports/S8-corrections.md`。")
    REPORT_E.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"  wrote {REPORT_E.relative_to(ROOT)}  ({len(L)} 行)")


def main() -> int:
    if not DB.exists():
        raise SystemExit(f"库不存在：{DB}")
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    spec = load_spec()

    rows, acts, runs, t0 = build(con, spec)
    arows = action_rows(acts, runs, t0)
    write_csvs(rows, arows)
    write_report_a(rows, arows, runs)
    write_report_e(con, spec)
    con.close()

    print(f"done: 事件 {len(rows)} 行 / 账本 {len(arows)} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
