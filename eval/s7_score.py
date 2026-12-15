"""S7 / G7 打分器 —— holdout 分数。**唯一允许读 ground truth 的地方之一**（AGENT.md B.12）。

## 它判什么

判据来自 `conf/s6_v2.yaml`（v2），不在这里另写一套阈值：`src/p1/agent/judge.py` 是唯一的
判据实现，本文件只负责"取数 → 喂进去 → 把结论排成表"。这一条很重要：
如果打分器自己藏一套阈值，那"门禁按什么判"就有两个答案。

三类 run 分开处理：

  · **处置组**（gt 里有 `remediation`）：判 v2 那三条（故障成立 / 处置有效 / 撤销成立）；
  · **正常组**（gt 里没有 `remediation`）：不注入、不处置，判**误报为 0**；
  · 其它（pilot、作废 run）不参与打分，除非用 `--run-id` 显式点名。

## 它**不**判什么

- **短排队 p95 不进判据**。a-len 同配置两次跑实测差 2.1×（S6-v2 报告 §8），
  拿它做门禁等于用噪声做判决。排队只作为"机制观察"打印，且必须带 N。
- **相对故障段的任何比值**不进门禁（故障段自身相邻窗差 47%~89%）。
- 辅指标（短 prefill、混装批次）**只报不判**：它们是机制证据，不是"处置有效"的定义。

## 三种结论，不许合并

`pass` / `fail` / `not_measured`。**"判不了"不是"不通过"**——S6 把 5 个从没诊断过的 run
读成"判据没成立"，那是把自己没测的东西算成系统的错。

跑法：

    make eval
    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s7_score.py --selftest   # 负例自检（make test 会跑）
    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s7_score.py --run-id a-conc-s101
    PYTHONPATH=src ~/.venvs/p1/bin/python eval/s7_score.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import execute, judge, propose  # noqa: E402
from p1.diag import rules as dg  # noqa: E402
from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402

GT_DIR = REPO / "eval" / "ground_truth"
# S7 的 4 组 holdout 固定名单。S10 也用了 h-*（904/905、915–917…），
# 若继续"扫所有 h-*"，S7 的 2/4 会被 S10 的未跑 GT / 新 pilot 污染。
S7_HOLDOUT = ("h-conc-s901", "h-arrival-s901", "h-len-s901", "h-normal-s901")
PASS, FAIL, NOT_MEASURED, NA = "pass", "fail", "not_measured", "N/A"

# 机制观察（只报不判）。写成常量是为了让"它们不进门禁"这句话有个可检索的落点。
MECHANISM_NOTE = "只报不判：prefill/混装是机制证据，排队 p95 方差 2.1× 不进判据"


# ---------------------------------------------------------------- 取数


def _windows(store: obsdb.ObsDB, run_id: str) -> tuple[list[Any], list[Any]]:
    return execute.series_from_db(store, run_id)


def _mechanism(store: obsdb.ObsDB, run_id: str, wins: list[Any],
               spec: dict) -> dict[str, Any]:
    """处置段的短 prefill / 短排队 / 混装批次。**只报不判**。"""
    by = {w.index: w for w in wins}
    seg = judge.eval_windows(spec, "after")
    if any(i not in by for i in seg):
        return {"note": "处置段窗口不全，机制量算不出"}
    lo, hi = by[seg[0]].start_ns, by[seg[-1]].end_ns
    rows = store.conn.execute(
        "SELECT * FROM requests WHERE run_id=? AND is_warmup=0 "
        "AND planned_ns>=? AND planned_ns<? AND status='success'",
        (run_id, int(lo), int(hi))).fetchall()
    q, pf = [], []
    for r in rows:
        if str(r["prompt_class"]) != "short":
            continue
        d = timing.derive(dict(r))
        q.append(d["queue_wait_ms"])
        pf.append(d["prefill_ms"])
    q = [v for v in q if v is not None]
    pf = [v for v in pf if v is not None]
    # 混装：必须同时限 run_id，否则 batch_id 跨 run 重名会把别的 run 的请求串进来
    brows = store.conn.execute(
        "SELECT b.batch_id AS bid, r.prompt_tokens AS tok "
        "FROM batches b JOIN requests r "
        "  ON r.batch_id=b.batch_id AND r.run_id=b.run_id "
        "WHERE b.run_id=? AND r.is_warmup=0 AND b.submit_ns>=? AND b.submit_ns<?",
        (run_id, int(lo), int(hi))).fetchall()
    by_b: dict[str, list[int]] = {}
    for r in brows:
        by_b.setdefault(str(r["bid"]), []).append(int(r["tok"] or 0))
    mixed = sum(1 for t in by_b.values()
                if any(x > 600 for x in t) and any(x <= 600 for x in t))
    return {
        "short_queue_p95_ms": None if not q else round(timing.pct(q, 0.95), 1),
        "short_prefill_p95_ms": None if not pf else round(timing.pct(pf, 0.95), 1),
        "n_short": len(q),
        "n_batches": len(by_b),
        "mixed_batches": mixed,
        "note": MECHANISM_NOTE,
    }


def score_remediation(store: obsdb.ObsDB, run_id: str, gt: dict,
                      spec: dict) -> dict[str, Any]:
    """处置组：v2 那三条 + 事件。"""
    series, wins = _windows(store, run_id)
    seg = spec["timeline"]["segments"]
    evalw = {k: judge.eval_windows(spec, k) for k in seg}
    p95 = {k: execute.p95_of(series, wins, evalw[k]) for k in seg}
    inc = judge.incident_counts(store, run_id, spec, wins)
    min_n = int(spec["prerequisites"]["min_samples"])
    n = {k: p95[k][1] for k in p95}
    used = ["baseline", "fault", "after", "undo"]
    short = [k for k in used if n[k] < min_n]

    if short:
        res = {"spec_version": 2, "verdict": NOT_MEASURED, "fail_mode": "undersized",
               "reason": f"段内样本不足 {min_n}：{short}"}
    else:
        res = judge.judge_run(
            spec, base_p95=p95["baseline"][0], fault_p95=p95["fault"][0],
            after_p95=p95["after"][0], breach_after=inc["after"]["windows"],
            undo_p95=p95["undo"][0], breach_undo=inc["undo"]["windows"])
    return {
        "run_id": run_id, "kind": "remediation",
        "fault_class": gt.get("fault_class"), "seed": gt.get("seed"),
        "p95_ms": {k: (None if v[0] is None else round(float(v[0]), 1))
                   for k, v in p95.items()},
        "n": n,
        "eval_windows": evalw,
        "breach_windows": {k: v["windows"] for k, v in inc.items()},
        "judgement": res,
        "verdict": res["verdict"], "fail_mode": res.get("fail_mode"),
        "mechanism": _mechanism(store, run_id, wins, spec),
    }


def score_normal(store: obsdb.ObsDB, run_id: str, gt: dict,
                 spec: dict) -> dict[str, Any]:
    """正常组：不注入、不处置。判**误报为 0**。

    这一组不判"处置有效"——没有处置可言。它存在的意义是：
    如果一个"什么都没发生"的 run 也能报出告警，那前面所有事件的判据都要打折。

    **为什么这里不用 `incidents` 表，而是用规则离线重算**：
    `incidents` 是"对已有数据的再解释"，只有跑过 `s4_diagnose` 才有行。
    空表有两种含义——"跑过、没越线"和"从没跑过"，库里分不出来（S6 就栽在这上面）。
    对正常组，我们问的其实是"**这套规则会不会在这个健康 run 上误报**"，
    那是规则的属性，用 `dg.evaluate_run` 现算即可：确定性、不写库、不依赖谁跑过诊断。

    判不了的窗口（样本不足）→ not_measured。"没测到"不算"零误报"。
    """
    series, wins = _windows(store, run_id)
    rules, det = dg.load_rules()
    reports, incidents = dg.evaluate_run(store, run_id, rules, det)
    undecided = [f"{rep.window.index}/{name}"
                 for rep in reports
                 for name, m in rep.metrics.items() if m["verdict"] == "判不了"]
    heads = len([i for i in incidents if not i.merged_into])
    if not reports:
        return {"run_id": run_id, "kind": "normal",
                "fault_class": gt.get("fault_class"), "seed": gt.get("seed"),
                "judgement": {"spec_version": 2, "verdict": NOT_MEASURED,
                              "fail_mode": "not_measured", "reason": "没有可评的窗"},
                "verdict": NOT_MEASURED, "fail_mode": "not_measured"}
    if undecided:
        res = {"spec_version": 2, "verdict": NOT_MEASURED,
               "fail_mode": "undersized",
               "reason": f"有窗口判不了（样本不足）：{len(undecided)} 项，如 {undecided[:2]}"}
    elif heads == 0:
        res = {"spec_version": 2, "verdict": PASS, "fail_mode": None, "event_heads": 0,
               "reason": None}
    else:
        res = {"spec_version": 2, "verdict": FAIL, "fail_mode": None,
               "event_heads": heads,
               "reason": f"正常组触发 {heads} 个事件（误报）："
                         f"{[i.incident_id for i in incidents if not i.merged_into][:3]}"}
    return {
        "run_id": run_id, "kind": "normal",
        "fault_class": gt.get("fault_class"), "seed": gt.get("seed"),
        "windows": len(reports), "undecided": len(undecided),
        "judgement": res, "verdict": res["verdict"], "fail_mode": res.get("fail_mode"),
    }


def score_run(store: obsdb.ObsDB, run_id: str, gt: dict, spec: dict) -> dict[str, Any]:
    if gt.get("remediation"):
        return score_remediation(store, run_id, gt, spec)
    return score_normal(store, run_id, gt, spec)


# ---------------------------------------------------------------- 汇总


def discover_gt(gt_dir: Path, prefix: str) -> list[str]:
    if not gt_dir.is_dir():
        return []
    out = []
    for p in sorted(gt_dir.glob("*.json")):
        if prefix and not p.stem.startswith(prefix):
            continue
        out.append(p.stem)
    return out


def summarise(rows: list[dict[str, Any]], prefix: str = "h-") -> dict[str, Any]:
    """G7 判定。规则写在这里，不写在文档里——文档会和代码走散。

    **只有全部 run 都是 holdout（run_id 命中 `prefix`）时才给 G7 结论。**
    否则一律 `N/A`：拿 `--run-id a-conc-s103` 复判历史数据也会打印"全部通过"，
    而那不是 holdout 分数——G7 要的是"冻结之后、没见过的数据"，
    历史 run 早就参与过判断了。这个 guard 防的是"用训练集成绩宣称通过"。
    """
    rem = [r for r in rows if r["kind"] == "remediation"]
    nor = [r for r in rows if r["kind"] == "normal"]
    counts = {PASS: 0, FAIL: 0, NOT_MEASURED: 0}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    blocked = [r["run_id"] for r in rows if r["verdict"] == NOT_MEASURED]
    failed = [r["run_id"] for r in rows if r["verdict"] == FAIL]
    outsiders = [r["run_id"] for r in rows if prefix and not r["run_id"].startswith(prefix)]
    if not rows:
        verdict, why = NOT_MEASURED, "没有可打分的 run（gt 目录为空或前缀不匹配）"
    elif outsiders:
        verdict, why = NA, (f"含 {len(outsiders)} 个非 holdout run"
                            f"（{outsiders[:3]}），这不是 G7 分数，只能作复判")
    elif failed:
        verdict, why = FAIL, f"{len(failed)} 个 run 未通过：{failed}"
    elif blocked:
        verdict, why = NOT_MEASURED, f"{len(blocked)} 个 run 判不了：{blocked}"
    else:
        verdict, why = PASS, "全部 run 通过"
    return {"counts": counts, "verdict": verdict, "reason": why,
            "n_remediation": len(rem), "n_normal": len(nor),
            "n_outsider": len(outsiders)}


# ---------------------------------------------------------------- 输出


def fmt(x: Any, w: int = 8, nd: int = 1) -> str:
    if x is None:
        return f"{'-':>{w}}"
    if isinstance(x, str):
        return f"{x:>{w}}"
    return f"{x:>{w}.{nd}f}"


def print_table(rows: list[dict[str, Any]], summary: dict[str, Any]) -> None:
    print(f"{'run_id':22s}{'类别':12s}{'基线':>8s}{'故障':>9s}{'处置':>9s}{'撤销':>9s}"
          f"{'越线窗 b/f/a/u':>18s}  {'结论':12s}")
    print("-" * 108)
    for r in rows:
        p = r.get("p95_ms") or {}
        bw = r.get("breach_windows") or {}
        if r["kind"] == "remediation":
            cells = (f"{fmt(p.get('baseline'))}{fmt(p.get('fault'))}"
                     f"{fmt(p.get('after'))}{fmt(p.get('undo'))}")
            bws = "/".join("-" if bw.get(k) is None else str(bw.get(k))
                           for k in ("baseline", "fault", "after", "undo"))
        else:
            cells = f"{fmt(None)}{fmt(None)}{fmt(None)}{fmt(None)}"
            bws = "正常组：零告警"
        fm = r.get("fail_mode")
        tag = r["verdict"] + (f"({fm})" if fm else "")
        print(f"{r['run_id']:22s}{(r.get('fault_class') or '-'):12s}{cells}"
              f"{bws:>18s}  {tag:12s}")
    print("\n机制观察（**只报不判**）：")
    for r in rows:
        m = r.get("mechanism")
        if not m or m.get("short_queue_p95_ms") is None:
            continue
        print(f"  {r['run_id']:22s}短 prefill {m['short_prefill_p95_ms']:>7.0f} ms  "
              f"短排队 {m['short_queue_p95_ms']:>7.0f} ms（n={m['n_short']}，不进判据）  "
              f"混装 {m['mixed_batches']}/{m['n_batches']} 批")
    c = summary["counts"]
    print(f"\n合计 {len(rows)} 个 run：pass {c.get(PASS,0)} / fail {c.get(FAIL,0)} / "
          f"not_measured {c.get(NOT_MEASURED,0)}")
    print(f"G7 判定：{summary['verdict'].upper()} —— {summary['reason']}")


# ---------------------------------------------------------------- 自检


def _insert_run(store: obsdb.ObsDB, run_id: str, duration_s: float,
                load_t0_ns: int, discard: float) -> None:
    store.conn.execute(
        "INSERT INTO runs (run_id, started_ns, started_wallclock_s, manifest_path,"
        " manifest_sha256, config_sha256, git_commit, git_dirty, policy,"
        " arrival_rate_rps, seed, prompt_mix, duration_s, model, model_revision,"
        " engine_version, dtype, warmup_count, status, discard_start_s, load_t0_ns)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, load_t0_ns, 0.0, "conf/runs/x.yaml", "0" * 16, "0" * 16, "deadbeef", 0,
         "fcfs", 2.67, 101, "short", duration_s, "m", "rev", "vllm", "bf16", 0,
         "finished", discard, load_t0_ns))


def _insert_requests(store: obsdb.ObsDB, run_id: str, w: Any, n: int,
                     ttft_ms: float, *, queue_ms: float = 100.0) -> list[str]:
    """造 n 条**ttft 恰为 ttft_ms** 的请求。

    ttft 必须由 `first_token − arrived` 决定（`timing.derive` 就是这么算的），
    所以这里倒着推：先定 arrived 与 first_token，再把 enqueued/processing_start
    放在两者之间、留出 queue_ms。第一版把 first_token 写成 `proc + prefill`，
    结果整段的 ttft 变成了 queue+prefill+1ms，与要造的值无关——
    那种自检会"通过"，但它验的不是判据。
    """
    ids = []
    for i in range(n):
        rid = f"{run_id}-w{w.index}-{i:03d}"
        ids.append(rid)
        planned = w.start_ns + i * 100_000_000
        arrived = planned
        enq = planned + 1_000_000
        proc = enq + int(queue_ms * timing.NS_PER_MS)
        first = arrived + int(ttft_ms * timing.NS_PER_MS)
        finish = first + int(50 * timing.NS_PER_MS)
        if first <= proc:
            raise ValueError(
                f"ttft={ttft_ms} ms 必须大于 queue={queue_ms} ms，否则 prefill 为负")
        store.conn.execute(
            "INSERT INTO requests (run_id, request_id, planned_ns, sent_ns, arrived_ns,"
            " enqueued_ns, processing_start_ns, first_token_ns, finish_ns, prompt_class,"
            " prompt_tokens, max_tokens, output_tokens, status, is_warmup)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (run_id, rid, planned, planned, arrived, enq, proc, first, finish,
             "short", 200, 64, 64, "success"))
    return ids


def _incident_rows(run_id: str, w: Any, rid_sample: list[str], k: int,
                   *, tag: str = "h") -> list:
    """造 k 条告警行，**首条 + 它的合并行放在同一批**。

    `insert_incidents` 的合并顺序校验是**按批**做的（`seen` 不查库），
    所以把 head 和 merged 分成两次调用会被拒——这是它的设计，不是我绕得过去的。
    """
    from p1.observe.writer import incident_row  # noqa: PLC0415

    head = f"{run_id}:syn-{tag}-w{w.index:03d}"
    rows = [incident_row(
        incident_id=head, run_id=run_id, window_start_ns=w.start_ns,
        window_end_ns=w.end_ns, detected_at_ns=w.end_ns + 1,
        rule_name="short_ttft_p95_breach", metric="short.ttft_ms.p95",
        comparator=">", threshold=350.0, observed_value=999.0, severity="warn",
        evidence={"affected_request_ids": rid_sample[:3]},
        event_key=f"{run_id}:syn-{tag}", merged_into=None).params()]
    for j in range(1, k):
        rows.append(incident_row(
            incident_id=f"{head}:m{j}", run_id=run_id, window_start_ns=w.start_ns,
            window_end_ns=w.end_ns, detected_at_ns=w.end_ns + 1,
            rule_name="short_ttft_p95_breach", metric="short.ttft_ms.p95",
            comparator=">", threshold=350.0, observed_value=999.0, severity="warn",
            evidence={"affected_request_ids": rid_sample[:3]},
            event_key=f"{run_id}:syn-{tag}", merged_into=head).params())
    return rows


def _synth(store: obsdb.ObsDB, run_id: str, *, base: float, fault: float,
           after: float, undo_w6: float, undo_w5: float | None = None,
           breach: dict[int, int] | None = None) -> None:
    """造一个 run：每窗 40 条、同窗内 ttft 相同 → 段 p95 就是那个值（不受插值影响）。

    `breach` = {窗号: 该窗放几条告警行}，用来测"数窗不数头"。
    """
    t0 = 1_000_000_000_000
    duration, discard = 111.0, 6.0
    _insert_run(store, run_id, duration, t0, discard)
    rules, det = dg.load_rules()
    wins = dg.build_windows(t0, discard, duration, float(det.get("window_s", 15)))
    per = {0: base, 1: fault, 2: fault, 3: after, 4: after,
           5: undo_w5 if undo_w5 is not None else base, 6: undo_w6}
    ids_by_w = {}
    for w in wins:
        ids = _insert_requests(store, run_id, w, 40, per[w.index])
        ids_by_w[w.index] = ids
    for idx, k in (breach or {}).items():
        w = next(x for x in wins if x.index == idx)
        store.insert_incidents(_incident_rows(run_id, w, ids_by_w[idx], k, tag="h"))


def selftest() -> int:
    """负例自检。**只验通过路径的打分器和没有一样**——这里每个判据都要有一个故意不过的对照。"""
    ok = fail = 0

    def ck(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
        else:
            fail += 1
            print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))

    spec = propose.load_spec(version=2)
    GT = {"remediation": {"apply_at_s": 51.0, "undo_at_s": 81.0},
          "fault_class": "a-syn", "seed": 901}

    with tempfile.TemporaryDirectory() as td:
        store = obsdb.ObsDB(Path(td) / "t.db")
        try:
            # ---- 1) 正例：三条全过
            _synth(store, "syn-pass", base=200, fault=600, after=205, undo_w6=700,
                   breach={1: 2, 2: 1, 6: 1})   # w1 放 2 行 → 仍只算 1 个越线窗
            r = score_run(store, "syn-pass", GT, spec)
            ck("正例：三条判据全过 → pass", r["verdict"] == PASS,
               f"{r['judgement']['effect']['verdict']} / {r['judgement']['undo']['verdict']}")
            ck("越线窗数按**窗**算，不按事件头（w1 有 2 行仍记 1）",
               r["breach_windows"]["fault"] == 2, f"fault 越线窗 {r['breach_windows']['fault']}")

            # ---- 2) 负例：处置段没回到基线
            _synth(store, "syn-bad-effect", base=200, fault=600, after=600, undo_w6=700,
                   breach={1: 1, 6: 1})
            r = score_run(store, "syn-bad-effect", GT, spec)
            ck("负例：处置段停在故障水平 → fail（且失败点在 effect）",
               r["verdict"] == FAIL and r["judgement"]["effect"]["verdict"] == FAIL,
               str(r["judgement"]["effect"].get("reason"))[:60])

            # ---- 3) 负例：撤销没回到故障态
            _synth(store, "syn-bad-undo", base=200, fault=600, after=205, undo_w6=250,
                   breach={1: 1, 6: 0})
            r = score_run(store, "syn-bad-undo", GT, spec)
            ck("负例：撤销段只有 1.25× 基线 → undo fail（且报了越线窗不足）",
               r["verdict"] == FAIL and r["judgement"]["undo"]["verdict"] == FAIL,
               str(r["judgement"]["undo"].get("reason"))[:60])

            # ---- 4) w5 健康、w6 是故障态：这一条两种口径都会过，只作为对照
            _synth(store, "syn-w5-healthy", base=200, fault=600, after=205,
                   undo_w6=700, undo_w5=200, breach={1: 1, 6: 1})
            r = score_run(store, "syn-w5-healthy", GT, spec)
            ck("w5 健康、w6 故障态 → 撤销成立（两种口径都过，仅作对照）",
               r["judgement"]["undo"]["verdict"] == PASS, f"undo(w6)={r['p95_ms']['undo']} ms")

            # ---- 5) 真正的分辨器：w5=故障态、w6=基线。
            #      池化会得到 ~700（80 条里 40 条是 700，95 分位仍落在 700）→ 误判通过；
            #      只看 w6 则是 200 < 300 → 不成立。这一条能证明 eval_windows 真的生效。
            _synth(store, "syn-w6-healthy", base=200, fault=600, after=205,
                   undo_w6=200, undo_w5=700, breach={1: 1, 6: 0})
            r = score_run(store, "syn-w6-healthy", GT, spec)
            ck("eval_windows 生效：w6 健康 → 撤销不成立（池化会误判通过）",
               r["judgement"]["undo"]["verdict"] == FAIL,
               f"undo(w6)={r['p95_ms']['undo']} ms，判定 {r['judgement']['undo']['verdict']}")

            # ---- 6) 判不了：一条告警都没有（= 没诊断过）→ not_measured，不是 fail
            _synth(store, "syn-no-incident", base=200, fault=600, after=205, undo_w6=700)
            r = score_run(store, "syn-no-incident", GT, spec)
            ck("事件数据缺失 → not_measured（不许坍缩成 fail）",
               r["verdict"] == NOT_MEASURED and r["fail_mode"] == "not_measured",
               str(r["judgement"].get("reason"))[:50])

            # ---- 7) 故障没成立 → no_fault，且不判效果
            _synth(store, "syn-no-fault", base=200, fault=220, after=205, undo_w6=700,
                   breach={1: 1, 6: 1})
            r = score_run(store, "syn-no-fault", GT, spec)
            ck("故障未成立 → no_fault，效果与撤销都记 not_measured",
               r["verdict"] == NOT_MEASURED and r["fail_mode"] == "no_fault"
               and r["judgement"]["effect"]["verdict"] == NOT_MEASURED,
               str(r["judgement"].get("reason"))[:50])

            # ---- 8) 正常组：规则现算零告警 → pass；出现越线 → fail
            NG = {"fault_class": None, "seed": 901}
            _synth(store, "syn-normal-ok", base=200, fault=200, after=200, undo_w6=200)
            r = score_run(store, "syn-normal-ok", NG, spec)
            ck("正常组：规则现算零告警 → pass（误报为 0）", r["verdict"] == PASS,
               f"窗 {r.get('windows')} 个，判不了 {r.get('undecided')} 项")
            _synth(store, "syn-normal-bad", base=600, fault=600, after=600, undo_w6=600)
            r = score_run(store, "syn-normal-bad", NG, spec)
            ck("正常组：全程 600 ms 越 350 线 → fail（误报）", r["verdict"] == FAIL,
               str(r["judgement"].get("reason"))[:60])

            # ---- 9) 汇总：有 fail 时 G7 不许宣称通过
            s = summarise([score_run(store, rid, GT, spec) for rid in ("syn-pass", "syn-bad-effect")],
                          prefix="syn-")
            ck("汇总：存在 fail → G7 判 FAIL", s["verdict"] == FAIL, s["reason"][:60])
            s = summarise([score_run(store, rid, GT, spec) for rid in ("syn-pass", "syn-no-incident")],
                          prefix="syn-")
            ck("汇总：存在 not_measured → G7 判 not_measured（不许算通过）",
               s["verdict"] == NOT_MEASURED, s["reason"][:60])
            s = summarise([score_run(store, "syn-pass", GT, spec)], prefix="syn-")
            ck("汇总：单个正例 → G7 判 PASS", s["verdict"] == PASS, s["reason"])
            # 拿历史 run 复判也会"全部通过"——必须被 guard 挡住，不许冒充 G7
            s = summarise([score_run(store, "syn-pass", GT, spec)], prefix="h-")
            ck("汇总：prefix=h- 但 run 不是 holdout → N/A（防「用训练集成绩宣称通过」）",
               s["verdict"] == NA, s["reason"][:60])
        finally:
            store.close()

    print(f"\n共 {ok + fail} 项，PASS {ok}，FAIL {fail}")
    return 0 if fail == 0 else 1


# ---------------------------------------------------------------- 入口


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--run-id", action="append", default=[])
    ap.add_argument("--prefix", default="h-",
                    help="--discover 时按此前缀扫 GT（默认 h-）；默认只判 S7 的 901 四组")
    ap.add_argument("--discover", action="store_true",
                    help="按 --prefix 扫全部 GT（S10 的 h-* 也会被扫到，仅调试用）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    spec = propose.load_spec(version=2)
    run_ids = args.run_id or (discover_gt(GT_DIR, args.prefix)
                               if args.discover else list(S7_HOLDOUT))
    with obsdb.ObsDB() as store:
        rows, skipped = [], []
        for rid in run_ids:
            gt_path = GT_DIR / f"{rid}.json"
            if not gt_path.is_file():
                skipped.append((rid, "没有 ground truth"))
                continue
            gt = json.loads(gt_path.read_text(encoding="utf-8"))
            try:
                rows.append(score_run(store, rid, gt, spec))
            except RuntimeError as e:
                skipped.append((rid, str(e)[:60]))

    if args.json:
        print(json.dumps({"rows": rows, "summary": summarise(rows, args.prefix),
                          "skipped": skipped}, ensure_ascii=False, indent=2))
        return 0
    print(f"判据来源 {propose.S6_SPECS[2]}（v2）；gt 目录 {GT_DIR.relative_to(REPO)}；"
          f"前缀 {args.prefix!r}\n")
    if not rows:
        print("没有可打分的 run。")
        for rid, why in skipped:
            print(f"  [skip] {rid}: {why}")
        return 0
    s = summarise(rows, args.prefix)
    print_table(rows, s)
    for rid, why in skipped:
        print(f"  [skip] {rid}: {why}")
    return 0 if s["verdict"] != FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
