"""S6 提案生成：一条诊断 → 一份可审的方案（影响面 / 预期收益 / 回滚方案）。

## 三条不许绕过的规则

1. **`primary_cause` 为 NULL 时不出提案。** "不知道该修什么就不要动手"——
   这是 S5 那 3 条"证据不足"诊断在 S6 的直接用途，不是边角料。
2. **动作必须与根因对应**（`conf/s6.yaml::actions.cause_map`）。
   对到达率突增去做"恢复并发上限"，是在修一个没坏的东西；
   而修错方向的处置会被观察窗"验证为有效"（因为负载变了），这比不修更危险。
3. **预期收益必须有基线支撑**。基线取**同一个 run 的 w0**（预注册的基线窗）。
   拿不到基线就不写收益——不许拍一个"预计降 40%"然后让观察窗去追它。

## 数字从哪来（C 红线）

- 当前值：`incidents.observed_value`（这条告警测到的数），
- 基线：同 run w0 的 short ttft p95，用 `rules` 的窗口与派生量现算（B.8 同一定义处），
- 影响面：`incidents.evidence_json.affected_request_ids` 的条数与 `n_affected`，
- 目标配置版本：`v-<run_id>-<key>-<value>`，与 `config_changes.config_version` 同一标签，
  所以执行后能靠它把"这次处置"和"那次配置变更" join 起来。

提案里出现的每个数都能指到一个 request_id 或一行 config_changes，否则不写。
"""

from __future__ import annotations

from typing import Any

from p1.agent import instruct
from p1.diag import rules as dg
from p1.metrics import timing


class ProposalRefused(RuntimeError):
    """拒绝出提案。**这是一个合法结论**，不是失败。

    与异常的区别在于语义：拒绝是"这个处置不该做"，异常是"程序坏了"。
    调用方（CLI / run.py）应当把拒绝原因印出来或写进账本，不许静默吞掉。
    """


S6_SPECS = {1: "conf/s6.yaml", 2: "conf/s6_v2.yaml", 3: "conf/s10.yaml", 4: "conf/s10_v2.yaml"}


def load_spec(path: Any = None, version: int | None = None) -> dict[str, Any]:
    """读 S6 预注册判据。只认 preregistered 的文件（B.10）。

    `version` 是**判据版本**，不是"最新版"：
      - 1（默认）→ `conf/s6.yaml`      —— 历史数据只能按它判，行为一字不动；
      - 2        → `conf/s6_v2.yaml`   —— S7 holdout 的锚换成 baseline；
      - 3        → `conf/s10.yaml`     —— S10 v3（pilot；902/903 不进终局）；
      - 4        → `conf/s10_v2.yaml`  —— S10 v4：effect 只看段 p95；撤销看配置回退。

    默认仍是 1 是有意的：账本里已有的 `observed` 行是按 v1 判的，
    改默认值会让"重放一条旧动作"得到一个不同的结论，而账本只追加、不解释历史。
    要按新版判必须显式要，并且结论会带着 `spec_version=3` 写进账本。
    """
    import yaml  # noqa: PLC0415

    from pathlib import Path  # noqa: PLC0415

    from p1.observe import db as obsdb  # noqa: PLC0415

    if path is not None:
        p = Path(path)
    else:
        v = 1 if version is None else int(version)
        if v not in S6_SPECS:
            raise ValueError(f"未知的 S6 判据版本 {v}，只有 {sorted(S6_SPECS)}")
        p = obsdb.REPO_ROOT / S6_SPECS[v]
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not raw.get("preregistered"):
        raise ValueError(f"{p} 未标 preregistered: true，不许当判据来源（B.10）")
    if not (raw.get("actions") or {}).get("cause_map"):
        raise ValueError(f"{p} 缺 actions.cause_map：动作与根因的对应关系必须预注册")
    # 判据版本的自我声明必须和文件名对得上，否则"按哪版判的"会变成口头约定
    declared = raw.get("version")
    if path is None and declared is not None and int(declared) != int(version or 1):
        raise ValueError(f"{p.name} 声明 version={declared}，与请求的版本不一致")
    return raw


def baseline_p95(store: Any, run_id: str) -> tuple[float | None, int]:
    """同 run 基线窗（w0）的 short ttft p95。

    窗口与派生量复用 `rules`，不另写一套（B.8）。样本不足就返回 (None, n)，
    不拿"半个窗"凑数。
    """
    run = store.conn.execute(
        "SELECT load_t0_ns, discard_start_s, duration_s FROM runs WHERE run_id=?",
        (run_id,)).fetchone()
    if run is None or run["load_t0_ns"] is None:
        return None, 0
    _rules, det = dg.load_rules()
    wins = dg.build_windows(int(run["load_t0_ns"]), float(run["discard_start_s"] or 0.0),
                            float(run["duration_s"]), float(det.get("window_s", 15)))
    if not wins:
        return None, 0
    w0 = wins[0]
    values = [s.ttft_ms for planned_ns, s in dg.collect_samples(store.conn, run_id)
              if w0.start_ns <= planned_ns < w0.end_ns
              and s.prompt_class == "short" and s.status == "success"
              and s.ttft_ms is not None]
    if not values:
        return None, 0
    return timing.pct(values, 0.95), len(values)


def _latest_diagnosis(store: Any, incident_id: str) -> Any:
    return store.conn.execute(
        "SELECT * FROM diagnoses WHERE incident_id=? "
        "ORDER BY created_at_ns DESC, engine_version DESC LIMIT 1",
        (incident_id,)).fetchone()


def _incident(store: Any, incident_id: str) -> Any:
    return store.conn.execute(
        "SELECT * FROM incidents WHERE incident_id=?", (incident_id,)).fetchone()


def undo_criterion(spec: dict[str, Any]) -> dict[str, str]:
    """撤销动作的**验收口径**，按判据版本渲染成三句人话（回滚方案 / 预期收益 / 短标签）。

    为什么不能写死一句话：S6 时这里印的是"相差 ≤25%（`conf/s6.yaml`）"，
    而 v2 的撤销判据换成了"≥1.5× 基线 + 越线窗重现"、且只看 w6。
    写死的结果不是数字旧了，而是**批的和判的不是一件事** —— 批准的人读到 A，
    门禁按 B 裁。这比算错一个数更难发现。

    另一个坑：v2 的 `undo` 里根本没有 `tolerance_pct` 这个键（它叫 `undo_rel_floor`），
    照抄 v1 的读法会直接 KeyError —— 好在是在提案阶段炸，不是跑到一半炸。
    """
    j = spec["judgement"]["undo"]
    if int(spec.get("version") or 1) >= 4:
        w = j.get("eval_windows") or spec["timeline"]["segments"]["undo"]
        win = "w" + "+w".join(str(x) for x in w)
        floor = float(j.get("undo_min_ratio_after", 0.90))
        return {
            "short": f"配置回退 + p95 ≥{floor:g}×处置后",
            "sentence": (f"撤销后按 {win} 复核：配置已回退（账本 executed/undone）"
                         f"且 p95 ≥{floor:g}×处置后（conf/s10_v2.yaml::judgement.undo）"),
            "expect": (f"预期配置回到 apply 前值；{win} 的 short ttft 不低于处置后的 "
                       f"{floor*100:.0f}%；越线窗只报不判"),
        }
    if int(spec.get("version") or 1) >= 3:
        w = j.get("eval_windows") or spec["timeline"]["segments"]["undo"]
        win = "w" + "+w".join(str(x) for x in w)
        floor = float(j.get("undo_dir_floor", 1.05))
        return {
            "short": f"p95 ≥ max(基线, {floor:g}×处置后)",
            "sentence": (f"撤销后按 {win} 复核 p95 ≥ max(基线, {floor:g}×处置后)"
                         f"（conf/s10.yaml::judgement.undo）"),
            "expect": (f"预期 {win} 的 short ttft p95 回到变更前方向："
                       f"高于基线与处置后；撤销段越线窗只报不判"),
        }
    if int(spec.get("version") or 1) >= 2:
        w = j.get("eval_windows") or spec["timeline"]["segments"]["undo"]
        win = "w" + "+w".join(str(x) for x in w)
        rel = float(j["undo_rel_floor"])
        spec_name = "conf/s10.yaml" if int(spec.get("version") or 1) >= 3 else "conf/s6_v2.yaml"
        return {
            "short": f"p95 ≥{rel:g}× 基线且该段有越线窗",
            "sentence": (f"撤销后按 {win} 复核 p95 ≥{rel:g}× 基线，"
                         f"且该段有越线窗（{spec_name}::judgement.undo）"),
            "expect": (f"预期 {win} 的 short ttft p95 回到 ≥{rel:g}× 基线，"
                       f"且撤销段**重新出现越线窗**——撤销=回到故障态，"
                       f"告警重现才是它生效的证据，不是「不再新发」"),
        }
    tol = float(j["tolerance_pct"])
    return {
        "short": f"p95 与处置前相差 ≤{tol:g}%",
        "sentence": (f"撤销后按 w5–w6 复核 p95 与处置前相差 ≤{tol:g}%"
                     f"（conf/s6.yaml::judgement.undo）"),
        "expect": (f"预期回到处置前：short ttft p95 回到故障段水平（容差 {tol:g}%），"
                   f"且不再新发告警"),
    }


def build_proposal(store: Any, ins: instruct.Instruction,
                   spec: dict[str, Any] | None = None,
                   from_value: int | None = None) -> dict[str, Any]:
    """指令 → 提案 dict（三件套 + 执行参数）。拒绝时抛 ProposalRefused。

    **证据 run 与执行 run 不是同一个，这是设计而不是将就**：
    提案必须能在"处置那一跑开始之前"就被批准（D-38 要求先批准后执行），
    所以它只能基于**已经发生过的那次同类故障**（f-conc-s101 的告警）出方案，
    而实际执行发生在下一次同类故障（a-conc-s101）的 51 s。

    由此三条口径：
    - 基线取告警那个 run 的 w0（"上一次同类故障前的正常水平"）；
    - `from` 是**预测值**（上一次故障时的生效配置），执行时以服务返回的 old 为准，
      并写进 config_changes；
    - 目标版本标签只标识**配置状态**（`v-<key>-<value>`），不绑 run——
      否则批准时就得知道未来那个 run 的 id，等于把顺序倒过来。
    """
    spec = spec or load_spec()
    acts = spec["actions"]
    cause_map = {k: v for k, v in acts["cause_map"].items() if v}

    inc = _incident(store, ins.incident_id)
    if inc is None:
        raise ProposalRefused(f"incident_id={ins.incident_id} 不存在")
    if inc["merged_into"] is not None:
        raise ProposalRefused(
            f"{ins.incident_id} 是被合并的告警行（merged_into={inc['merged_into']}）；"
            f"处置的对象是事件头，不是它下面的某个窗口")

    diag = _latest_diagnosis(store, ins.incident_id)
    if diag is None:
        raise ProposalRefused(f"{ins.incident_id} 还没有诊断：先跑 s5_attribute.py")
    cause = diag["primary_cause"]
    if cause is None:
        raise ProposalRefused(
            f"{ins.incident_id} 的诊断是「证据不足」（primary_cause=NULL，"
            f"最高分 {_top_score(diag):.2f}）：不知道该修什么就不要动手（ADR 0007 D-38）")

    expected = cause_map.get(str(cause))
    if expected is None:
        raise ProposalRefused(
            f"根因 {cause!r} 没有对应的处置动作（conf/s6.yaml::actions.cause_map）；"
            f"硬套一个动作等于把「没有方案」伪装成「有方案」")
    if ins.action_type != expected:
        raise ProposalRefused(
            f"根因是 {cause}，对应动作是 {expected}，指令却要求 {ins.action_type}："
            f"修错方向比不修更危险（观察窗会因为负载变化而「验证有效」）")

    run_id = str(inc["run_id"])
    base, base_n = baseline_p95(store, run_id)
    if base is None or base_n < int((spec.get("evaluation") or {})
                                    .get("min_short_samples", 20)):
        # 没有可比基线就不写收益。宁可提案里只写"收益待定"，也不拍一个数。
        raise ProposalRefused(
            f"{run_id} 的基线窗（w0）只有 {base_n} 条 short 成功请求，"
            f"少于 20：没有可比基线就不写预期收益")

    current = float(inc["observed_value"])
    gain_pct = (1 - base / current) * 100 if current else None
    ev = _evidence(inc)
    n_affected = int(ev.get("n_affected") or 0)
    sample_ids = list(ev.get("affected_request_ids") or [])[:3]

    key, to_val, old_val, from_source = _action_params(
        store, run_id, ins, acts, from_value=from_value)
    # 只标识配置状态，不绑 run：批准发生在执行之前（见 docstring 末三条口径）
    target_version = f"v-{key}-{to_val}"
    window_s = _observe_window_s(spec)

    proposal = {
        "impact": (
            f"{key} {old_val}→{to_val}（服务侧热改，不重启、不打断在飞请求）；"
            f"影响窗口 w3–w4；本窗越线请求 {n_affected} 条，例如 {sample_ids}"),
        "expected_gain": (
            f"short ttft p95 从 {current:.0f} ms 回到同 run 基线 {base:.0f} ms"
            f"（w0，n={base_n}），即约 {gain_pct:.0f}%"
            if gain_pct is not None else
            f"当前 {current:.0f} ms，基线不可得：收益待定"),
        "rollback": (
            (f"/admin/isolate 置 on=false 并回单队列" if key == "isolate_long"
             else f"/admin/limit 反向改回 {key}={old_val}")
            + "；" + undo_criterion(spec)["sentence"]),
        "params": {
            "action_type": ins.action_type,
            "config_key": key,
            "from": old_val,
            "to": to_val,
            "target_config_version": target_version,
            "observe_window_s": window_s,
            "run_id": run_id,
            "from_source": from_source,
            "cause": str(cause),
            "baseline_p95_ms": None if base is None else round(float(base), 1),
            "current_p95_ms": round(current, 1),
            "n_affected": n_affected,
        },
        "evidence_refs": {
            "incident_id": str(inc["incident_id"]),
            "diagnosis_id": str(diag["diagnosis_id"]),
            "request_ids": sample_ids,
            "window_start_ns": int(inc["window_start_ns"]),
        },
    }
    return proposal


def _service_default(key: str) -> int:
    """静态服务配置里的值（`conf/service/default.yaml`）。

    为什么可以读：这是公开输入的一部分（服务配置本来就是实验变量），
    不是根因标签。跑过的 run 里如果没出现过这个键的变更，生效值就是它。
    """
    import yaml  # noqa: PLC0415

    from p1.observe import db as obsdb  # noqa: PLC0415

    p = obsdb.REPO_ROOT / "conf/service/default.yaml"
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if key not in raw:
        raise ProposalRefused(f"{p} 里没有 {key}：无法确定当前生效值，不猜")
    return int(raw[key])


def _top_score(diag: Any) -> float:
    import json  # noqa: PLC0415

    try:
        ranked = json.loads(diag["ranked_json"])
        return float(ranked[0]["score"])
    except (ValueError, KeyError, IndexError, TypeError):
        return 0.0


def _evidence(inc: Any) -> dict[str, Any]:
    import json  # noqa: PLC0415

    try:
        return json.loads(inc["evidence_json"])
    except (ValueError, TypeError):
        return {}


def _action_params(store: Any, run_id: str, ins: instruct.Instruction,
                   acts: dict[str, Any], *, from_value: int | None = None
                   ) -> tuple[str, int, int, str]:
    """定 (config_key, 新值, 旧值)。旧值必须来自库里，不许来自指令。

    撤销要靠"旧值"回到原状，而"旧值"只可信账本/配置变更流水（B.15）。
    允许用指令覆盖新值；但若指令给的新值与基线一致（等于没改），直接拒绝。
    """
    if ins.action_type in ("restore_config", "resize_capacity"):
        key = "max_num_seqs"
        row = store.conn.execute(
            "SELECT old_value, new_value, ts_ns FROM config_changes "
            "WHERE run_id=? AND config_key=? ORDER BY ts_ns DESC LIMIT 1",
            (run_id, key)).fetchone()
        if row is not None:
            old_val = int(row["new_value"])      # 当前生效值 = 最近一次变更的新值
            from_source = f"config_changes@{run_id}（最近一次 {key} 变更的新值）"
        elif from_value is not None:
            # 证据 run 里没改过这个键（例如 f-arrival 只动了到达率），
            # 而目标 run 的基座与静态默认不同（a-arrival 基座 10）。
            # 这时只能由操作者显式给旧值——**必须记来源**，不许静默当成默认值。
            old_val = int(from_value)
            from_source = "operator --from（证据 run 无该键变更记录）"
        else:
            # 没有变更记录 = 这次 run 用的是静态服务配置。读它，不猜
            # （静态配置是公开输入，不是标签；读它不违反 B.12）。
            old_val = _service_default(key)
        to_val = int(ins.params.get(
            "max_num_seqs",
            acts[ins.action_type].get("to_max_num_seqs", 15)))
        if to_val == old_val:
            # 这条比"不知道旧值"更常见也更值得说清：基座已经顶到引擎上限，
            # "扩容"在这个系统里无处可扩（ADR 0007 D-39 记的就是这件事）。
            raise ProposalRefused(
                f"{key} 当前已经是 {old_val}，改到 {to_val} 等于没改："
                f"{'已顶到引擎 --max-num-seqs 上限，没有向上余量' if old_val >= 15 else '这不是一次处置'}")
        return key, to_val, old_val, from_source

    if ins.action_type == "isolate_long":
        return ("isolate_long", int(ins.params.get(
            "long_max_num_seqs",
            (acts.get("isolate_long") or {}).get("long_max_num_seqs") or 4)), 0,
                "服务当前未隔离（单队列）")

    raise ProposalRefused(f"动作 {ins.action_type} 在本阶段没有实现（noop 不该出提案）")


def _observe_window_s(spec: dict[str, Any]) -> float:
    """观察窗 = 处置段的长度（conf/s6.yaml::timeline.segments.after）。"""
    tl = spec.get("timeline") or {}
    seg = (tl.get("segments") or {}).get("after") or [3, 4]
    return float(len(seg) * float(tl.get("window_s", 15)))
