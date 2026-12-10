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

    body = {key: to_val}
    if key == "isolate_long":
        # 本阶段还没实现独立队列（step 6），显式失败而不是假装改过
        raise RuntimeError(
            f"{action_id}: isolate_long 的运行时入口尚未实现（S6 第 6 步）；"
            f"这次执行必须失败并留痕，不许静默当成生效")

    try:
        r = httpx.post(f"{base_url}/admin/limit", json=body, timeout=10.0)
    except httpx.HTTPError as e:
        raise RuntimeError(f"{action_id}: 变更请求失败：{e}") from e
    if r.status_code != 200:
        raise RuntimeError(f"{action_id}: 服务拒绝变更（HTTP {r.status_code}）：{r.text[:200]}")
    resp = r.json()
    applied_ns = int(resp.get("applied_ns") or 0)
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

    # ③ 若这是撤销：在被撤销的动作上追加 undone
    if undo_of:
        prev = store.current_action_state(undo_of)
        if prev is None:
            raise RuntimeError(f"undo_of={undo_of} 不在账本里")
        store.append_action(action_row(
            action_id=undo_of, seq=int(prev["seq"]) + 1, ts_ns=applied_ns,
            status="undone", action_type=str(prev["action_type"]), actor=actor,
            incident_id=prev["incident_id"], undo_of_action_id=action_id,
            result={"undone_by": action_id, "ts_ns": applied_ns}).params())

    return {"action_id": action_id, "applied_ns": applied_ns, "key": key,
            "old": resp.get("old", old_val), "new": resp.get("new", to_val),
            "target_config_version": target_version, "undo_of": undo_of}


def segment_p95(store: Any, run_id: str, windows: list[int]) -> tuple[float | None, int]:
    """某几个整窗里 short ttft 的池化 p95（与 S5 的混叠口径同一条算法）。"""
    from p1.diag import rules as dg  # noqa: PLC0415

    run = store.conn.execute(
        "SELECT load_t0_ns, discard_start_s, duration_s FROM runs WHERE run_id=?",
        (run_id,)).fetchone()
    if run is None or run["load_t0_ns"] is None:
        return None, 0
    _rules, det = dg.load_rules()
    wins = dg.build_windows(int(run["load_t0_ns"]), float(run["discard_start_s"] or 0.0),
                            float(run["duration_s"]), float(det.get("window_s", 15)))
    by = {w.index: w for w in wins}
    missing = [i for i in windows if i not in by]
    if missing:
        return None, 0
    lo, hi = by[windows[0]].start_ns, by[windows[-1]].end_ns
    vals = [s.ttft_ms for planned_ns, s in dg.collect_samples(store.conn, run_id)
            if lo <= planned_ns < hi and s.prompt_class == "short"
            and s.status == "success" and s.ttft_ms is not None]
    if not vals:
        return None, 0
    return timing.pct(vals, 0.95), len(vals)


def observe(store: Any, action_id: str, run_id: str, *, actor: str = "agent:s6") -> dict:
    """观察窗闭合：算 after 段 p95，与处置前对比，追加 observed 行。"""
    spec = _load_s6()
    seg = spec["timeline"]["segments"]
    st = store.current_action_state(action_id)
    if st is None or str(st["status"]) != "executed":
        raise RuntimeError(f"{action_id}: 只有 executed 的动作能闭合观察窗"
                           f"（当前 {(str(st['status']) if st else '???')}）")
    after_p95, n_after = segment_p95(store, run_id, list(seg["after"]))
    fault_p95, n_fault = segment_p95(store, run_id, list(seg["fault"]))
    base_p95, n_base = segment_p95(store, run_id, list(seg["baseline"]))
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
        "effect_min_pct": spec["judgement"]["effect"]["effect_min_pct"],
        "effect_met": (None if delta_pct is None
                       else -delta_pct >= float(spec["judgement"]["effect"]["effect_min_pct"])),
        "segments": {k: list(v) for k, v in seg.items()},
    }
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
    return result


def _load_s6() -> dict[str, Any]:
    from p1.agent import propose  # noqa: PLC0415

    return propose.load_spec()
