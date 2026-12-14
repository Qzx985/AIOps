"""一条命令跑一个 run：起服务 → warmup → 按 manifest 发车 → 落库 → 收尾。

为什么要它自己起停服务，而不是要求人手开一个终端跑 uvicorn：
G1 的第三条判据是「一条命令起停」。任何一步要靠人手补，这条就不成立。
而且服务启动失败（OOM、端口占用、编译缓存坏）必须在这一条命令里暴露，
不能等到人发现 /healthz 连不上再回头翻日志。

命门都在这里，按顺序：
  1. manifest 严格校验（未知键直接报错，防拼错静默）
  2. conf/ 必须干净（AGENT.md B.11）——`git status --porcelain conf/` 必须为空，
     连未跟踪文件也算脏：一个没入库的 manifest 等于没有预注册物证
  3. provenance 进库（commit + conf 哈希 + 脏标记）
  4. 起服务并等 /healthz，失败时把服务日志尾巴打出来
  5. warmup 单独一轮，标记 is_warmup=1，默认查询看不到它（ADR 0001 D-10）
  6. 发车 → 停服务 → 整批入库 → 关 run
  7. summary 从**库里**重算（B.7），不从内存里的结果对象写

异常路径：已经 start_run 过就 finish_run(status='aborted')，不留 running 僵尸。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

from p1.loadgen import open as lg
from p1.metrics import timing
from p1.observe import db as obsdb
from p1.observe.writer import (
    build_run_spec,
    config_change_row,
    provenance,
    request_row,
)

REPO = obsdb.REPO_ROOT
DEFAULT_DB = obsdb.DEFAULT_DB_PATH
RESULTS = REPO / "results"
WARMUP_N = 1
WARMUP_MAX_TOKENS = 8
READY_TIMEOUT_S = 240.0

MANIFEST_KEYS = {
    "run_id", "policy", "seed", "workload", "policy_config", "service_config",
    "model_revision", "engine", "notes",
    # S4：运行中要执行的中性调度。见下方 CONFIG_CHANGE_KEYS 的说明——
    # 这里刻意不叫 fault_*，manifest 是 run.py（src/p1）读的，不许带根因标签（B.12）。
    "config_changes",
    # S6：到点执行的**已批准**处置动作 `[{at_s, action_id, undo_of?}]`。
    # 与 config_changes 的区别不在形状，而在**合法性来源**：config_changes 的凭据是
    # manifest 哈希（预注册），action_plan 的凭据是账本里的 approved 行（人工闸门）。
    # 所以这里只写"第 at_s 秒执行哪个 action_id"，不写它要改什么——
    # 改什么只能从账本读，这样"批准"才真的是执行的前提（ADR 0007 D-38）。
    "action_plan",
    # S6 v2：本 run 的观察窗按**哪一版判据**闭合（`conf/s6.yaml`=1 / `conf/s6_v2.yaml`=2）。
    # 必须写进 manifest 而不是靠命令行开关：判据版本决定"这个处置算不算成功"，
    # 属于跑之前就该定死的东西（B.10）。缺省 1 是为了让 34 份历史 manifest 逐字不变。
    "judgement_spec_version",
}
# 策略参数（S2）：与 policy 一起预注册，跑完不许改。
# max_wait 决定"等待"与"填充"的权衡，放在服务配置里会让它躲过 manifest 哈希，
# 所以必须写在这里，由 run.py 通过 --max-wait-ms 显式传给服务进程。
# S3（ADR 0004 D-18/D-19）：batch_target 决定"攒批"强度，token_budget 决定
# budget 策略的装箱上限。两者都直接改变批大小与容量，同属"跑完不许改"的范畴。
POLICY_KEYS = {"max_wait_ms", "starvation_n", "batch_target", "token_budget"}
WORKLOAD_KEYS = {
    "prompt_mix", "arrival_rate_rps", "duration_s", "max_tokens",
    "max_in_flight", "long_ratio", "discard_start_s",
    # S4：多相位负载。`[{start_s, arrival_rate_rps, prompt_mix}, ...]`，
    # 第 0 相位必须从 0 s 起且与 workload 的基座值一致（否则两处定义打架）。
    "phases",
}
# S4：运行中途要执行的配置变更 `[{at_s, key, value}, ...]`。
#
# **为什么 manifest 里不叫 "fault"**：manifest 由 src/p1/run.py 读取，
# 而 run.py 不属于 eval/。若在这里写 `fault: f-arrival` 或 `fault_onset_s`，
# 等于把故障类别与注入时刻交给一个非 eval 程序读，B.12 的标签隔离当场破掉。
#
# 所以这里只声明"第 at_s 秒把 key 改成 value"——这是一次普通的配置变更，
# 真实运维里本来就看得见（config_changes 表就是为它建的）。
# "这次变更是 f-arrival 类故障的注入"这层对应关系只写在
# eval/ground_truth/<run_id>.json 里，只有 eval/ 下程序能读。
CONFIG_CHANGE_KEYS = {"at_s", "key", "value"}
# 目前只支持热改组批器的并发上限（D-25）。不许在这里悄悄塞引擎参数：
# 引擎参数改了必须重启，那是另一条路，不能伪装成热改。
CONFIG_CHANGE_ALLOWED = {"max_num_seqs", "token_budget"}


@dataclass
class Manifest:
    run_id: str
    policy: str
    seed: int
    prompt_mix: str
    arrival_rate_rps: float
    duration_s: float
    max_tokens: int
    max_in_flight: int
    long_ratio: float
    discard_start_s: float
    max_wait_ms: float
    max_wait_specified: bool
    starvation_n: int
    starvation_n_specified: bool
    batch_target: int
    batch_target_specified: bool
    token_budget: int | None
    token_budget_specified: bool
    service_config: str
    model_revision: str
    engine: str
    notes: str
    path: Path
    # S4：None 表示单相位（= S3 及之前的行为）
    phases: list[lg.Phase] | None = None
    config_changes: list[dict[str, Any]] = field(default_factory=list)
    # S6：到点执行的已批准处置动作
    action_plan: list[dict[str, Any]] = field(default_factory=list)
    # S6 v2：观察窗按哪一版判据闭合。1 = conf/s6.yaml（历史口径），2 = conf/s6_v2.yaml
    judgement_spec_version: int = 1

    @property
    def fault_phase_start_s(self) -> float | None:
        """第 2 相位（若存在）的起始秒。中性：只问"负载什么时候换了脸"。"""
        if not self.phases or len(self.phases) < 2:
            return None
        return self.phases[1].start_s

    @classmethod
    def load(cls, path: str | Path) -> "Manifest":
        p = Path(path)
        if not p.is_absolute():
            p = REPO / p
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        unknown = set(raw) - MANIFEST_KEYS
        if unknown:
            raise ValueError(f"manifest 有未知键 {sorted(unknown)}（{p}）")
        wl = raw.get("workload") or {}
        unknown_wl = set(wl) - WORKLOAD_KEYS
        if unknown_wl:
            raise ValueError(f"manifest.workload 有未知键 {sorted(unknown_wl)}（{p}）")
        pc = raw.get("policy_config") or {}
        unknown_pc = set(pc) - POLICY_KEYS
        if unknown_pc:
            raise ValueError(f"manifest.policy_config 有未知键 {sorted(unknown_pc)}（{p}）")
        # 这里只校验键名，不强制存在：既有 run 的 manifest 已入库、哈希不可改写，
        # 强制要求会让 `make accept` 读不了历史 run。真正"必须预注册"的检查在
        # check_env 里——那里只对**要开跑的** run 生效。
        missing = {"run_id", "policy", "seed", "workload"} - set(raw)
        if missing:
            raise ValueError(f"manifest 缺必填项 {sorted(missing)}（{p}）")
        for k in ("prompt_mix", "arrival_rate_rps", "duration_s", "max_tokens",
                  "max_in_flight"):
            if k not in wl:
                raise ValueError(f"manifest.workload 缺 {k}（{p}）")
        phases = _parse_phases(wl.get("phases"), p)
        changes = _parse_config_changes(raw.get("config_changes"), p)
        _check_changes_vs_policy(str(raw["policy"]), changes, p)
        plan = _parse_action_plan(raw.get("action_plan"), p)
        spec_ver = int(raw.get("judgement_spec_version") or 1)
        if spec_ver not in (1, 2, 3, 4):
            raise ValueError(
                f"judgement_spec_version 只支持 1（conf/s6.yaml）、2（conf/s6_v2.yaml）"
                f"、3（conf/s10.yaml）或 4（conf/s10_v2.yaml），拿到 {spec_ver}（{p}）")
        if spec_ver != 1 and not plan:
            # 允许，但要写清楚语义：`judgement_spec_version` 说的是"这个 run 按哪版判据判"，
            # 与有没有 action_plan 无关。有动作时它决定 observe 用哪版；没有动作时
            # （正常组 / holdout 对照）它只影响 `make eval` 的判据来源。
            # 早先这里要求"v2 必须配 action_plan"，是为了挡"给一个没有被判的东西贴版本号"，
            # 但正常组确实要被判（误报为 0），所以放行。
            pass
        return cls(
            run_id=str(raw["run_id"]),
            policy=str(raw["policy"]),
            seed=int(raw["seed"]),
            prompt_mix=str(wl["prompt_mix"]),
            arrival_rate_rps=float(wl["arrival_rate_rps"]),
            duration_s=float(wl["duration_s"]),
            max_tokens=int(wl["max_tokens"]),
            max_in_flight=int(wl["max_in_flight"]),
            long_ratio=float(wl.get("long_ratio", 0.5)),
            discard_start_s=float(wl.get("discard_start_s", 0.0)),
            max_wait_ms=float(pc.get("max_wait_ms", 0.0)),
            max_wait_specified=("max_wait_ms" in pc),
            starvation_n=int(pc.get("starvation_n", 3)),
            starvation_n_specified=("starvation_n" in pc),
            batch_target=int(pc.get("batch_target", 1)),
            batch_target_specified=("batch_target" in pc),
            token_budget=(int(pc["token_budget"]) if "token_budget" in pc else None),
            token_budget_specified=("token_budget" in pc),
            service_config=str(raw.get("service_config", "conf/service/default.yaml")),
            model_revision=str(raw.get("model_revision", "")),
            engine=str(raw.get("engine", "")),
            notes=str(raw.get("notes", "")),
            path=p,
            phases=phases,
            config_changes=changes,
            action_plan=plan,
            judgement_spec_version=spec_ver,
        )


def _parse_phases(raw: Any, p: Path) -> list[lg.Phase] | None:
    """manifest.workload.phases → [lg.Phase]。缺失即 None（单相位）。"""
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"workload.phases 必须是非空列表（{p}）")
    out: list[lg.Phase] = []
    for i, ph in enumerate(raw):
        if not isinstance(ph, dict):
            raise ValueError(f"workload.phases[{i}] 必须是映射（{p}）")
        unknown = set(ph) - {"start_s", "arrival_rate_rps", "prompt_mix"}
        if unknown:
            raise ValueError(f"workload.phases[{i}] 有未知键 {sorted(unknown)}（{p}）")
        for k in ("start_s", "arrival_rate_rps", "prompt_mix"):
            if k not in ph:
                raise ValueError(f"workload.phases[{i}] 缺 {k}（{p}）")
        out.append(lg.Phase(start_s=float(ph["start_s"]),
                            rate=float(ph["arrival_rate_rps"]),
                            prompt_mix=str(ph["prompt_mix"])))
    # 相位表本身的约束（首相位从 0 起、严格递增、rate>0）交给 build_plan 统一校验，
    # 但 duration 上界在这里先挡一次：它属于 manifest 自洽性，与 plan 无关。
    for i, ph in enumerate(out):
        if ph.start_s <= 0 and i > 0:
            raise ValueError(f"workload.phases[{i}].start_s 必须 > 0（{p}）")
        if i and ph.start_s <= out[i - 1].start_s:
            raise ValueError(f"workload.phases 必须按 start_s 递增（{p}）")
    if out[0].start_s != 0:
        raise ValueError(f"workload.phases[0].start_s 必须为 0（{p}）")
    return out


def _parse_config_changes(raw: Any, p: Path) -> list[dict[str, Any]]:
    """manifest.config_changes → [{at_s, key, value}]。

    只校验形状与允许的键；"这条变更正好就是某类故障的注入"这层意思
    **不在这个文件里出现**（B.12），只写在 eval/ground_truth/。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"config_changes 必须是列表（{p}）")
    out: list[dict[str, Any]] = []
    for i, ch in enumerate(raw):
        if not isinstance(ch, dict):
            raise ValueError(f"config_changes[{i}] 必须是映射（{p}）")
        unknown = set(ch) - CONFIG_CHANGE_KEYS
        if unknown:
            raise ValueError(f"config_changes[{i}] 有未知键 {sorted(unknown)}（{p}）")
        for k in ("at_s", "key", "value"):
            if k not in ch:
                raise ValueError(f"config_changes[{i}] 缺 {k}（{p}）")
        if ch["key"] not in CONFIG_CHANGE_ALLOWED:
            raise ValueError(
                f"config_changes[{i}].key={ch['key']!r} 不可热改；"
                f"目前只允许 {sorted(CONFIG_CHANGE_ALLOWED)}。"
                f"引擎参数（如引擎侧 max_num_seqs）改动必须重启服务，不能伪装成热改"
                f"（ADR 0005 D-25）（{p}）")
        out.append({"at_s": float(ch["at_s"]), "key": str(ch["key"]),
                    "value": ch["value"]})
    prev = -1.0
    for i, ch in enumerate(out):
        if ch["at_s"] <= prev:
            raise ValueError(f"config_changes 必须按 at_s 严格递增（第 {i} 项）（{p}）")
        if ch["at_s"] <= 0:
            raise ValueError(f"config_changes[{i}].at_s 必须 > 0（{p}）")
        prev = ch["at_s"]
    return out


def _check_changes_vs_policy(policy: str, changes: list[dict[str, Any]], p: Path) -> None:
    """`token_budget` 只在 fcfs/passthrough 臂上才是"无关变更"（ADR 0006 D-34）。

    对 budget 臂它是**生效参数**（装箱直接读它），热改它就是一次真实的容量变化。
    所以这种组合在**解析阶段**就拒掉，而不是等服务返回 409——
    让一个"本该是混淆项"的变更在 45 s 时把真故障顺手种进去，是最坏的一种失败。
    """
    if policy == "budget":
        for ch in changes:
            if ch["key"] == "token_budget":
                raise ValueError(
                    f"policy=budget 时不许热改 token_budget（at_s={ch['at_s']:g}）："
                    f"它是 budget 臂的生效参数，改它就是真故障，不是「无关变更」"
                    f"（conf/s5.yaml::unrelated_change.guard）（{p}）")


ACTION_PLAN_KEYS = {"at_s", "action_id", "undo_of"}


def _parse_action_plan(raw: Any, p: Path) -> list[dict[str, Any]]:
    """manifest.action_plan → `[{at_s, action_id, undo_of}]`。

    这里只校验形状。**动作的内容与合法性都不在这里**：
    改什么写在账本的 `proposal_json` 里，能不能改看账本的 `approved` 行。
    manifest 只是"什么时候执行"，凭据是预注册哈希；执行凭据是人工批准（D-38）。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"action_plan 必须是列表（{p}）")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"action_plan[{i}] 必须是映射（{p}）")
        unknown = set(item) - ACTION_PLAN_KEYS
        if unknown:
            raise ValueError(f"action_plan[{i}] 有未知键 {sorted(unknown)}（{p}）")
        if "at_s" not in item or "action_id" not in item:
            raise ValueError(f"action_plan[{i}] 缺 at_s / action_id（{p}）")
        out.append({"at_s": float(item["at_s"]), "action_id": str(item["action_id"]),
                    "undo_of": (None if item.get("undo_of") is None
                                else str(item["undo_of"]))})
    prev = -1.0
    for i, item in enumerate(out):
        if item["at_s"] <= prev:
            raise ValueError(f"action_plan 必须按 at_s 严格递增（第 {i} 项）（{p}）")
        if item["at_s"] <= 0:
            raise ValueError(f"action_plan[{i}].at_s 必须 > 0（{p}）")
        if item["undo_of"] == item["action_id"]:
            raise ValueError(f"action_plan[{i}]: 撤销动作不能同时是被撤销的动作（{p}）")
        prev = item["at_s"]
    return out


def check_actions_approved(store: obsdb.ObsDB, man: "Manifest") -> None:
    """开跑前的硬闸门：计划里的每个 action_id 都必须是 `approved`。

    为什么放在**开跑前**而不是执行时：等到 51 s 才发现没批准，这个 run 已经跑了
    一半，前半段的数据白烧；而且"跑到一半被闸门拦下"会写在 `failed` 行里，
    看起来像"处置失败"，其实是"根本没批准"。前置检查让这两种情况分开。
    """
    from p1.agent import gate  # noqa: PLC0415

    for item in man.action_plan:
        gate.require_approved(store, item["action_id"])


# ============================================================================
# 前置闸门
# ============================================================================


def conf_dirty_files() -> list[str]:
    """conf/ 下任何未提交/未跟踪的改动。空表示干净。"""
    out = subprocess.run(
        ["git", "-C", str(REPO), "status", "--porcelain", "--", "conf/"],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return [ln for ln in out.stdout.splitlines() if ln.strip()]


def check_env(man: Manifest) -> dict[str, Any]:
    """manifest 与 conf / 实际引擎版本的一致性。不一致就是新实验组（A.3）。"""
    from p1.service.config import ServiceConfig

    cfg = ServiceConfig.load(man.service_config)
    problems = []
    if man.model_revision and cfg.model_revision != man.model_revision:
        problems.append(
            f"manifest.model_revision={man.model_revision} 与 "
            f"{man.service_config}={cfg.model_revision} 不一致")
    if man.engine:
        actual = _engine_version()
        if actual.lower().replace(" ", "") != man.engine.lower().replace(" ", ""):
            problems.append(f"manifest.engine={man.engine} 与实际 {actual} 不一致")
    if man.policy not in ("passthrough", "fcfs", "budget"):
        problems.append(f"未知 policy {man.policy}")
    if man.policy in ("fcfs", "budget") and not man.max_wait_specified:
        # 组批策略必须显式预注册 max_wait：留默认值等于留一个"跑完再调"的入口，
        # 而它直接决定等待与填充的权衡（B.10 预注册）。
        problems.append(
            f"policy={man.policy} 必须在 manifest.policy_config 里写明 max_wait_ms")
    if man.policy == "budget" and not man.starvation_n_specified:
        # 防饿死策略直接决定尾延迟结论（交接单 §8），必须预注册
        problems.append("policy=budget 必须在 manifest.policy_config 里写明 starvation_n")
    # S3（ADR 0004）：攒批目标是"用并发换批大小"的旋钮，它一变容量就变，
    # 所以必须逐 run 显式预注册——漏写会静默退回 S2 的 batch=1，两版直接重合。
    if man.policy in ("fcfs", "budget") and not man.batch_target_specified:
        problems.append(
            f"policy={man.policy} 必须在 manifest.policy_config 里写明 batch_target"
            f"（1 = S2 行为；漏写等于静默退回不攒批）")
    if man.batch_target_specified:
        if not (1 <= man.batch_target <= cfg.max_num_seqs):
            problems.append(
                f"batch_target={man.batch_target} 必须在 [1, max_num_seqs={cfg.max_num_seqs}] 内")
    # S3（D-19）：预算与引擎闸门是两件事，但预算不能超闸门，否则一批被拆成两个 step
    if man.policy == "budget" and not man.token_budget_specified:
        problems.append(
            "policy=budget 必须在 manifest.policy_config 里写明 token_budget"
            "（不写就取引擎上限 16,384，等于预算不成为约束）")
    if man.token_budget is not None:
        if man.token_budget <= 0:
            problems.append(f"token_budget 必须为正：{man.token_budget}")
        elif man.token_budget > cfg.max_num_batched_tokens:
            problems.append(
                f"token_budget={man.token_budget} 超过 {man.service_config} 的 "
                f"max_num_batched_tokens={cfg.max_num_batched_tokens}："
                f"一批会被引擎拆成多个 step，G2 边界失效")
    # S2 起组批策略由服务配置决定：两边不一致说明标签与实物不是一回事，
    # 会让"policy=fcfs 的 run"实际跑成 passthrough，是最难发现的一类造假。
    cfg_policy = getattr(cfg, "policy", "passthrough")
    if man.policy != cfg_policy:
        problems.append(
            f"manifest.policy={man.policy} 与 {man.service_config} 的 "
            f"policy={cfg_policy} 不一致")

    # ---------------------------------------------------------------- S4 相位
    # 相位表与 workload 基座是同一个事实的两处写法，必须一致；
    # 不一致时"这个 run 的到达率是 2.67 还是 4.0"就没有答案了。
    if man.phases:
        p0 = man.phases[0]
        if abs(p0.rate - man.arrival_rate_rps) > 1e-9 or p0.prompt_mix != man.prompt_mix:
            problems.append(
                f"workload.phases[0]={{rate={p0.rate}, mix={p0.prompt_mix}}} 与基座 "
                f"{{arrival_rate_rps={man.arrival_rate_rps}, prompt_mix={man.prompt_mix}}} "
                f"不一致：同一个 run 的起点只能有一个定义")
        for i, ph in enumerate(man.phases):
            if ph.start_s >= man.duration_s:
                problems.append(
                    f"workload.phases[{i}].start_s={ph.start_s} ≥ duration_s="
                    f"{man.duration_s}：该相位一条请求都收不到")
        # 多相位必须与 config_changes 分开判：换载与换配置是两件事，
        # 但两者若同时发生在同一秒，故障归因就分不开了（S5 要能拆开）。
        for ch in man.config_changes:
            if ch["at_s"] >= man.duration_s:
                problems.append(
                    f"config_changes@at_s={ch['at_s']} ≥ duration_s={man.duration_s}："
                    f"这条变更落在无人观测的尾部")
            if man.fault_phase_start_s is not None and \
                    abs(ch["at_s"] - man.fault_phase_start_s) < 1e-9:
                problems.append(
                    f"config_changes@at_s={ch['at_s']} 与相位切换同一时刻："
                    f"换载与换配置叠在一起，事后无法归因到其中一个")
    if man.config_changes and man.policy == "passthrough":
        problems.append(
            "policy=passthrough 没有组批器，config_changes 里的 max_num_seqs 无处生效")
    if problems:
        raise RuntimeError("；".join(problems))
    return {"service_config": cfg, "engine_version": _engine_version()}


def _engine_version() -> str:
    try:
        import vllm

        return f"vllm {vllm.__version__}"
    except Exception:  # noqa: BLE001
        return "unknown"


def port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


# ============================================================================
# 服务进程
# ============================================================================


def start_service(cfg_path: str, port: int, log_path: Path,
                  max_wait_ms: float | None = None,
                  starvation_n: int | None = None,
                  batch_target: int | None = None,
                  token_budget: int | None = None,
                  admin_limit: bool = False) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fp = log_path.open("w", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO / "src"), "PYTHONUNBUFFERED": "1"}
    cmd = [sys.executable, "-m", "p1.service.app",
           "--config", cfg_path, "--port", str(port)]
    if max_wait_ms is not None:
        # 策略参数从 manifest 走命令行进服务，落不进服务配置文件——
        # 这样"跑之前定死"这件事由 manifest 哈希负责，不被 conf 的默认值偷偷顶掉
        cmd += ["--max-wait-ms", repr(float(max_wait_ms))]
    if starvation_n is not None:
        cmd += ["--starvation-n", str(int(starvation_n))]
    if batch_target is not None:
        cmd += ["--batch-target", str(int(batch_target))]
    if token_budget is not None:
        cmd += ["--token-budget", str(int(token_budget))]
    if admin_limit:
        # S4：只有声明了 config_changes 的 run 才打开 /admin/limit。
        # 普通 run 的对外接口与 S3 完全一致——这个入口不该无条件存在。
        cmd += ["--admin-limit"]
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO), env=env, stdout=fp, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    proc._log_fp = fp  # type: ignore[attr-defined]  保持引用，退出时关
    return proc


def start_mem_sampler(run_id: str) -> subprocess.Popen | None:
    """旁路采样显存（峰值显存图要时间序列，`/info` 只有跑完后的静态读数）。

    走 `nvidia-smi --loop-ms=200` 独立进程，**不参与任何指标计算**：
    它只写 artifacts/mem/<run_id>.csv，不进库、不进 summary 的统计口径。
    失败一律不阻断实验（nvidia-smi 缺失/WSL 不支持 --loop-ms），
    由 known_gaps 如实记"没有显存时间序列"。
    """
    out = REPO / "artifacts/mem" / f"{run_id}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    fp = out.open("w", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            ["nvidia-smi", "--query-gpu=timestamp,memory.used,utilization.gpu",
             "--format=csv,noheader,nounits", "--loop-ms=200"],
            stdout=fp, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except (FileNotFoundError, OSError) as e:  # noqa: BLE001
        fp.close()
        print(f"[mem] 采样器启动失败（不影响实验）：{e}", flush=True)
        return None
    proc._log_fp = fp  # type: ignore[attr-defined]
    print(f"[mem] 显存采样 -> {out}", flush=True)
    return proc


def stop_mem_sampler(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    fp = getattr(proc, "_log_fp", None)
    if fp is not None:
        fp.close()


def wait_ready(base_url: str, proc: subprocess.Popen, log_path: Path,
               timeout_s: float = READY_TIMEOUT_S) -> dict[str, Any]:
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout_s:
        if proc.poll() is not None:
            raise RuntimeError(
                f"服务进程提前退出（code={proc.returncode}）。日志尾巴：\n{_tail(log_path)}")
        try:
            r = httpx.get(f"{base_url}/healthz", timeout=2.0)
            if r.status_code == 200 and r.json().get("ready"):
                return r.json()
            last = r.text[:200]
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        time.sleep(0.5)
    raise RuntimeError(f"服务 {timeout_s:.0f}s 内未就绪。最后状态：{last}\n"
                       f"日志尾巴：\n{_tail(log_path)}")


def _tail(p: Path, n: int = 40) -> str:
    try:
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        return "\n".join(lines[-n:])
    except Exception:  # noqa: BLE001
        return "<读不到日志>"


def stop_service(proc: subprocess.Popen, timeout_s: float = 45.0) -> None:
    """优雅关停：先 SIGINT 给**主进程**，让它走 FastAPI lifespan 的
    `engine.shutdown()`；实在不退再 SIGTERM/SIGKILL 整个进程组。

    踩过的坑：一开始直接 `killpg(SIGTERM)`，EngineCore 子进程被当场打死，
    主进程的 AsyncLLM.output_handler 随后抛 `EngineDeadError`，日志里留一条
    ERROR —— 数据没问题，但"一条命令起停"收工时带着一条假故障，S4 做故障
    诊断时会被它误导。SIGINT 是 uvicorn 认的优雅退出信号。
    """
    if proc.poll() is not None:
        return
    try:
        os.kill(proc.pid, signal.SIGINT)
    except Exception:  # noqa: BLE001
        proc.terminate()
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:  # noqa: BLE001
            proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:  # noqa: BLE001
                proc.kill()
            proc.wait(timeout=10)
    fp = getattr(proc, "_log_fp", None)
    if fp is not None:
        fp.close()


# ============================================================================
# 汇总（一律从库里重算）
# ============================================================================


def _stats(values: list[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50": timing.pct(values, 0.50),
        "p95": timing.pct(values, 0.95),
        "p99": timing.pct(values, 0.99),
        "max": max(values) if values else None,
    }


def summarise(store: obsdb.ObsDB, run_id: str, *, plan: lg.Plan,
              manifest_sha: str, service_info: dict[str, Any]) -> dict[str, Any]:
    rows = store.raw_requests(run_id)           # 默认剔除 warmup
    run = store.conn.execute(
        "SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()

    # 计数用**全部**请求（分母 = 提交数，B.9）；延迟统计只用稳态窗口。
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    submitted = sum(v for k, v in counts.items() if k != "client_overflow")
    success = counts.get("success", 0)

    first_planned = min((r["planned_ns"] for r in rows if r["planned_ns"] is not None),
                        default=None)
    window_start = timing.steady_window_start_ns(
        run["load_t0_ns"], run["discard_start_s"], first_planned)
    steady = [r for r in rows if timing.in_steady_window(r["planned_ns"], window_start)]
    dropped = [r for r in rows if not timing.in_steady_window(r["planned_ns"], window_start)]

    def collect(recs: list[Any]) -> tuple[dict[str, list[dict[str, Any]]], list[float], list[float]]:
        by_class: dict[str, list[dict[str, Any]]] = {"short": [], "long": []}
        lags: list[float] = []
        engine_qw: list[float] = []
        for r in recs:
            derived = timing.derive(dict(r))
            by_class[r["prompt_class"]].append(derived)
            if derived["client_lag_ms"] is not None:
                lags.append(derived["client_lag_ms"])
            if r["engine_metrics_json"]:
                seg = timing.engine_segments(json.loads(r["engine_metrics_json"]), r["arrived_ns"])
                if seg.get("queue_wait_ms") is not None:
                    engine_qw.append(seg["queue_wait_ms"])
        return by_class, lags, engine_qw

    by_class, lags, engine_qw = collect(steady)
    _, dropped_lags, _ = collect(dropped)

    # 真到达延迟（PLAN §7 的口径：arrived_at − planned_at）。
    # client_lag 测的是"发车晚了多少"，这里测的是"到服务端晚了多少"——
    # 差额就是建连 + accept + 网络。两个数一起报，client_lag 才遮不住东西。
    # 两侧都是 perf_counter_ns（同机同 CLOCK_MONOTONIC），可直接相减（B.6）。
    arrival_lags = [
        v for r in steady
        if (v := timing.arrival_lag_ms(r["planned_ns"], r["arrived_ns"])) is not None
    ]

    def series(recs: list[dict[str, Any]], key: str) -> list[float]:
        return [float(x[key]) for x in recs if x.get(key) is not None]

    blocks = {}
    for cls, recs in by_class.items():
        blocks[cls] = {
            "ttft_ms": _stats(series(recs, "ttft_ms")),
            "prefill_ms": _stats(series(recs, "prefill_ms")),
            "queue_wait_ms": _stats(series(recs, "queue_wait_ms")),
            "decode_rate_tok_s": _stats(series(recs, "decode_rate_tok_s")),
        }

    dropped_block = {
        "n": len(dropped),
        "ttft_ms": _stats(series([timing.derive(dict(r)) for r in dropped], "ttft_ms")),
        "client_lag_ms": _stats(dropped_lags),
    }

    # ---------------------------------------------------------------- 批次账本
    # 批内构成按 AGENT.md B.17 报"实际处理 token 数 + 离散度 + 等待时间"，
    # 不报静态 padding（vLLM 没有静态 padding，那个数只能估算）。
    brows = store.conn.execute(
        "SELECT n_seqs, sum_prompt_tokens, max_prompt_tokens, min_prompt_tokens, max_wait_ms "
        "FROM batches WHERE run_id=? ORDER BY formed_ns", (run_id,)).fetchall()
    with_batch = store.conn.execute(
        "SELECT COUNT(*) AS c FROM requests WHERE run_id=? AND batch_id IS NOT NULL "
        "AND is_warmup=0", (run_id,)).fetchone()["c"]
    sizes = [r["n_seqs"] for r in brows]
    hist: dict[str, int] = {}
    for s in sizes:
        hist[str(s)] = hist.get(str(s), 0) + 1
    max_seqs = (service_info.get("engine") or {}).get("max_num_seqs")
    batch_block = {
        "n_batches": len(brows),
        "n_requests_with_batch_id": with_batch,
        "size": {
            "min": min(sizes) if sizes else None,
            "max": max(sizes) if sizes else None,
            "mean": round(sum(sizes) / len(sizes), 2) if sizes else None,
        },
        "size_hist": dict(sorted(hist.items(), key=lambda kv: int(kv[0]))),
        "max_num_seqs": max_seqs,
        # 填充率 = 平均批大小 / 每批条数上限（D8）。这是"组批有没有真的发生"的直接指标，
        # 欠载区它会接近 1/max_num_seqs，必须如实报。
        "fill_ratio": (round(sum(sizes) / len(sizes) / max_seqs, 4)
                       if sizes and max_seqs else None),
        "sum_prompt_tokens": _stats([float(r["sum_prompt_tokens"]) for r in brows]),
        "max_wait_ms": _stats([float(r["max_wait_ms"]) for r in brows
                               if r["max_wait_ms"] is not None]),
    }

    slo = yaml.safe_load((REPO / "conf/slo.yaml").read_text(encoding="utf-8"))
    target = float(slo["slo"]["short_p95_ttft_ms"])
    p95 = blocks["short"]["ttft_ms"]["p95"]
    return {
        "run_id": run_id,
        "policy": run["policy"],
        "seed": run["seed"],
        "prompt_mix": run["prompt_mix"],
        "arrival_rate_rps": run["arrival_rate_rps"],
        "duration_s": run["duration_s"],
        "plan_sha256": plan.sha256(),
        "manifest_sha256": manifest_sha,
        "config_sha256": run["config_sha256"],
        "git_commit": run["git_commit"],
        "git_dirty": run["git_dirty"],
        "started_ns": run["started_ns"],
        "finished_ns": run["finished_ns"],
        "warmup_count": run["warmup_count"],
        "counts": counts,
        "submitted": submitted,
        "success": success,
        "success_rate": round(success / submitted, 4) if submitted else None,
        # 稳态窗口：丢掉的段仍然单独报出来，不进 by_class / SLO，也不删数据
        "window": {
            "discard_start_s": run["discard_start_s"],
            "load_t0_ns": run["load_t0_ns"],
            "start_offset_s": (round((window_start - run["load_t0_ns"]) / 1e9, 3)
                               if run["load_t0_ns"] is not None and window_start else None),
            "kept_n": len(steady),
            "dropped_n": len(dropped),
            "dropped": dropped_block,
        },
        "client_lag_ms": _stats(lags),
        "arrival_lag_ms": _stats(arrival_lags),
        "engine_queue_wait_ms": _stats(engine_qw),
        "by_class": blocks,
        "batches": batch_block,
        "slo": {
            "metric": "short.ttft_ms.p95",
            "target_ms": target,
            "observed_ms": p95,
            "pass": (p95 is not None and p95 <= target),
        },
        "service": service_info,
        "db": str(store.path),
    }


def known_gaps(man: Manifest, summary: dict[str, Any]) -> list[str]:
    b = summary.get("batches") or {}
    if man.policy == "passthrough":
        policy_gap = ("policy=passthrough：服务层不组批，batches 表为空；"
                      "本 run 只用作 S1 闭环回归，不是实验数据")
    elif b.get("n_batches"):
        svc = summary.get("service") or {}
        policy_gap = (
            f"policy={man.policy}：{b['n_batches']} 个批次，批大小 "
            f"{b['size']['min']}–{b['size']['max']}（均值 {b['size']['mean']}），"
            f"填充率 {b['fill_ratio']}（均值 / max_num_seqs={b.get('max_num_seqs')}）；"
            f"batch_target={svc.get('batch_target')}、token_budget={svc.get('token_budget')}、"
            f"max_wait={svc.get('max_wait_ms')} ms；批大小由空槽释放同步性与这三个参数共同决定")
    else:
        policy_gap = f"policy={man.policy}：库里没有批次行（服务端 batches.jsonl 缺失？）"

    gaps = [
        "服务与负载器同机运行，未绑核（PLAN §10 风险；S1 未处理，会影响 client_lag 与吞吐）",
        policy_gap,
        "单 seed、单次运行：本 run 不用于统计推断",
    ]
    if not (summary.get("service") or {}).get("kv_cache_memory_bytes"):
        gaps.append("KV 池未钉死（gpu_memory_utilization 反推）：run 之间会漂，"
                    "批上限是观测量而非常量（ADR 0001 D-13）")
    w = summary.get("window") or {}
    if w.get("discard_start_s"):
        gaps.append(
            f"稳态窗口丢弃前 {w['discard_start_s']:g}s（{w['dropped_n']} 条，"
            f"ttft p95 {w['dropped']['ttft_ms']['p95']} ms）；"
            "丢弃段仍保留在 requests 表，统计见 summary.window.dropped")
    elif w.get("dropped_n"):
        gaps.append(f"窗口外 {w['dropped_n']} 条（discard_start_s=0，未启用丢弃）")
    nonzero = {k: v for k, v in summary["counts"].items() if k != "success" and v}
    if nonzero:
        gaps.append(f"本次非 success 计数：{nonzero}（分母仍为提交数，未剔除）")
    if summary["client_lag_ms"]["n"] < 100:
        gaps.append(f"client_lag 样本仅 {summary['client_lag_ms']['n']} 条，p99 即近似 max")
    mem = REPO / "artifacts/mem" / f"{man.run_id}.csv"
    if not mem.exists() or mem.stat().st_size == 0:
        gaps.append("没有显存时间序列（nvidia-smi 旁路采样器未产出）："
                    "峰值显存只能取跑完后的静态读数，不是时间序列峰值")
    return gaps


# ============================================================================
# 主流程
# ============================================================================


def _batch_rows(session_dir: str | None, run_id: str, policy: str) -> list[tuple[Any, ...]]:
    """从服务端 `batches.jsonl` 读批次账本，转成 `batches` 表的行元组。

    为什么从服务端的 trace 读，而不是让服务直接写库：
    服务不知道 run_id（它是被 run.py 起的子进程），也拿不到库路径；
    让服务直接写库等于把"一个 run 一次写入"的事务边界拆到两个进程里。
    trace 由服务落、由 run.py 在**同一个事务顺序**里入库，边界才清楚。

    warmup 批整批剔除：batches 表没有 is_warmup 列，留着会变成一条指向空的孤儿批，
    把批次统计（平均批大小、填充率）算歪。判据是"批内 request_id 全是 warmup-"。
    """
    if not session_dir:
        return []
    p = Path(session_dir) / "batches.jsonl"
    if not p.exists():
        return []
    if policy not in ("fcfs", "budget"):
        # schema 的 CHECK 只认这两个；passthrough 没有组批语义，不入账本
        return []
    out: list[tuple[Any, ...]] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        b = json.loads(line)
        ids = b.get("request_ids") or []
        if ids and all(str(x).startswith("warmup-") for x in ids):
            continue
        out.append((
            run_id,
            str(b["batch_id"]),
            policy,
            int(b["formed_ns"]),
            int(b["submit_ns"]),
            int(b["n_seqs"]),
            int(b["sum_prompt_tokens"]),
            int(b["max_prompt_tokens"]),
            int(b["min_prompt_tokens"]),
            b.get("max_wait_ms"),
            b.get("oldest_request_id"),
            b.get("notes"),
        ))
    out.sort(key=lambda r: r[3])
    return out


async def apply_config_changes(man: Manifest, base_url: str, store: obsdb.ObsDB,
                               t0_ns: int, config_version: str) -> list[dict[str, Any]]:
    """按 manifest 的 `config_changes` 在 at_s 执行变更，并**立即**落 `config_changes` 表。

    三件事刻意这么定：

    1. **每执行一条就写一行**，不等 run 结束再批写。若 run 中途崩了，
       已经生效的变更仍然留痕——否则事后看到的是一份"配置从没变过"的假记录。
    2. **记实际生效时刻**（服务返回的 applied_ns），不记计划时刻。
       两者之差就是执行抖动，把它抹平等于谎报"我们严格准时"。
       计划时刻在 manifest 里（`at_s`，随 manifest 哈希进库），不需要重复存。
    3. **失败要吵**：HTTP 非 200 或返回 error 就抛，不许降级成"变更没生效但继续跑"。
       跑完一个"本该中途降容量却没降"的 run，比跑失败更糟——它会产出一份看似
       正常的故障实验数据。

    这里**不知道也不问**这次变更是什么性质（是不是故障注入），B.12 的标签隔离。
    """
    out: list[dict[str, Any]] = []
    for i, ch in enumerate(man.config_changes):
        target = t0_ns + int(round(ch["at_s"] * timing.NS_PER_S))
        while True:
            d = target - time.perf_counter_ns()
            if d <= 0:
                break
            # 远则粗睡、近则细睡：45 s 的等待不该变成九千次唤醒
            await asyncio.sleep((d - 50_000_000) / timing.NS_PER_S if d > 50_000_000
                                else min(d, 5_000_000) / timing.NS_PER_S)

        change_id = f"{man.run_id}-cc{i:02d}"
        try:
            r = httpx.post(f"{base_url}/admin/limit",
                           json={ch["key"]: ch["value"]}, timeout=10.0)
        except httpx.HTTPError as e:
            raise RuntimeError(
                f"{change_id}: 变更请求失败（at_s={ch['at_s']}）：{e}") from e
        if r.status_code != 200:
            raise RuntimeError(
                f"{change_id}: 服务拒绝变更（HTTP {r.status_code}）：{r.text[:200]}")
        body = r.json()
        applied_ns = int(body.get("applied_ns") or time.perf_counter_ns())

        store.insert_config_changes([config_change_row(
            change_id=change_id, run_id=man.run_id, ts_ns=applied_ns,
            source="manifest", config_key=str(ch["key"]),
            old_value=body.get("old"), new_value=body.get("new"),
            config_version=config_version,
            note=f"at_s={ch['at_s']:g}；计划与实际差 "
                 f"{(applied_ns - target) / timing.NS_PER_MS:.1f} ms",
        )])
        out.append({"change_id": change_id, "at_s": ch["at_s"],
                    "applied_ns": applied_ns, "old": body.get("old"),
                    "new": body.get("new"),
                    "degraded_to_serial": body.get("degraded_to_serial")})
        print(f"[change] {change_id}: {ch['key']} {body.get('old')} -> {body.get('new')}"
              f"（计划 {ch['at_s']:g}s，实际偏 "
              f"{(applied_ns - target) / timing.NS_PER_MS:+.1f} ms"
              + ("；已退化为串行批" if body.get("degraded_to_serial") else "") + "）",
              flush=True)
    return out


async def apply_action_plan(man: Manifest, base_url: str, store: obsdb.ObsDB,
                            t0_ns: int) -> list[dict[str, Any]]:
    """到点执行 manifest 里声明的**已批准**处置动作（S6）。

    与 `apply_config_changes` 的分工很清楚：

    - `apply_config_changes` 的凭据是 **manifest 哈希**（预注册），它不知道"批准"这回事；
    - `apply_action_plan` 的凭据是 **账本里的 approved 行**（人工闸门），
      它不读 manifest 里的参数 —— 改什么只从账本读。

    所以这两条路径**不能合并**：合并等于让"预注册"与"人工批准"共用一个入口，
    而两者失效时的后果完全不同（前者是跑错实验，后者是动错系统）。

    每一步在 `execute.apply` 之前都会再过一次闸门。开跑前已经查过
    （`check_actions_approved`），这里是第二道：检查与执行之间隔着几十秒，
    人可能在这段时间里撤回批准（写一行 rejected），第二道闸门让撤回真的生效。
    """
    from p1.agent import execute  # noqa: PLC0415

    out: list[dict[str, Any]] = []
    for item in man.action_plan:
        target = t0_ns + int(round(item["at_s"] * timing.NS_PER_S))
        while True:
            d = target - time.perf_counter_ns()
            if d <= 0:
                break
            await asyncio.sleep((d - 50_000_000) / timing.NS_PER_S if d > 50_000_000
                                else min(d, 5_000_000) / timing.NS_PER_S)
        res = execute.apply(store, item["action_id"], base_url, run_id=man.run_id,
                            actor="agent:s6", undo_of=item["undo_of"])
        out.append({"at_s": item["at_s"], **res})
        print(f"[action] {item['action_id']}: {res['key']} {res['old']} -> {res['new']}"
              f"（计划 {item['at_s']:g}s，实际偏 "
              f"{(res['applied_ns'] - target) / timing.NS_PER_MS:+.1f} ms"
              + ("；撤销" if item["undo_of"] else "") + "）", flush=True)
    return out


def _ensure_incidents(man: Manifest, store: obsdb.ObsDB) -> None:
    """闭合观察窗之前，先把本 run 的诊断落库（**只对处置组**）。

    为什么必须在 observe 之前：v2 的两条事件判据读的是 `incidents`，
    而 `execute.observe` 一旦写成 `observed` 行就不能再写第二遍（只追加、终态）。
    a-len-p5 就是这样丢了两行账本——跑完先 observe、后补诊断，结果两行都是
    `not_measured`，只能靠 `s6_rejudge` 只读复判把结论补出来。

    为什么只对处置组：S4 的设计是"诊断默认不写库，因为它是对已有数据的再解释，
    跑错了不该污染观测库"。普通 run 保持那个语义；处置组没有诊断就判不了，
    所以在这里补，并打印出来（不是静默动作）。
    """
    from p1.diag import rules as dg  # noqa: PLC0415

    n = store.conn.execute(
        "SELECT COUNT(*) FROM incidents WHERE run_id=?", (man.run_id,)).fetchone()[0]
    if n:
        print(f"[diagnose] 已有 {n} 条告警，跳过", flush=True)
        return
    rules, det = dg.load_rules()
    _reports, incidents = dg.evaluate_run(store, man.run_id, rules, det)
    written = store.insert_incidents([i.params() for i in incidents]) if incidents else 0
    chk = dg.verify_evidence_joinable(store.conn, man.run_id)
    print(f"[diagnose] 处置组在闭合观察窗前先诊断：{written} 条告警；"
          f"evidence 里 {chk['request_ids']} 个 request_id，join 不到 {chk['missing']} 个"
          f"{' ✓' if chk['missing'] == 0 else ' ✗ ' + str(chk['examples'])}", flush=True)


def close_action_windows(man: Manifest, store: obsdb.ObsDB,
                         actions: list[dict[str, Any]]) -> None:
    """run 结束后闭合账本上的观察窗（S6）。

    顺序是硬的，改一处就会得到一个错的结论：

    1. 先闭合**正向动作**的观察窗（w3–w4）。它必须在 `undone` 之前——
       `undone` 是终态，写完就再也写不进 `observed`；
    2. 再标 `undone`（ts 用撤销当时的真实生效时刻，见 execute.mark_undone）；
    3. 最后闭合**撤销动作**自己的观察窗（w5–w6）。

    为什么不在 81 s 当场闭合：那一刻 requests 行还没落库（run 结束时才批量写），
    只有内存里的记录可用，而在飞的慢请求还没回来，用内存算会把 after 段算好——
    那是系统性偏差，方向恰好支持"处置有效"。宁可晚几十秒，用完整的数据算。
    """
    from p1.agent import execute  # noqa: PLC0415

    undone_at: dict[str, int] = {}
    for res in actions:
        if res.get("undo_of"):
            undone_at[res["undo_of"]] = int(res["applied_ns"])

    for item in man.action_plan:
        aid = item["action_id"]
        if item["undo_of"]:
            continue
        try:
            r = execute.observe(store, aid, man.run_id, actor="agent:s6",
                                spec_version=man.judgement_spec_version)
            print(_observe_line(r), flush=True)
        except RuntimeError as e:
            print(f"[observe-fail] {aid}: {e}", flush=True)
            continue

    for original, ts in undone_at.items():
        try:
            execute.mark_undone(store, original, f"{man.run_id}|undo", ts_ns=ts)
            print(f"[undone] {original} ← {man.run_id}|undo（ts={ts}）", flush=True)
        except RuntimeError as e:
            print(f"[undone-fail] {original}: {e}", flush=True)

    for item in man.action_plan:
        if not item["undo_of"]:
            continue
        try:
            r = execute.observe(store, item["action_id"], man.run_id, actor="agent:s6",
                                spec_version=man.judgement_spec_version)
            print(_observe_line(r), flush=True)
        except RuntimeError as e:
            print(f"[observe-fail] {item['action_id']}: {e}", flush=True)


def _observe_line(r: dict[str, Any]) -> str:
    """Observed 行的终端摘要。v1/v2 的键不同，所以按 `spec_version` 分两句写——
    不是为了好看，是为了不让人从终端读到"这版没有的字段"而以为它是 0。"""
    if int(r.get("spec_version") or 1) >= 2:
        j = r.get("judgement") or {}
        seg = j.get("effect") if r.get("watch_segment") == "after" else j.get("undo")
        tag = {"pass": "成立", "fail": "不成立", "not_measured": "判不了"}.get(
            j.get("verdict"), j.get("verdict"))
        return (f"[observe/v2] {r.get('run_id')} 段={r.get('watch_segment')} "
                f"p95={r['p95_ms'].get(r.get('watch_segment'))} ms"
                f"（基线 {r['p95_ms'].get('baseline')} / 故障 {r['p95_ms'].get('fault')}）"
                f" 判定={tag} fail_mode={j.get('fail_mode')}"
                f"{'' if not j.get('reason') else ' — ' + str(j['reason'])}")
    return (f"[observe] after p95 {r['p95_after_ms']} ms"
            f"（故障段 {r['p95_fault_ms']} ms，差 {r['delta_pct_vs_fault']}%，"
            f"{'达到' if r['effect_met'] else '未达到'} {r['effect_min_pct']}% 门槛）")


def run_once(man: Manifest, *, db_path: Path, skip_guard: bool = False,
             allow_dirty: bool = False) -> int:
    if not skip_guard:
        dirty = conf_dirty_files()
        if dirty:
            print("conf/ 不干净，拒绝开跑（AGENT.md B.11）：", file=sys.stderr)
            for ln in dirty:
                print("   ", ln, file=sys.stderr)
            return 3

    prov = provenance()
    if prov.git_dirty and not allow_dirty:
        print(f"仓库不干净（git_dirty=1），拒绝开跑：{prov.dirty_files[:5]}", file=sys.stderr)
        print("调试可用 --allow-dirty，但那会写进 runs.git_dirty，报告里必须注明。",
              file=sys.stderr)
        return 4
    if prov.git_dirty:
        print(f"[warn] --allow-dirty：本次 git_dirty=1，已记录，报告须注明", file=sys.stderr)

    env = check_env(man)
    cfg = env["service_config"]
    base_url = f"http://{cfg.host}:{cfg.port}"
    if not port_free(cfg.port):
        print(f"端口 {cfg.port} 已被占用，先停掉旧服务再跑", file=sys.stderr)
        return 5

    store = obsdb.ObsDB(db_path)
    if store.run_status(man.run_id) is not None:
        print(f"run_id={man.run_id} 已在库里；一个 run 只跑一次（B.5）", file=sys.stderr)
        store.close()
        return 6
    if man.discard_start_s <= 0:
        print("[warn] manifest 未启用稳态窗口（discard_start_s=0）："
              "冷启动堆积会计入统计，报告里要说明", file=sys.stderr)

    # 计划先建（不占显存），顺便拿到序列指纹
    tok = lg.load_tokenizer(cfg.model)
    pool = lg.PromptPool.build(tok, tokenizer_id=cfg.model)
    plan = lg.build_plan(
        seed=man.seed, rate=man.arrival_rate_rps, duration_s=man.duration_s,
        pool=pool, prompt_mix=man.prompt_mix, max_tokens=man.max_tokens,
        long_ratio=man.long_ratio, phases=man.phases,
    )
    print(f"[plan] {len(plan.items)} 条, sha256={plan.sha256()[:16]}…", flush=True)

    spec = build_run_spec(
        run_id=man.run_id, policy=man.policy, arrival_rate_rps=man.arrival_rate_rps,
        seed=man.seed, prompt_mix=man.prompt_mix, duration_s=man.duration_s,
        manifest_path=str(man.path), model=cfg.model,
        model_revision=cfg.model_revision, dtype=cfg.dtype,
        discard_start_s=man.discard_start_s,
        warmup_count=(WARMUP_N if man.policy == "passthrough" else cfg.max_num_seqs),
        notes=man.notes.strip() or None,
    )
    # S6：处置动作必须**开跑前**就是 approved（ADR 0007 D-38）。
    # 放在 start_run 之前：没批准就不该占掉一个 run_id 与一次 GPU 机时。
    if man.action_plan:
        check_actions_approved(store, man)
    store.start_run(spec)
    log_path = REPO / "artifacts/logs/runs" / f"{man.run_id}.service.log"
    proc = None
    mem_proc = None
    started = False
    try:
        proc = start_service(man.service_config, cfg.port, log_path,
                             max_wait_ms=(man.max_wait_ms
                                          if man.policy != "passthrough" else None),
                             starvation_n=(man.starvation_n
                                           if man.policy == "budget" else None),
                             batch_target=(man.batch_target
                                           if man.policy != "passthrough" else None),
                             token_budget=(man.token_budget
                                           if man.policy == "budget" else None),
                             # S4：只有声明了 config_changes 的 run 才开这个入口
                             # S6：处置动作也走同一个入口，所以 action_plan 也要开
                             admin_limit=bool(man.config_changes or man.action_plan))
        print(f"[service] pid={proc.pid} 启动中，日志 {log_path}", flush=True)
        health = wait_ready(base_url, proc, log_path)
        print(f"[service] ready，startup={health.get('startup_seconds')}s", flush=True)
        started = True

        info = httpx.get(f"{base_url}/info", timeout=10).json()
        # 显存时间序列（峰值显存图的数据源）。放在服务 ready 之后启动：
        # 模型加载期的峰值是 S0 记录的 23,121 MiB，这里要的是**服务期**的曲线。
        mem_proc = start_mem_sampler(man.run_id)

        # S2 起 warmup 填满一批：barrier 首次提交 15 条会触发新 shape 的 CUDA graph
        # 捕获与新 kernel 选择，只暖 1 条等于只暖了 batch=1 的路径（S2 开工前已定）。
        warm_n = WARMUP_N if man.policy == "passthrough" else cfg.max_num_seqs
        warm = asyncio.run(lg.warmup(base_url, pool, n=warm_n,
                                     max_tokens=WARMUP_MAX_TOKENS))
        print(f"[warmup] {len(warm)} 条（不入统计，max_tokens={WARMUP_MAX_TOKENS}）", flush=True)

        loop = lg.OpenLoop(base_url, plan, pool, run_id=man.run_id,
                           max_in_flight=man.max_in_flight, t0_ns=lg.now_ns())
        # 窗口起点要落库：summary 与事后复算都靠它，不能只活在内存里
        store.set_load_t0(man.run_id, loop.t0_ns)
        t0 = time.time()

        async def _drive() -> tuple[list[Any], list[dict[str, Any]], list[dict[str, Any]]]:
            """发车、到点改配置、到点执行处置 —— 三者并行。

            必须同时起：变更与动作的 at_s 都是相对 load_t0 的，晚起就等于整体后移。
            发车先抛异常时要把另外两个任务取消掉，否则它们会一直睡到 45/51 s 才醒，
            白占一段时间还可能在服务已经停掉之后去打端口。
            """
            load_task = asyncio.create_task(loop.run())
            chg_task = (asyncio.create_task(apply_config_changes(
                man, base_url, store, loop.t0_ns, spec.manifest_sha256))
                if man.config_changes else None)
            act_task = (asyncio.create_task(apply_action_plan(
                man, base_url, store, loop.t0_ns))
                if man.action_plan else None)
            try:
                loaded = await load_task
                changes = await chg_task if chg_task is not None else []
                actions = await act_task if act_task is not None else []
            except BaseException:
                for t in (chg_task, act_task):
                    if t is not None:
                        t.cancel()
                await asyncio.gather(*[t for t in (chg_task, act_task) if t is not None],
                                     return_exceptions=True)
                raise
            return loaded, changes, actions

        results, changes, actions = asyncio.run(_drive())
        print(f"[load] {len(results)} 条，{time.time() - t0:.1f}s，{loop.counts()}"
              f"，稳态窗口丢弃前 {man.discard_start_s:g}s", flush=True)
        if man.config_changes:
            print(f"[change] 共执行 {len(changes)} 条配置变更（已落 config_changes 表）",
                  flush=True)
        if man.action_plan:
            print(f"[action] 共执行 {len(actions)} 条处置动作（账本见 actions 表）",
                  flush=True)

        rows = []
        for i, ev in enumerate(warm):
            rows.append(request_row(
                run_id=man.run_id, request_id=f"warmup-{i}", prompt_class="short",
                max_tokens=WARMUP_MAX_TOKENS, done=ev, is_warmup=True).params())
        for r in results:
            rows.append(request_row(
                run_id=man.run_id, request_id=r.request_id, prompt_class=r.prompt_class,
                max_tokens=r.max_tokens, planned_ns=r.planned_ns, sent_ns=r.sent_ns,
                done=r.done, status=r.status, error=r.error,
                batch_id=(r.done or {}).get("batch_id")).params())

        # 写入顺序必须是先 batches 后 requests：requests.batch_id 有
        # (run_id, batch_id) 复合外键指向 batches，反了就是外键失败（交接单 §4）。
        brows = _batch_rows(info.get("session_dir"), man.run_id, man.policy)
        nb = store.insert_batches(brows)
        n = store.insert_requests(rows)
        # S6：请求已落库，此时才闭合账本上的观察窗（原因见 close_action_windows）
        if man.action_plan:
            # v2 的事件判据（处置段越线窗==0 / 撤销段越线窗>=1）读的是 incidents，
            # 而 incidents 要等诊断跑完才有。若不在这里补，**每个新 run 的 observed 行
            # 都会落成 not_measured**——a-len-p5 就是这样白丢了两行账本。
            # 只在带 action_plan 的处置组里自动诊断：普通 run 仍按 S4 的设计「默认不写库」，
            # 因为诊断是"对已有数据的再解释"，跑错了会污染观测库。
            _ensure_incidents(man, store)
            close_action_windows(man, store, actions)
        print(f"[db] 写入 {n} 行（含 {len(warm)} 条 warmup）+ {nb} 个批次", flush=True)
        store.finish_run(man.run_id)

        summary = summarise(
            store, man.run_id, plan=plan, manifest_sha=spec.manifest_sha256,
            service_info={
                "startup_seconds": health.get("startup_seconds"),
                "kv_cache": info.get("kv_cache"),
                "kv_cache_memory_bytes": cfg.kv_cache_memory_bytes,
                # **一律取服务端自报的生效值（/info），不取 run.py 侧读到的文件值。**
                # 坑：这里原来取 `cfg.batch_target`，而 run.py 的 cfg 是从服务配置文件
                # 读的、**没有经过命令行 overrides**，于是 34 个 run 的 summary 全都记成
                # batch_target=1，实际跑的是 manifest 的 8（服务日志 "[startup] batcher ready"
                # 那行是原始记录）。批大小是 batch_target 的直接函数，这个字段记错，
                # 事后解释"这批为什么这么小"就会指错原因。
                "policy": info.get("policy", cfg.policy),
                "max_wait_ms": info.get("max_wait_ms", man.max_wait_ms),
                "batch_target": info.get("batch_target", cfg.batch_target),
                "token_budget": (info.get("token_budget")
                                 or cfg.token_budget or cfg.max_num_batched_tokens),
                # 测量仪器的设置要和数据一起留档：换了自旋窗口，client_lag 就不可比了
                "loadgen": {"spin_us": loop.spin_us, "max_in_flight": man.max_in_flight},
                "starvation_n": (info.get("starvation_n") if man.policy == "budget" else None),
                # S4：运行中执行过的配置变更。不记下来，事后看到 summary 里的
                # 平均批大小/并发会以为是一个定常系统，实际中途换过容量。
                "config_changes": changes,
                "max_num_seqs_start": cfg.max_num_seqs,
                "engine": info.get("engine"),
                "host": cfg.host, "port": cfg.port,
            },
        )
        out_dir = RESULTS / man.run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "known_gaps.json").write_text(
            json.dumps(known_gaps(man, summary), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        rel = man.path.relative_to(REPO).as_posix()
        (out_dir / "manifest.sha256").write_text(
            f"{spec.manifest_sha256}  {rel}\n", encoding="utf-8")

        print(f"[done] {man.run_id}: success={summary['success']}/{summary['submitted']} "
              f"ttft_p95={summary['by_class']['short']['ttft_ms']['p95']} ms "
              f"lag_p99={summary['client_lag_ms']['p99']} ms "
              f"SLO={'PASS' if summary['slo']['pass'] else 'FAIL'}", flush=True)
        return 0
    except BaseException as e:  # noqa: BLE001
        try:
            store.finish_run(man.run_id, status="aborted")
        except Exception:  # noqa: BLE001
            pass
        print(f"[fail] {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        stop_mem_sampler(mem_proc)
        if proc is not None:
            stop_service(proc)
            if started:
                print("[service] 已停止", flush=True)
        store.close()


def replay(man: Manifest) -> int:
    """只重建计划并比对 hash，不发一个请求（不需要 GPU）。"""
    from p1.service.config import ServiceConfig

    cfg = ServiceConfig.load(man.service_config)
    tok = lg.load_tokenizer(cfg.model)
    pool = lg.PromptPool.build(tok, tokenizer_id=cfg.model)
    plan = lg.build_plan(
        seed=man.seed, rate=man.arrival_rate_rps, duration_s=man.duration_s,
        pool=pool, prompt_mix=man.prompt_mix, max_tokens=man.max_tokens,
        long_ratio=man.long_ratio, phases=man.phases,
    )
    sha = plan.sha256()
    print(f"plan: {len(plan.items)} 条, sha256={sha}")
    summary_path = RESULTS / man.run_id / "summary.json"
    if not summary_path.exists():
        print(f"没有 {summary_path} 可比对（该 run 还没跑过）")
        return 0
    recorded = json.loads(summary_path.read_text(encoding="utf-8"))["plan_sha256"]
    ok = recorded == sha
    print(f"记录值: {recorded}")
    print("REPLAY OK" if ok else "REPLAY MISMATCH")
    return 0 if ok else 1


def resummary(man: Manifest, run_id: str, db_path: Path) -> int:
    """从库里重算某个已完成 run 的 summary（不重跑、不改原始行）。

    用途：指标口径变了（比如加稳态窗口）之后，让历史 run 的 summary 与新代码一致。
    只重写派生文件，requests 表不动；重算前后把关键数字打出来，变了就是 bug。
    """
    from p1.service.config import ServiceConfig

    store = obsdb.ObsDB(db_path)
    run = store.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if run is None:
        print(f"没有 run_id={run_id}", file=sys.stderr)
        return 2
    if run["status"] != "finished":
        print(f"{run_id} 状态是 {run['status']}，只重算 finished 的 run", file=sys.stderr)
        return 2

    cfg = ServiceConfig.load(man.service_config)
    tok = lg.load_tokenizer(cfg.model)
    pool = lg.PromptPool.build(tok, tokenizer_id=cfg.model)
    plan = lg.build_plan(seed=man.seed, rate=man.arrival_rate_rps, duration_s=man.duration_s,
                         pool=pool, prompt_mix=man.prompt_mix, max_tokens=man.max_tokens,
                         long_ratio=man.long_ratio, phases=man.phases)

    out = RESULTS / run_id / "summary.json"
    old = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    new = summarise(store, run_id, plan=plan,
                    manifest_sha=run["manifest_sha256"],
                    service_info=old.get("service", {}))

    keys = [("by_class", "short.ttft_ms.p95"), ("by_class", "long.ttft_ms.p95"),
            ("client_lag_ms", "p99"), ("submitted", None), ("success", None)]
    diffs = []
    for a, b in keys:
        o = old.get(a)
        n = new.get(a)
        if b:
            o = (o or {}).get(b)
            n = (n or {}).get(b)
        if o != n:
            diffs.append(f"{a}{'.' + b if b else ''}: {o} -> {n}")
    if diffs:
        print("重算后数字变了（说明代码改动影响了指标，不是单纯加字段）：")
        for d in diffs:
            print("   ", d)
        print("原始行没动；先确认是预期的口径变化再提交。")
    else:
        print("重算前后关键数字一致（纯加字段）")

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已重写 {out}")
    store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按 manifest 跑一个 run")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--replay", action="store_true", help="只重建计划比对 hash，不发请求")
    ap.add_argument("--resummary", metavar="RUN_ID",
                    help="从库重算该 run 的 summary（不重跑）")
    ap.add_argument("--allow-dirty", action="store_true")
    ap.add_argument("--skip-guard", action="store_true")
    args = ap.parse_args(argv)

    man = Manifest.load(args.manifest)
    if args.replay:
        return replay(man)
    if args.resummary:
        return resummary(man, args.resummary, Path(args.db))
    return run_once(man, db_path=Path(args.db), skip_guard=args.skip_guard,
                    allow_dirty=args.allow_dirty)


if __name__ == "__main__":
    sys.exit(main())
