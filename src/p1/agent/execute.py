"""S6 执行器：把一条**已批准**的处置动作打到活着的服务上，并留下三层痕迹。

三层痕迹缺一不可（B.15 "变更即事务"）：

1. `config_changes` 一行（`source='action'`，带 `action_id` 与目标版本）
   —— 这是"系统被改过"的事实记录，与 manifest 驱动的变更同表同口径，
   所以事后能回答"这个窗里到底谁动了配置"；
2. `actions` 的 `executed` 行（目标版本 + 观察窗 + 实际生效时刻）
   —— 这是"这次处置开始"的账本迁移；
3. 若是撤销动作，还在**被撤销的那个动作**上追加 `undone` 行
   （`undo_of_action_id` 指回撤销它的动作）。

## 为什么先过闸门再动手

`gate.require_approved()` 读的是**账本**，不是内存变量。没有这一关，
"s6 人工闸门"就只是文档里的一句话。C 红线：未经人工 approve 直接执行 = 实验作废。

## 观察窗不在这一层闭合

执行只负责"开始观察"。观察结束时由 `observe()` 回填 `observed` 行，
它算的是**同一 run 的 after 段** p95（conf/s6.yaml::timeline.segments.after），
不是"执行后随便看几秒"。
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from p1.agent import gate
from p1.metrics import timing
from p1.observe.writer import action_row, config_change_row


def _proposal_of(store: Any, action_id: str) -> dict[str, Any]:
    """取提议行里的整份方案（含 params）。seq=0 那一行。"""
    row = store.conn.execute(
        "SELECT proposal_json FROM actions WHERE action_id=? AND seq=0",
        (action_id,)).fetchone()
    if row is None or not row["proposal_json"]:
        raise RuntimeError(f"{action_id}: 没有提议行（seq=0），无法知道要改什么")
    return json.loads(row["proposal_json"])


def apply(store: Any, action_id: str, base_url: str, *, run_id: str,
          actor: str = "agent:s6", undo_of: str | None = None) -> dict[str, Any]:
    """执行一条已批准的动作。返回 {applied_ns, key, old, new, ...}。

    `run_id` 是**执行所在的 run**，不是提案里证据所在的 run：两者刻意不同
    （提案来自上一次同类故障，执行打在下一次）。config_changes 必须记到执行那个
    run 上，否则"这个窗里谁动过配置"会指错地方。

    `undo_of` 非空表示这是一次**撤销**：动作自身照常执行，同时在 `undo_of`
    指向的那个动作上追加 `undone` 行。
    """
    plan = gate.require_approved(store, action_id)
    prop = _proposal_of(store, action_id)
    params = prop.get("params") or {}
    key = str(params.get("config_key") or "")
    to_val = params.get("to")
    old_val = params.get("from")
    target_version = plan["target_config_version"]
    window_s = plan["observe_window_s"]
    if not key or to_val is None:
        raise RuntimeError(f"{action_id}: 提案里缺 config_key / to，拒绝执行")

    if key == "isolate_long":
        # 撤销 = 并回主队列，不是"再隔离一次"
        is_undo = bool(params.get("undo_of"))
        body = {"on": not is_undo, "long_max_num_seqs": to_val}
        url = f"{base_url}/admin/isolate"
    else:
        body = {key: to_val}
        url = f"{base_url}/admin/limit"

    try:
        r = httpx.post(url, json=body, timeout=10.0)
    except httpx.HTTPError as e:
        raise RuntimeError(f"{action_id}: 变更请求失败：{e}") from e
    if r.status_code != 200:
        raise RuntimeError(f"{action_id}: 服务拒绝变更（HTTP {r.status_code}）：{r.text[:200]}")
    resp = r.json()
    applied_ns = int(resp.get("applied_ns") or 0)
    if key == "isolate_long":
        # 隔离的"旧/新值"是开关状态；写进 config_changes 才能事后对上
        resp.setdefault("old", "false" if not is_undo else "true")
        resp.setdefault("new", "true" if not is_undo else "false")
    if applied_ns <= 0:
        raise RuntimeError(f"{action_id}: 服务未返回 applied_ns，无法记录生效时刻")

    # ① 配置变更流水（与 manifest 驱动的变更同表）
    store.insert_config_changes([config_change_row(
        change_id=f"{action_id}-cc", run_id=run_id,
        ts_ns=applied_ns, source="action", config_key=key,
        old_value=resp.get("old", old_val), new_value=resp.get("new", to_val),
        config_version=target_version, action_id=action_id,
        note=f"处置执行；观察窗 {float(window_s):g}s"
             + ("；撤销动作" if undo_of else ""),
    )])

    # ② executed 行
    cur = store.current_action_state(action_id)
    store.append_action(action_row(
        action_id=action_id, seq=int(cur["seq"]) + 1, ts_ns=applied_ns,
        status="executed", action_type=str(cur["action_type"]), actor=actor,
        incident_id=cur["incident_id"], target_config_version=target_version,
        observe_window_s=float(window_s), observe_start_ns=applied_ns,
        observe_end_ns=None, result=None).params())

    # ③ 撤销动作**不在这里**把被撤销动作标成 undone，见 mark_undone 的说明

    return {"action_id": action_id, "applied_ns": applied_ns, "key": key,
            "old": resp.get("old", old_val), "new": resp.get("new", to_val),
            "target_config_version": target_version, "undo_of": undo_of}


# 一条观测：(planned_ns, prompt_class, status, ttft_ms, prefill_ms)。
# 之所以把它抽象出来，是因为**观察窗在 run 进行中就要闭合**（81 s），
# 而 requests 行要等 run 结束才批量落库 —— 那时库里什么都查不到。
# 所以同一份算法要能吃两种来源：库里的行，或负载器内存里的记录。
# v3 增加 prefill：len 类的机制判据看短请求 prefill，不看 TTFT。
Series = list[tuple[int, str, str, float | None, float | None]]


def series_from_db(store: Any, run_id: str) -> tuple[Series, Any]:
    from p1.diag import rules as dg  # noqa: PLC0415

    run = store.conn.execute(
        "SELECT load_t0_ns, discard_start_s, duration_s FROM runs WHERE run_id=?",
        (run_id,)).fetchone()
    if run is None or run["load_t0_ns"] is None:
        raise RuntimeError(f"{run_id}: 缺 load_t0_ns，算不出窗口")
    _rules, det = dg.load_rules()
    wins = dg.build_windows(int(run["load_t0_ns"]), float(run["discard_start_s"] or 0.0),
                            float(run["duration_s"]), float(det.get("window_s", 15)))
    rows = store.conn.execute(
        """SELECT request_id, planned_ns, arrived_ns, enqueued_ns, processing_start_ns,
                  first_token_ns, finish_ns, prompt_class, output_tokens, status
             FROM requests WHERE run_id=? AND is_warmup=0 AND planned_ns IS NOT NULL""",
        (run_id,)).fetchall()
    series: Series = []
    for r in rows:
        d = timing.derive(dict(r))
        series.append((int(r["planned_ns"]), str(r["prompt_class"]),
                       str(r["status"]), d["ttft_ms"], d["prefill_ms"]))
    return series, wins


def p95_of(series: Series, wins: list[Any], windows: list[int],
           metric: str = "ttft") -> tuple[float | None, int]:
    """某几个整窗里 short 的池化 p95（与 S5 的混叠口径同一条算法）。

    `metric=ttft`（默认，v1/v2 行为一字不变）或 `prefill`（S10 的 len 机制判据）。
    两种都是 success + short；prefill 的定义仍取 `timing.derive`，不在这里另算。
    """
    if metric not in ("ttft", "prefill"):
        raise ValueError(f"未知 metric {metric!r}，只有 ttft / prefill")
    idx = 3 if metric == "ttft" else 4
    by = {w.index: w for w in wins}
    missing = [i for i in windows if i not in by]
    if missing:
        return None, 0
    lo, hi = by[windows[0]].start_ns, by[windows[-1]].end_ns
    vals = [row[idx] for row in series
            if lo <= row[0] < hi and row[1] == "short" and row[2] == "success"
            and row[idx] is not None]
    if not vals:
        return None, 0
    return timing.pct(vals, 0.95), len(vals)


def segment_p95(store: Any, run_id: str, windows: list[int]) -> tuple[float | None, int]:
    """从库里算（用于 run 结束后复核 / 撤销动作的观察）。"""
    series, wins = series_from_db(store, run_id)
    return p95_of(series, wins, windows)


def observe(store: Any, action_id: str, run_id: str, *, actor: str = "agent:s6",
            spec_version: int = 1) -> dict:
    """观察窗闭合：算该动作的观察段 p95，与故障段对比，追加 observed 行。

    **观察段取决于这是正向动作还是撤销**：
    - 正向处置（apply）看 `after` 段（w3-w4），判据是"p95 是否明显低于故障段"；
    - 撤销（undo）看 `undo` 段（w5-w6），判据是"是否回到故障段水平"。
    用错段会把"撤销后的故障态"当成"处置后的好转"来读，数字全反。

    `spec_version` 默认 1（`conf/s6.yaml`，历史口径），**默认值不许改**：
    账本里已有的 observed 行是按 v1 判的，改默认会让"重放一条旧动作"得到不同结论。
    传 2 走 `_observe_v2()`，判据来自 `conf/s6_v2.yaml`，并把 `spec_version` 写进账本。
    """
    if int(spec_version) >= 4:
        from p1.agent import propose  # noqa: PLC0415

        return _observe_v3(store, action_id, run_id, actor=actor,
                           spec=propose.load_spec(version=int(spec_version)))
    if int(spec_version) >= 3:
        from p1.agent import propose  # noqa: PLC0415

        return _observe_v3(store, action_id, run_id, actor=actor,
                           spec=propose.load_spec(version=3))
    if int(spec_version) >= 2:
        from p1.agent import propose  # noqa: PLC0415

        return _observe_v2(store, action_id, run_id, actor=actor,
                           spec=propose.load_spec(version=2))

    spec = _load_s6()
    seg = spec["timeline"]["segments"]
    prop = _proposal_of(store, action_id)
    is_undo = bool((prop.get("params") or {}).get("undo_of"))
    watch_key = watch_segment(prop.get("params") or {})
    st = store.current_action_state(action_id)
    if st is None or str(st["status"]) != "executed":
        raise RuntimeError(f"{action_id}: 只有 executed 的动作能闭合观察窗"
                           f"（当前 {(str(st['status']) if st else '???')}）")
    series, wins = series_from_db(store, run_id)
    after_p95, n_after = p95_of(series, wins, list(seg[watch_key]))
    fault_p95, n_fault = p95_of(series, wins, list(seg["fault"]))
    base_p95, n_base = p95_of(series, wins, list(seg["baseline"]))
    if after_p95 is None:
        raise RuntimeError(f"{action_id}: after 段没有可用样本，观察窗不成立")
    delta_pct = ((after_p95 - fault_p95) / fault_p95 * 100) if fault_p95 else None
    result = {
        "run_id": run_id,
        "p95_baseline_ms": None if base_p95 is None else round(float(base_p95), 1),
        "p95_fault_ms": None if fault_p95 is None else round(float(fault_p95), 1),
        "p95_after_ms": round(float(after_p95), 1),
        "n": {"baseline": n_base, "fault": n_fault, "after": n_after},
        "delta_pct_vs_fault": None if delta_pct is None else round(delta_pct, 1),
        "watch_segment": watch_key,

        "effect_min_pct": spec["judgement"]["effect"]["effect_min_pct"],
        "undo_tolerance_pct": spec["judgement"]["undo"]["tolerance_pct"],
        "segments": {k: list(v) for k, v in seg.items()},
    }
    if is_undo:
        # 撤销判据：|undo − fault| / mean ≤ 容差（"回到处置前"，不是"变得更好"）
        tol = float(spec["judgement"]["undo"]["tolerance_pct"])
        mean = (after_p95 + fault_p95) / 2 if fault_p95 else None
        reg = abs(after_p95 - fault_p95) / mean * 100 if mean else None
        result["undo_regression_pct"] = None if reg is None else round(reg, 1)
        result["undo_regression_met"] = None if reg is None else reg <= tol
        result["effect_met"] = None if reg is None else reg <= tol
    else:
        result["effect_met"] = (None if delta_pct is None
                                else -delta_pct >= float(
                                    spec["judgement"]["effect"]["effect_min_pct"]))
    _write_observed(store, action_id, result, actor)
    return result


def _write_observed(store: Any, action_id: str, result: dict[str, Any],
                    actor: str) -> None:
    """把 observed 行写进账本。v1/v2 共用这一段 —— 两版只差"算什么"，
    不差"怎么记"，所以落账逻辑必须只有一处。"""
    cur = store.current_action_state(action_id)
    store.append_action(action_row(
        action_id=action_id, seq=int(cur["seq"]) + 1, ts_ns=int(cur["observe_start_ns"])
        + int(float(cur["observe_window_s"]) * timing.NS_PER_S),
        status="observed", action_type=str(cur["action_type"]), actor=actor,
        incident_id=cur["incident_id"], target_config_version=cur["target_config_version"],
        observe_window_s=float(cur["observe_window_s"]),
        observe_start_ns=int(cur["observe_start_ns"]),
        observe_end_ns=int(cur["observe_start_ns"])
        + int(float(cur["observe_window_s"]) * timing.NS_PER_S),
        result=result).params())


def _observe_v2(store: Any, action_id: str, run_id: str, *,
                actor: str, spec: dict[str, Any]) -> dict:
    """v2 观察窗闭合：锚是 baseline，不是 fault（`conf/s6_v2.yaml::judgement`）。

    与 v1 的差别只有三处，其余（段定义、落账、闸门）完全一样：
      1. 效果 = "回到基线 ±10%" **且** 处置段 0 事件（v1 是"相对故障段降 ≥15%"）；
      2. 撤销 = "≥1.5× 基线" **且** 撤销段**重现**事件（v1 是"相对故障段回归 ≤25%"
         且"不再新发事件"——后半条与 D-37 自相矛盾，已删）；
      3. 多一个 `not_measured`：事件数据缺失时记"判不了"，不记 FAIL。

    事件数读的是**库里**的 incidents，不读内存。该 run 从没跑过 `s4_diagnose` 时
    `incident_counts` 返回 None，判定自动落 `not_measured`——空表不等于"没告警"。
    """
    from p1.agent import judge  # noqa: PLC0415

    seg = spec["timeline"]["segments"]
    prop = _proposal_of(store, action_id)
    params = prop.get("params") or {}
    is_undo = bool(params.get("undo_of"))
    watch_key = watch_segment(params)
    st = store.current_action_state(action_id)
    if st is None or str(st["status"]) != "executed":
        raise RuntimeError(f"{action_id}: 只有 executed 的动作能闭合观察窗"
                           f"（当前 {(str(st['status']) if st else '???')}）")

    series, wins = series_from_db(store, run_id)
    # p95 用**评估窗**（撤销段只看 w6，w5 是过渡窗）；事件仍按整段，理由见
    # conf/s6_v2.yaml::judgement.undo.why_events_stay_segment_wide
    evalw = {k: judge.eval_windows(spec, k) for k in seg}
    p95 = {k: p95_of(series, wins, evalw[k]) for k in seg}
    inc = judge.incident_counts(store, run_id, spec, wins)

    min_n = int(spec["prerequisites"]["min_samples"])
    used = ["baseline", "fault", "after"] + (["undo"] if is_undo else [])
    n = {k: p95[k][1] for k in p95}
    undersized = [k for k in used if n[k] < min_n]

    if undersized:
        res = {"spec_version": 2, "verdict": judge.NOT_MEASURED,
               "fail_mode": "undersized",
               "reason": f"段内样本不足 {min_n}：{undersized}（n={ {k: n[k] for k in undersized} }）"}
    else:
        res = judge.judge_run(
            spec,
            base_p95=p95["baseline"][0], fault_p95=p95["fault"][0],
            after_p95=p95["after"][0], breach_after=inc["after"]["windows"],
            undo_p95=p95["undo"][0] if is_undo else None,
            breach_undo=inc["undo"]["windows"] if is_undo else None)

    result = {
        "run_id": run_id,
        "spec_version": 2,
        "watch_segment": watch_key,
        "is_undo": is_undo,
        "p95_ms": {k: (None if v[0] is None else round(float(v[0]), 1))
                   for k, v in p95.items()},
        "n": n,
        "incidents": inc,
        "segments": {k: list(v) for k, v in seg.items()},
        # 评估窗必须进账本：同一段"按 w5+w6 算"与"只看 w6 算"会给出不同的数，
        # 不写清楚就事后分不清这条 observed 是按哪个口径落的。
        "eval_windows": evalw,
        "judgement": res,
        # 与 v1 行的字段对齐：查账的人不该为了一个键名去学两套 schema
        "p95_baseline_ms": None if p95["baseline"][0] is None else round(p95["baseline"][0], 1),
        "p95_fault_ms": None if p95["fault"][0] is None else round(p95["fault"][0], 1),
        "p95_after_ms": None if p95["after"][0] is None else round(p95["after"][0], 1),
        "effect_met": (res.get("effect") or {}).get("verdict") == judge.PASS,
        "verdict": res["verdict"],
        "fail_mode": res.get("fail_mode"),
        "reason": res.get("reason"),
    }
    _write_observed(store, action_id, result, actor)
    return result


def _observe_v3(store: Any, action_id: str, run_id: str, *,
                actor: str, spec: dict[str, Any]) -> dict:
    """S10 观察窗闭合：分动作判效果（conf/s10.yaml）。

    与 v2 的差别只在效果判据：
      · `restore_config` / `resize_capacity` → TTFT 回基线 ±15%（同 v2）；
      · `isolate_long` → short prefill p95 ≤ 300 ms（绝对上限），TTFT 另列。
    故障成立与撤销仍按 TTFT，事件仍数越线窗——这两条没有改。
    """
    from p1.agent import judge  # noqa: PLC0415

    seg = spec["timeline"]["segments"]
    prop = _proposal_of(store, action_id)
    params = prop.get("params") or {}
    is_undo = bool(params.get("undo_of"))
    watch_key = watch_segment(params)
    st = store.current_action_state(action_id)
    if st is None or str(st["status"]) != "executed":
        raise RuntimeError(f"{action_id}: 只有 executed 的动作能闭合观察窗"
                           f"（当前 {(str(st['status']) if st else '???')}）")
    action_type = str(st["action_type"])
    # 撤销行的 action_type 是 restore_config（取逆生成的），但它判的是**被撤销动作**
    # 的效果：isolate 的撤销仍应按 prefill 机制判，而不是按 TTFT 相对基线判。
    # 否则 a-len 的 undo 行会拿 359.5 vs 252.3 去套 15%，把"撤销成立"判成 fail。
    judged_type = action_type
    if is_undo and params.get("undo_of"):
        orig = store.current_action_state(str(params["undo_of"]))
        if orig is not None:
            judged_type = str(orig["action_type"])

    series, wins = series_from_db(store, run_id)
    evalw = {k: judge.eval_windows(spec, k) for k in seg}
    p95 = {m: {k: p95_of(series, wins, evalw[k], metric=m) for k in seg}
           for m in ("ttft", "prefill")}
    inc = judge.incident_counts(store, run_id, spec, wins)

    min_n = int(spec["prerequisites"]["min_samples"])
    used = ["baseline", "fault", "after"] + (["undo"] if is_undo else [])
    # 样本门槛按 TTFT 计（success+short 的条数）；prefill 只在该类 success 上有值，
    # 同一批 success 请求，条数不会更多。
    undersized = [k for k in used if p95["ttft"][k][1] < min_n]
    if undersized:
        res = {"spec_version": 3, "verdict": judge.NOT_MEASURED,
               "fail_mode": "undersized",
               "reason": f"段内样本不足 {min_n}：{undersized}"
                         f"（n={ {k: p95['ttft'][k][1] for k in undersized} }）"}
    else:
        res = judge.judge_run_v3(
            spec, action_type=judged_type,
            base_ttft=p95["ttft"]["baseline"][0],
            fault_ttft=p95["ttft"]["fault"][0],
            after_ttft=p95["ttft"]["after"][0],
            base_prefill=p95["prefill"]["baseline"][0],
            fault_prefill=p95["prefill"]["fault"][0],
            after_prefill=p95["prefill"]["after"][0],
            breach_after=inc["after"]["windows"],
            undo_ttft=p95["ttft"]["undo"][0] if is_undo else None,
            breach_undo=inc["undo"]["windows"] if is_undo else None,
            undo_confirmed=bool(is_undo))

    result = {
        "run_id": run_id,
        "spec_version": int(spec.get("version", 3)),
        "action_type": action_type,
        "judged_action_type": judged_type,
        "watch_segment": watch_key,
        "is_undo": is_undo,
        "p95_ms": {k: (None if v[0] is None else round(float(v[0]), 1))
                   for k, v in p95["ttft"].items()},
        "prefill_p95_ms": {k: (None if v[0] is None else round(float(v[0]), 1))
                           for k, v in p95["prefill"].items()},
        "n": {m: {k: v[1] for k, v in p95[m].items()} for m in p95},
        "incidents": inc,
        "segments": {k: list(v) for k, v in seg.items()},
        "eval_windows": evalw,
        "judgement": res,
        "p95_baseline_ms": None if p95["ttft"]["baseline"][0] is None
        else round(p95["ttft"]["baseline"][0], 1),
        "p95_fault_ms": None if p95["ttft"]["fault"][0] is None
        else round(p95["ttft"]["fault"][0], 1),
        "p95_after_ms": None if p95["ttft"]["after"][0] is None
        else round(p95["ttft"]["after"][0], 1),
        "effect_met": (res.get("effect") or {}).get("verdict") == judge.PASS,
        "verdict": res["verdict"],
        "fail_mode": res.get("fail_mode"),
        "reason": res.get("reason"),
    }
    _write_observed(store, action_id, result, actor)
    return result


def mark_undone(store: Any, original: str, undo_action_id: str, *, ts_ns: int,
                actor: str = "agent:s6") -> None:
    """把被撤销的动作标成 `undone`。**必须在它的观察窗闭合之后**才调用。

    为什么不是撤销一发生就标：`undone` 是终态，一旦写进去，
    "处置有效吗"那条 `observed` 行就再也写不进来了，而它正是整个实验的结论载体。
    所以顺序是：撤销生效（config_changes 当场落）→ run 结束、请求落库 →
    闭合 apply 的观察窗 → 再标 undone。

    `ts_ns` 仍然是**撤销真实生效时刻**（81 s 抓到的 applied_ns），
    不是"现在"。B.14 禁的是事后**编造**时间点，不是延迟持久化一个真实抓到的时刻。
    """
    prev = store.current_action_state(original)
    if prev is None:
        raise RuntimeError(f"{original} 不在账本里")
    if str(prev["status"]) != "observed":
        raise RuntimeError(
            f"{original} 当前是 {prev['status']}，必须先闭合观察窗（observed）再标 undone；"
            f"否则 observed 行永远写不进来")
    store.append_action(action_row(
        action_id=original, seq=int(prev["seq"]) + 1, ts_ns=int(ts_ns),
        status="undone", action_type=str(prev["action_type"]), actor=actor,
        incident_id=prev["incident_id"], undo_of_action_id=undo_action_id,
        result={"undone_by": undo_action_id, "ts_ns": int(ts_ns)}).params())


def watch_segment(params: dict[str, Any]) -> str:
    """该动作的观察段：正向看 `after`（w3-w4），撤销看 `undo`（w5-w6）。

    纯函数，便于自检：用错段会把"撤销后回到故障态"读成"处置后好转"，
    数字方向全反，而这种错不会抛异常，只会安静地给出一个错的结论。
    """
    return "undo" if params.get("undo_of") else "after"


def _load_s6(version: int = 1) -> dict[str, Any]:
    from p1.agent import propose  # noqa: PLC0415

    return propose.load_spec(version=version)
