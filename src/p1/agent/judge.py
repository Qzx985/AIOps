"""S6 判据 v2 的可执行版本 —— **纯函数**，不碰数据库。

## 为什么单独一个模块，而且必须是纯的

判据决定门禁。把它写死在 `observe()` 里，就变成"只有连上观测库才能验"，
而判据本身最需要被单测盯住：S6 踩的两个坑都不是异常，是**静默的错**——

  · 用错了段（撤销去看 after 段），数字方向全反；
  · 比错了分母（拿 fault 当分母），四组里两组"越线"，而它们在事件层面全部成立。

这两类错都不会抛异常，只会给出一个看起来很像结论的结论。所以：

    阈值进 → 数字进 → 结论出，中间没有任何 I/O。

## 三个量，一个锚

v2 只用 `baseline` 当锚（`conf/s6_v2.yaml::judgement.anchor`）：

    故障成立：  p95(fault) >= max(350, 1.5 × p95(base))
    处置有效：  |p95(after) − p95(base)| / p95(base) <= 10%   且   after 段新发事件 == 0
    撤销成立：  p95(undo) >= 1.5 × p95(base)                  且   undo 段新发事件 >= 1

`fault` 只出现在"故障成不成立"这一条里，**再不当任何分母**。

## "判不了"不是"不通过"

`not_measured` 是第三种结论，必须能被表达出来。v1 把 arrival 五组的空
incidents 表读成了"判据没成立"，实际上那是"根本没判过"（那五组从没跑过
`s4_diagnose`）。合并成一个 FAIL 数，就是把自己没测的东西算成系统的错。
"""

from __future__ import annotations

from typing import Any

PASS = "pass"
FAIL = "fail"
NOT_MEASURED = "not_measured"

# 判据里出现的第三种结论：没测。它不能坍缩成 fail。
VERDICTS = (PASS, FAIL, NOT_MEASURED)


def _num(x: Any) -> float | None:
    """把 None / 非数一律变成 None —— 缺数据就走 not_measured，不当 0 用。"""
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v


def eval_windows(spec: dict[str, Any], segment: str) -> list[int]:
    """该段**评估用**的窗口。默认 = 段定义；`judgement.<段>.eval_windows` 给了就用它。

    为什么需要"段"和"评估窗"两个概念：撤销段的第一个窗（w5）是**过渡窗** ——
    撤销在 81 s 生效，队列刚从"处置把积压排空"的状态开始重新累积，15 s 往往不够积压起来。
    `a-conc-s101` 的 w5 = 228 ms（1.00× 基线，看起来完全健康）、w6 = 675 ms（2.95×）。
    把两者池化，等于**用一个"撤销还没发作"的窗去证明"撤销生效了"**。

    所以：段的定义不动（D-35 / `timeline.segments.undo: [5, 6]`），
    只把"拿哪几个窗算水平"收窄到 w6 —— 与 S4 的"残窗不评"同一条理由：不拿过渡态当稳态。

    与事件判据不对称是有意的，见 `conf/s6_v2.yaml::judgement.undo.why_events_stay_segment_wide`。
    """
    seg = [int(x) for x in spec["timeline"]["segments"][segment]]
    j = (spec.get("judgement") or {}).get(segment) or {}
    w = j.get("eval_windows")
    # 区分"没配"（None → 用整段）与"配了空"（[] → 报错）。
    # 用 `if not w` 一把抓会把"配了个空列表"静默变成"用整段"——
    # 配置写错了却照常生效，是本项目最忌讳的那类安静错误。
    if w is None:
        return seg
    out = [int(x) for x in w]
    if not out:
        raise ValueError(f"{segment}.eval_windows 不能为空：那一段就没有判据了")
    extra = [x for x in out if x not in seg]
    if extra:
        raise ValueError(
            f"{segment}.eval_windows 里有不属于该段的窗 {extra}（段是 {seg}）："
            f"评估窗只能是段内子集，扩到段外等于改了时段结构（D-35 不重开）")
    return out


def fault_valid(spec: dict[str, Any], base_p95: float | None,
                fault_p95: float | None) -> dict[str, Any]:
    """故障是否真的成立。不成立就不判效果——"没坏过"不能写成"治好了"。"""
    cfg = spec["judgement"]["fault_valid"]
    abs_floor = float(cfg["abs_floor_ms"])
    rel_floor = float(cfg["rel_floor"])
    b, f = _num(base_p95), _num(fault_p95)
    if b is None or f is None or b <= 0:
        return {"verdict": NOT_MEASURED, "reason": "基线或故障段无样本",
                "abs_floor_ms": abs_floor, "rel_floor": rel_floor}
    thr_rel = rel_floor * b
    threshold = max(abs_floor, thr_rel)
    return {
        "verdict": PASS if f >= threshold else FAIL,
        "p95_fault_ms": round(f, 1),
        "p95_base_ms": round(b, 1),
        "threshold_ms": round(threshold, 1),
        "governing": "abs_floor" if abs_floor >= thr_rel else "rel_floor",
        "margin_x": round(f / threshold, 2) if threshold else None,
        "ratio_to_base": round(f / b, 2),
    }


def effect(spec: dict[str, Any], base_p95: float | None, after_p95: float | None,
           breach_after: int | None) -> dict[str, Any]:
    """处置效果：回到基线（±容差）**且**处置段没有越线窗。两条都要。

    单看 P95 会被"故障没发生"骗过（after≈base 恒成立）；
    单看事件会被"窗口粒度太粗、故障刚好落在边界"骗过。

    `breach_after` 是**越线窗数**（段内有告警行的不同窗口数），不是事件头数 ——
    这个区别不是措辞问题，是踩出来的：`a-len-p3` 的处置段（w3/w4）实测 2201/1349 ms，
    明显在越线，但事件头数记 0，因为 S4 的事件合并把相邻窗并进了 w01 那条链。
    用事件头判"静默"，会把"一直在越线"读成"静默了"。数窗才是数"有没有坏"。
    """
    cfg = spec["judgement"]["effect"]
    tol = float(cfg["tolerance_pct"])
    b, a = _num(base_p95), _num(after_p95)
    if b is None or a is None or b <= 0:
        return {"verdict": NOT_MEASURED, "reason": "基线或处置段无样本"}
    rel = abs(a - b) / b * 100.0
    p95_ok = rel <= tol
    out: dict[str, Any] = {
        "tolerance_pct": tol,
        "p95_after_ms": round(a, 1),
        "p95_base_ms": round(b, 1),
        "offset_pct": round(rel, 1),
        "p95_ok": p95_ok,
    }
    if breach_after is None:
        out.update(verdict=NOT_MEASURED, event_ok=None,
                   reason="处置段的告警数据缺失（该 run 未跑 diagnose）")
        return out
    event_ok = int(breach_after) == 0
    out.update(breach_windows_after=int(breach_after), event_ok=event_ok,
               verdict=PASS if (p95_ok and event_ok) else FAIL)
    if not p95_ok:
        out["reason"] = f"处置段 {a:.1f} ms 高于基线 {b:.1f} × (1+{tol:.0f}%)"
    elif not event_ok:
        out["reason"] = f"处置段仍有 {int(breach_after)} 个越线窗（应静默）"
    return out


def undo(spec: dict[str, Any], base_p95: float | None, undo_p95: float | None,
         breach_undo: int | None) -> dict[str, Any]:
    """撤销：回到**故障态**（D-37），且告警重现。

    这不是"指标变好"：撤销是放弃这次处置，成功标志是系统回到动手之前的样子。
    v1 的第二条判据写成"撤销后不再新发 incident"，与 D-37 自相矛盾——
    撤销=回到故障态，告警本来就该回来。v2 把它反过来：**重现才是成立的证据**。

    `breach_undo` 同样是**越线窗数**（理由见 `effect()`：数窗，不数事件头）。
    """
    cfg = spec["judgement"]["undo"]
    rel_floor = float(cfg["undo_rel_floor"])
    b, u = _num(base_p95), _num(undo_p95)
    if b is None or u is None or b <= 0:
        return {"verdict": NOT_MEASURED, "reason": "基线或撤销段无样本"}
    threshold = rel_floor * b
    p95_ok = u >= threshold
    out: dict[str, Any] = {
        "undo_rel_floor": rel_floor,
        "p95_undo_ms": round(u, 1),
        "p95_base_ms": round(b, 1),
        "threshold_ms": round(threshold, 1),
        "ratio_to_base": round(u / b, 2),
        "p95_ok": p95_ok,
    }
    if breach_undo is None:
        out.update(verdict=NOT_MEASURED, event_ok=None,
                   reason="撤销段的告警数据缺失（该 run 未跑 diagnose）")
        return out
    event_ok = int(breach_undo) >= 1
    out.update(breach_windows_undo=int(breach_undo), event_ok=event_ok,
               verdict=PASS if (p95_ok and event_ok) else FAIL)
    if not p95_ok:
        out["reason"] = f"撤销段 {u:.1f} ms 未回到 {rel_floor:.1f}× 基线（{threshold:.1f} ms）"
    elif not event_ok:
        out["reason"] = "撤销段没有越线窗（撤销应当让故障重现）"
    return out


def effect_v3(spec: dict[str, Any], action_type: str, *,
              base_ttft: float | None, fault_ttft: float | None,
              after_ttft: float | None,
              base_prefill: float | None, fault_prefill: float | None,
              after_prefill: float | None,
              breach_after: int | None) -> dict[str, Any]:
    """S10 的分动作效果判据。

    两类动作的目标不同，不能用一个量硬套：
      · `restore_config` / `resize_capacity`：目标是把短请求 **TTFT** 拉回基线；
      · `isolate_long`：单卡上隔不掉长 prefill 对短请求的阻塞，目标是把
        **short prefill p95** 压到绝对上限（300 ms）。TTFT 仍单列报，不冒充恢复。

    这是**预注册的分动作判据**（conf/s10.yaml），不是"看结果挑一个量"：
    len 的 TTFT 在 S7 已实测 after 675.9 vs base 225.7，物理上回不去；
    继续拿 TTFT 判它，只会得到"隔离无效"的错误结论。
    """
    cfg = spec["judgement"]["effect"]
    by = cfg.get("by_action") or {}
    acfg = by.get(action_type) or by.get("default") or {}
    mode = acfg.get("mode", "rel_baseline")
    tol = float(acfg.get("tolerance_pct", cfg.get("tolerance_pct", 15)))
    metric = acfg.get("metric", "short.ttft_ms.p95")
    out: dict[str, Any] = {
        "action_type": action_type,
        "metric": metric,
        "mode": mode,
        "tolerance_pct": tol if mode == "rel_baseline" else None,
        "target_ms": acfg.get("target_ms") if mode == "abs_max" else None,
    }

    if mode == "rel_baseline":
        b, a = _num(base_ttft), _num(after_ttft)
        if b is None or a is None or b <= 0:
            return {**out, "verdict": NOT_MEASURED, "reason": "基线或处置段 TTFT 无样本"}
        # v4：单侧——"回到基线或更好"都算效果。把"更好"也判 fail 会在
        # 基线本身接近 SLO 时把有效处置否掉（a-conc-p13：after 236 vs base 370）。
        rel = (a - b) / b * 100.0
        p95_ok = a <= b * (1.0 + tol / 100.0)
        require_event = bool(acfg.get("require_event", True))
        out.update(p95_after_ms=round(a, 1), p95_base_ms=round(b, 1),
                   offset_pct=round(rel, 1), p95_ok=p95_ok,
                   direction="one_sided_not_worse")
        if require_event and breach_after is None:
            return {**out, "verdict": NOT_MEASURED, "event_ok": None,
                    "reason": "处置段的告警数据缺失（该 run 未跑 diagnose）"}
        event_ok = None if not require_event else (int(breach_after) == 0)
        out.update(breach_windows_after=None if breach_after is None else int(breach_after),
                   event_ok=event_ok,
                   verdict=PASS if (p95_ok and event_ok is not False) else FAIL)
        if not p95_ok:
            out["reason"] = f"处置段 {a:.1f} ms 高于基线 {b:.1f} × (1+{tol:.0f}%)"
        elif event_ok is False:
            out["reason"] = f"处置段仍有 {int(breach_after)} 个越线窗（应静默）"
        return out

    if mode == "abs_max":
        target = _num(acfg.get("target_ms"))
        floor = _num(acfg.get("fault_prefill_floor_ms"))
        b, f, a = _num(base_prefill), _num(fault_prefill), _num(after_prefill)
        require_event = bool(acfg.get("require_event", True))
        require_dir = bool(acfg.get("require_ttft_direction", False))
        if target is None:
            return {**out, "verdict": NOT_MEASURED, "reason": "abs_max 缺 target_ms"}
        if b is None or f is None or a is None:
            return {**out, "verdict": NOT_MEASURED,
                    "reason": "基线/故障/处置段的 prefill 有缺样本"}
        mech_ok = True if floor is None else f >= floor
        out.update(p95_prefill_base_ms=round(b, 1), p95_prefill_fault_ms=round(f, 1),
                   p95_prefill_after_ms=round(a, 1), target_ms=round(target, 1),
                   fault_prefill_floor_ms=floor, mechanism_ok=mech_ok)
        if not mech_ok:
            return {**out, "verdict": NOT_MEASURED,
                    "reason": f"故障段 prefill {f:.1f} < {floor:.1f} ms：机制没被证明"}
        p95_ok = a <= target
        # 方向：处置后 TTFT 不许比故障段更差。len 不要求回基线，但必须"有改善"。
        fa, aa = _num(fault_ttft), _num(after_ttft)
        dir_ok = None
        if require_dir:
            dir_ok = (fa is not None and aa is not None and aa < fa)
            if not dir_ok:
                out.update(ttft_direction_ok=False,
                           p95_ttft_fault_ms=None if fa is None else round(fa, 1),
                           p95_ttft_after_ms=None if aa is None else round(aa, 1))
                return {**out, "verdict": FAIL,
                        "reason": "处置后 TTFT 未低于故障段（方向不成立）"}
            out.update(ttft_direction_ok=True,
                       p95_ttft_fault_ms=round(fa, 1),
                       p95_ttft_after_ms=round(aa, 1))
        if require_event:
            if breach_after is None:
                return {**out, "verdict": NOT_MEASURED, "event_ok": None,
                        "reason": "处置段的告警数据缺失（该 run 未跑 diagnose）"}
            event_ok = int(breach_after) == 0
        else:
            # 机制判据不要求 TTFT 静默：len 的 TTFT 仍会越线，报告单列。
            event_ok = None
        out.update(p95_ok=p95_ok,
                   breach_windows_after=None if breach_after is None else int(breach_after),
                   event_ok=event_ok,
                   verdict=PASS if (p95_ok and (event_ok is not False)) else FAIL)
        if not p95_ok:
            out["reason"] = f"处置段 short prefill {a:.1f} ms > {target:.1f} ms"
        elif event_ok is False:
            out["reason"] = f"处置段仍有 {int(breach_after)} 个越线窗（应静默）"
        return out

    return {**out, "verdict": NOT_MEASURED, "reason": f"未知 effect.mode {mode!r}"}


def judge_run_v3(spec: dict[str, Any], *, action_type: str,
                 base_ttft: float | None, fault_ttft: float | None,
                 after_ttft: float | None,
                 base_prefill: float | None, fault_prefill: float | None,
                 after_prefill: float | None,
                 breach_after: int | None,
                 undo_ttft: float | None = None,
                 breach_undo: int | None = None,
                 undo_confirmed: bool = True) -> dict[str, Any]:
    """S10 一个 run 的完整裁决（分动作效果 + 配置回退撤销）。"""
    fv = fault_valid(spec, base_ttft, fault_ttft)
    eff = effect_v3(spec, action_type, base_ttft=base_ttft,
                    fault_ttft=fault_ttft, after_ttft=after_ttft,
                    base_prefill=base_prefill, fault_prefill=fault_prefill,
                    after_prefill=after_prefill, breach_after=breach_after)
    und = (undo_v3(spec, base_ttft=base_ttft, after_ttft=after_ttft,
                   undo_ttft=undo_ttft, breach_undo=breach_undo,
                   confirmed=undo_confirmed)
           if (undo_ttft is not None or breach_undo is not None) else None)

    if fv["verdict"] == NOT_MEASURED:
        return {"spec_version": 3, "verdict": NOT_MEASURED, "fail_mode": "not_measured",
                "fault_valid": fv, "effect": eff, "undo": und,
                "reason": fv.get("reason", "故障判据没数据")}
    if fv["verdict"] == FAIL:
        eff = {**eff, "verdict": NOT_MEASURED, "reason": "故障未成立，不判处置效果"}
        if und is not None:
            und = {**und, "verdict": NOT_MEASURED, "reason": "故障未成立，不判撤销"}
        return {"spec_version": 3, "verdict": NOT_MEASURED, "fail_mode": "no_fault",
                "fault_valid": fv, "effect": eff, "undo": und,
                "reason": f"故障段 {fv.get('p95_fault_ms')} ms 未过 "
                          f"{fv.get('threshold_ms')} ms（倍数 {fv.get('ratio_to_base')}）"}

    verdicts = [eff["verdict"]] + ([und["verdict"]] if und else [])
    if NOT_MEASURED in verdicts:
        overall, fail_mode = NOT_MEASURED, "not_measured"
    elif FAIL in verdicts:
        overall, fail_mode = FAIL, None
    else:
        overall, fail_mode = PASS, None
    return {"spec_version": 3, "verdict": overall, "fail_mode": fail_mode,
            "fault_valid": fv, "effect": eff, "undo": und}



def undo_v3(spec: dict[str, Any], *, base_ttft: float | None,
            after_ttft: float | None, undo_ttft: float | None,
            breach_undo: int | None, confirmed: bool = True) -> dict[str, Any]:
    """S10 撤销判据：**配置已回退 + 延迟没有比处置后更差**。

    撤销要验证的是"变更可逆"（账本 executed/undone + config_changes 回到 apply 前值），
    不是"30 s 内重现同样故障幅度"。评估数据实测：
      a-conc-s903：故障 2629 / 处置后 282 / 撤销后 262（30 s 没重建）
      a-conc-p10：故障 641 / 处置后 210 / 撤销后 261
    若按"≥1.5× 基线"或"undo > after"判，两次都会把已执行的撤销判失败。
    判据：`undo >= undo_min_ratio_after × after`（默认 1.0；v4 取 0.90，容忍噪声），
    且 `confirmed=True`（动作已 executed，账本会写 undone）。`breach_undo` 只报不判。
    """
    cfg = spec["judgement"]["undo"]
    floor = float(cfg.get("undo_min_ratio_after", 1.0))
    b, a, u = _num(base_ttft), _num(after_ttft), _num(undo_ttft)
    if b is None or a is None or u is None or b <= 0:
        return {"verdict": NOT_MEASURED, "reason": "基线/处置/撤销段有缺样本"}
    threshold = floor * a
    p95_ok = u >= threshold
    confirm_ok = (not bool(cfg.get("confirm_required", False))) or bool(confirmed)
    out: dict[str, Any] = {
        "undo_min_ratio_after": floor,
        "p95_undo_ms": round(u, 1),
        "p95_after_ms": round(a, 1),
        "p95_base_ms": round(b, 1),
        "threshold_ms": round(threshold, 1),
        "ratio_to_base": round(u / b, 2),
        "ratio_to_after": round(u / a, 2) if a else None,
        "p95_ok": p95_ok,
        "confirmed": bool(confirmed),
        "breach_windows_undo": None if breach_undo is None else int(breach_undo),
        "event_gate": "report_only",
        "verdict": PASS if (p95_ok and confirm_ok) else FAIL,
    }
    if not confirm_ok:
        out["reason"] = "撤销动作未 confirmed（未执行或账本未回退）"
    elif not p95_ok:
        out["reason"] = (f"撤销段 {u:.1f} ms 低于 {floor:.2f}×处置后 {a:.1f} "
                         f"= {threshold:.1f} ms")
    return out


def reproducibility(spec: dict[str, Any], a: dict[str, Any],
                    b: dict[str, Any]) -> dict[str, Any]:
    """两个 seed 的可复现性：各自单独成立，且 after 绝对水平接近。

    `a` / `b` 是两个 run 的 judge_run 结果。**只用 after 的绝对值**——
    实测 conc 两条 after 相对差 2.0%，而相对 fault 的降幅差 24.9 pp。
    分母稳，比值才稳；分母不稳，就别用比值。
    """
    pct = float(spec["judgement"]["reproducibility"]["after_abs_diff_pct"])
    va, vb = a.get("verdict"), b.get("verdict")
    aa = _num((a.get("effect") or {}).get("p95_after_ms"))
    ab = _num((b.get("effect") or {}).get("p95_after_ms"))
    out: dict[str, Any] = {"after_abs_diff_pct_max": pct,
                           "each_pass": {"a": va, "b": vb}}
    if aa is None or ab is None:
        out.update(verdict=NOT_MEASURED, reason="有一侧没有 after 段数字")
        return out
    mean = (aa + ab) / 2.0
    diff = abs(aa - ab) / mean * 100.0 if mean else None
    out.update(p95_after_a_ms=round(aa, 1), p95_after_b_ms=round(ab, 1),
               diff_pct=None if diff is None else round(diff, 1))
    both_ok = va == PASS and vb == PASS
    diff_ok = diff is not None and diff <= pct
    out["verdict"] = PASS if (both_ok and diff_ok) else FAIL
    if not both_ok:
        out["reason"] = f"至少一侧未单独成立（a={va}, b={vb}）"
    elif not diff_ok:
        out["reason"] = f"after 绝对差 {diff:.1f}% > {pct:.0f}%"
    return out


def judge_run(spec: dict[str, Any], *, base_p95: float | None,
              fault_p95: float | None, after_p95: float | None,
              breach_after: int | None,
              undo_p95: float | None = None,
              breach_undo: int | None = None) -> dict[str, Any]:
    """一个 run 的完整裁决。`undo_*` 只有撤销动作才传。

    裁决顺序有讲究：先证故障成立，再谈效果，最后谈撤销。
    故障不成立时，效果与撤销一律 `not_measured`（不是 fail）——
    没坏过的系统谈不上"治好"，也谈不上"撤销后回到坏"。
    """
    fv = fault_valid(spec, base_p95, fault_p95)
    eff = effect(spec, base_p95, after_p95, breach_after)
    und = (undo(spec, base_p95, undo_p95, breach_undo)
           if (undo_p95 is not None or breach_undo is not None) else None)

    if fv["verdict"] == NOT_MEASURED:
        return {"spec_version": 2, "verdict": NOT_MEASURED, "fail_mode": "not_measured",
                "fault_valid": fv, "effect": eff, "undo": und,
                "reason": fv.get("reason", "故障判据没数据")}
    if fv["verdict"] == FAIL:
        # 故障没成立：处置效果无从谈起，且不许把"没坏过"当"治好了"
        eff = {**eff, "verdict": NOT_MEASURED, "reason": "故障未成立，不判处置效果"}
        if und is not None:
            und = {**und, "verdict": NOT_MEASURED, "reason": "故障未成立，不判撤销"}
        return {"spec_version": 2, "verdict": NOT_MEASURED, "fail_mode": "no_fault",
                "fault_valid": fv, "effect": eff, "undo": und,
                "reason": f"故障段 {fv.get('p95_fault_ms')} ms 未过 "
                          f"{fv.get('threshold_ms')} ms（倍数 {fv.get('ratio_to_base')}）"}

    verdicts = [eff["verdict"]] + ([und["verdict"]] if und else [])
    if NOT_MEASURED in verdicts:
        overall, fail_mode = NOT_MEASURED, "not_measured"
    elif FAIL in verdicts:
        overall, fail_mode = FAIL, None
    else:
        overall, fail_mode = PASS, None
    return {"spec_version": 2, "verdict": overall, "fail_mode": fail_mode,
            "fault_valid": fv, "effect": eff, "undo": und}


def incident_counts(store: Any, run_id: str, spec: dict[str, Any],
                    wins: list[Any]) -> dict[str, dict[str, int | None]]:
    """按段统计告警：`{段名: {"windows": 越线窗数, "heads": 事件头数}}`。

    **判据用的是 `windows`，不是 `heads`。** 这不是风格问题，是踩出来的：
    S4 的事件合并会把相邻窗并进同一条 `event_key` 链，于是"处置段一直在越线"
    可以表现为"处置段事件头数 = 0"（a-len-p3 就是：w3/w4 实测 2201/1349 ms，
    但两条告警被并进了 w01 的事件）。拿 heads 判"静默"会把一直在坏读成静默。
    `heads` 仍然返回，因为它对"这是不是一个新事件"是有信息的，只是不能当判据。

    该 run 一条 incidents 都没有 → 全部 None。**"没诊断过"与"诊断了但没告警"
    是两件事**，不能都读成 0（v1 把 arrival 五组的空表读成了"判据没成立"）。

    为什么必须读库：事件是派生量，只能读**落库的**结果，不可读 dry-run 的内存值。
    S6 最贵的一课就是"内存里算出来的数会恰好支持你的结论"（报告 §5.1）。
    """
    total = store.conn.execute(
        "SELECT COUNT(*) FROM incidents WHERE run_id=?", (run_id,)).fetchone()[0]
    if not total:
        return {k: {"windows": None, "heads": None} for k in spec["timeline"]["segments"]}
    out: dict[str, dict[str, int | None]] = {}
    for name, idxs in spec["timeline"]["segments"].items():
        by = {w.index: w for w in wins}
        if any(i not in by for i in idxs):
            out[name] = {"windows": None, "heads": None}
            continue
        lo, hi = by[idxs[0]].start_ns, by[idxs[-1]].end_ns
        ins = ("SELECT COUNT(DISTINCT window_start_ns), "
               "COUNT(DISTINCT CASE WHEN merged_into IS NULL THEN window_start_ns END) "
               "FROM incidents WHERE run_id=? AND window_start_ns >= ? AND window_start_ns < ?")
        w, h = store.conn.execute(ins, (run_id, int(lo), int(hi))).fetchone()
        out[name] = {"windows": int(w or 0), "heads": int(h or 0)}
    return out
