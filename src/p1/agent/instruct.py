"""S6 指令解析：把一条**结构化**处置指令变成 (incident_id, action_type, 参数)。

## 为什么不做自由文本

"把并发上限调回去"这句话，解析错一个词就是把系统往错的方向改，而且错得没痕迹。
本项目不把"猜用户意思"混进**执行路径**：指令是一条严格三元组

    <incident_id> <action_type> [key=value ...]

例：
    c-conc-s101:service_queue_wait_p95_high:w002 restore_config max_num_seqs=15

好处不是省事，是**可校验**：拼错了立刻报错，而不是被"理解"成另一个动作。
若将来要接自然语言，正确的分工是"LLM 生成结构化指令 + 人复核"，
而不是让执行路径直接吃自由文本。

## 本模块不做什么

- 不判断该不该处置（那是 `propose.py` 的事）
- 不读真值标签（B.12）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from p1.observe.writer import ACTION_TYPES


@dataclass
class Instruction:
    incident_id: str
    action_type: str
    params: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"incident_id": self.incident_id, "action_type": self.action_type,
                "params": dict(self.params)}


def parse(text: str) -> Instruction:
    """严格解析。任何一处不合语法就抛 ValueError，不做"尽量理解"。"""
    parts = str(text or "").split()
    if len(parts) < 2:
        raise ValueError(
            f"指令格式：<incident_id> <action_type> [key=value ...]，收到 {text!r}")
    incident_id, action_type = parts[0], parts[1]
    if action_type not in ACTION_TYPES:
        raise ValueError(
            f"第二个词必须是动作，{list(ACTION_TYPES)}；收到 {action_type!r}。"
            f"（本项目不解析自由文本：拼错的指令要报错，不能被「理解」成另一个动作）")

    params: dict[str, Any] = {}
    for token in parts[2:]:
        if "=" not in token:
            raise ValueError(f"参数必须是 key=value，收到 {token!r}（不做自由文本解析）")
        k, v = token.split("=", 1)
        if not k:
            raise ValueError(f"参数名不能为空：{token!r}")
        if k in params:
            raise ValueError(f"参数 {k!r} 重复给值，不知道该信哪个")
        params[k] = _coerce(v)

    if not incident_id.strip():
        raise ValueError("incident_id 不能为空")
    return Instruction(incident_id=incident_id, action_type=action_type, params=params)


def _coerce(v: str) -> Any:
    """数值参数转成数：`max_num_seqs=15` 应该是 15，不是字符串 "15"。

    只处理整数与浮点；其余留字符串（如配置版本标签）。转不动就留原样，
    不在这一层猜类型。
    """
    s = v.strip()
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return s
