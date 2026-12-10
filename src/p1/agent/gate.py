"""S6 执行闸门：**没批准就不许动系统**。

这里只做一件事，但它决定 C 红线（"处置动作未经人工 approve 直接执行 = 实验作废"）
是**代码里的前置条件**还是**文档里的提醒**。

为什么不能靠"流程上先 approve"：脚本可以绕过任何没写进代码的顺序。
所以执行入口（run.py 的处置调度、`s6_act.py execute`）都必须先过这一关，
读的是**账本**而不是内存里的变量——账本是唯一事实来源（B.15）。

本模块**不执行任何动作**，也不读真值标签（B.12）。
"""

from __future__ import annotations

from typing import Any


def require_approved(store: Any, action_id: str) -> dict[str, Any]:
    """要求该 action 的**当前状态**是 approved，且批准人是人。否则抛 RuntimeError。

    三条拒绝理由都写成"为什么"，因为这三条各自对应一次真实的事故类型：

    - 没有这个 action：拿到了一个不存在的 id（打字/复制错误）就去改系统；
    - 状态不是 approved：最常见的是 proposed 就想执行 —— 闸门形同虚设的那种事故；
    - actor 不是 human:*：脚本自批，等于没有闸门。

    注意"批准过"不算数：必须是**当前**状态。已经 executed 的再执行一次，
    等于把同一个变更打两遍，第二个观察窗会把历史数据污染成"两次处置"。
    """
    state = store.current_action_state(action_id)
    if state is None:
        raise RuntimeError(f"action_id={action_id} 不在账本里：先 propose 再执行")
    status = str(state["status"])
    if status != "approved":
        raise RuntimeError(
            f"action_id={action_id} 当前状态是 {status!r}，必须是 'approved' 才能执行。"
            f"（B.15：未经人工 approve 直接执行 = 实验作废）")
    actor = str(state["actor"] or "")
    if not actor.startswith("human:"):
        raise RuntimeError(
            f"action_id={action_id} 的批准人 actor={actor!r}，必须是 human:<name>；"
            f"脚本自批不算人工批准")
    return {"action_id": action_id, "approved_by": actor,
            "target_config_version": state["target_config_version"],
            "observe_window_s": state["observe_window_s"]}
