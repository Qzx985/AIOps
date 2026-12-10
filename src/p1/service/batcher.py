"""准入队列 + barrier 组批器（S2 第 1 步：policy=fcfs，尚无 max_wait 定时器）。

这一步只做两件事：**把批次边界从引擎手里拿回服务层**（PLAN D6 / AGENT.md B.16），
以及**证明拿回来的边界与引擎实际执行一致**（G2 的前半）。
max_wait 定时器是第 2 步、token 预算装箱是第 3 步、ledger 落库是第 4 步，这里都不做。

组批规则（第 1 步，刻意最简）：
  - **自由槽位派发**：只要 `max_num_seqs − 在飞数` 还有空槽就提交，不整批串行；
  - 批内条数 = min(队列里现有的条数, 空槽数)，**不做等待填充**——"等多久凑批"
    是 max_wait 的职责（第 2 步），现在先不引入，否则第 1 步的边界数据会被一个
    未定参数污染；
  - 队列空就等第一条。

**为什么不是严格串行**（2026-12-09 实测，s2-smoke-fcfs-s101）：
串行下批大小只能等于"上一批跑完期间到达的条数"，系统自平衡在 n≈5.5，
但 TTFT = 批周期/2 + prefill ≈ 1.1 s 起，SLO 250 ms 结构性不可达；
更糟的是 max_wait 与它互斥：稳定条件 `1+λW ≥ λT` 在 λ=3.5、T=1.56 s 下
要求 **W ≥ 1.27 s**，预注册的 50 ms 会把容量压到 0.73 rps（只有到达率的 1/5）。
所以派发改成"有空槽就交"，批周期不再串行决定等待。

**重叠不会弄脏 prefill**（探针 2 实测）：`enable_chunked_prefill=false` 时引擎
不会把 prefill 与 decode 放进同一个 step——10 条在飞时提交 5 条新批，
scheduled_ts 仍是单值、极差 0.000 ms，新批 prefill 150.3 ms（空引擎对照 143.6 ms），
且 1500 个在飞输出里 0 个落在新批的 prefill 窗内。
边界与"整批同时 prefill"因此同时成立。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Sequence

POLICIES = ("passthrough", "fcfs", "budget")


def now_ns() -> int:
    return time.perf_counter_ns()


@dataclass
class BatchMeta:
    """一个批次的账本行。字段与 `observe/schema.sql::batches` 对齐（第 4 步直接落库）。"""

    batch_id: str
    policy: str
    formed_ns: int              # 批闭合成员的时刻（取完最后一条）
    submit_ns: int              # 交给引擎的时刻（resume 完成，S2 决定）
    n_seqs: int
    sum_prompt_tokens: int
    max_prompt_tokens: int
    min_prompt_tokens: int
    max_wait_ms: float          # 批内最老那条在准入队列里待了多久
    oldest_request_id: str
    request_ids: list[str]
    notes: str | None = None
    # 屏障自身开销单列：它不属于任何请求的五段，但不能假装不存在
    timing: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "policy": self.policy,
            "formed_ns": self.formed_ns,
            "submit_ns": self.submit_ns,
            "n_seqs": self.n_seqs,
            "sum_prompt_tokens": self.sum_prompt_tokens,
            "max_prompt_tokens": self.max_prompt_tokens,
            "min_prompt_tokens": self.min_prompt_tokens,
            "max_wait_ms": self.max_wait_ms,
            "oldest_request_id": self.oldest_request_id,
            "request_ids": self.request_ids,
            "notes": self.notes,
            "timing": self.timing,
        }


class BarrierBatcher:
    """从准入队列取请求 → 组成批 → barrier 提交 → 等整批结束 → 下一批。"""

    def __init__(
        self,
        *,
        engine: Any,
        admit_q: asyncio.Queue,
        max_num_seqs: int,
        spawn: Callable[[Any, Any], Awaitable[None]],
        policy: str = "fcfs",
        max_wait_ms: float = 0.0,
        token_budget: int | None = None,
        starvation_n: int = 3,
        batch_target: int = 1,
        on_batch: Callable[[BatchMeta], Awaitable[None]] | None = None,
        log: Callable[[str], None] = print,
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"未知 policy {policy!r}，只支持 {POLICIES}")
        if max_wait_ms < 0:
            raise ValueError(f"max_wait_ms 不能为负：{max_wait_ms}")
        # S3 攒批目标。1 = S2 行为（有空槽就发），>1 = 等够 N 个空槽才发车。
        # 上限必须 ≤ max_num_seqs，否则永远等不到 N 个空槽 → 组批器死等（不报错、不超时）。
        if batch_target < 1:
            raise ValueError(f"batch_target 必须 ≥ 1：{batch_target}")
        if batch_target > max_num_seqs:
            raise ValueError(
                f"batch_target={batch_target} 超过 max_num_seqs={max_num_seqs}："
                f"空槽数永远到不了，组批器会永久阻塞")
        if policy == "budget" and not token_budget:
            raise ValueError("policy=budget 必须给 token_budget（装箱没有预算就没有意义）")
        if starvation_n < 1:
            raise ValueError(f"starvation_n 必须 ≥ 1：{starvation_n}")
        self.engine = engine
        self.admit_q = admit_q
        # S6：长请求独立队列。默认关闭，开启后才分流（既有 run 的行为逐字不变）。
        # 为什么不用"第二个并发提交者"：两个协程同时进 engine.add_batch 会让
        # pause/resume 交错，两批混进同一个 step，G2 的"整批同时 prefill"当场失效。
        # 这里改成一个循环内**按类交替取队列**，提交者始终只有一个 —— 原子性由结构保证。
        self.admit_q_long: asyncio.Queue = asyncio.Queue()
        self._pending_long: deque = deque()
        self.isolate_long_on = False
        self.long_max_num_seqs = 0
        self._inflight_long = 0
        self._long_tasks: set[asyncio.Task] = set()
        self._last_was_long = False
        self.max_num_seqs = max_num_seqs
        self.spawn = spawn
        self.policy = policy
        self.max_wait_ms = max_wait_ms
        self.token_budget = token_budget
        self.starvation_n = starvation_n
        self.batch_target = batch_target
        # 被装箱退回的请求（带"已被跳过几次"），下一个批优先试它们
        self._pending: deque[tuple[Any, int]] = deque()
        self._last_pack: dict[str, Any] = {}
        self.on_batch = on_batch
        self.log = log
        self._seq = 0
        self._inflight: set[asyncio.Task] = set()
        self._inflight_n = 0
        self._slot_free = asyncio.Event()
        self.batches: list[BatchMeta] = []

    # ---------------------------------------------------------------- 热改上限
    def set_max_num_seqs(self, value: int, *, batch_target: int | None = None) -> dict:
        """运行中改并发上限（S4 的 `f-conc` 走这条路，ADR 0005 D-25）。

        **为什么必须有这个入口，而不是重启服务改引擎参数**：
        `max_num_seqs` 是引擎启动参数，改它要重启 -> SSE 全断 -> 产生一批
        error/still_queued，那些失败会计入成功率分母，与"过载造成的失败"混在一起分不开
        （B.9 最忌讳的事）。组批权在服务层（D6/D8），所以有效并发上限本来就是这里这个数；
        改它确实降低了这个系统的并发上限，且不打断在飞请求。

        **代价（报告必须写）**：这不是"引擎容量上限下降"。引擎侧仍是 15，
        批次边界校验不受影响（提交的批永远 ≤ 8，引擎不会拆），但故障性质要如实描述。

        两条硬约束，都是为了不制造"不报错、不超时、就是不干活"的死状态：

        - `value >= batch_target`：攒批要等够 N 个空槽，空槽数永远到不了 N 就是
          **永久阻塞**（本文件构造时那条断言防的就是这个，热改会把构造期的保护绕过去）。
        - `value >= 1`。
        """
        if value < 1:
            raise ValueError(f"max_num_seqs 必须 ≥ 1：{value}")
        bt = self.batch_target if batch_target is None else int(batch_target)
        if value < bt:
            raise ValueError(
                f"新上限 {value} < batch_target={bt}：空槽数永远到不了 {bt}，"
                f"组批器会永久阻塞且不报错（S3 踩过的同类失败）")
        old = self.max_num_seqs
        self.max_num_seqs = int(value)
        # 上限可能被抬高：原来被卡住的 _collect 要能被唤醒，否则新空槽白给。
        if self.free_slots() > 0:
            self._slot_free.set()
        return {"key": "max_num_seqs", "old": old, "new": int(value),
                "inflight_now": self._inflight_n,
                "free_slots_now": self.free_slots(),
                "degraded_to_serial": int(value) == bt,
                "note": ("新上限等于 batch_target：会退化成'等全部槽空才发车'的串行批"
                         if int(value) == bt else "")}

    def set_token_budget(self, value: int) -> dict:
        """运行中改 token 预算。**S5 只把它当"无关变更"用**（ADR 0006 D-34）。

        `_pack()` 的第一行就是 `if self.policy != "budget": return ...`，
        所以在 fcfs/passthrough 臂上，这个值在整条决策路径上**从未被读取**：
        装箱、跳过计数、老化置顶、强制单发四条路都走不到。
        因此改它是一次**可证明的 no-op**——账本有行、有真实生效时刻、下游零行为变化。
        这正是它能当混淆项的原因：它不像"改 max_num_seqs 15→14"，后者只是"幅度小"，
        而"幅度小"不等于"无因果"。

        对 budget 臂它**是**生效参数，改它就是一次真实的容量变化 —— 一律拒绝。
        把这种变更伪装成"无关"，等于在混淆实验里偷偷种一个真故障。
        """
        if self.policy == "budget":
            raise ValueError(
                "policy=budget 时 token_budget 是生效参数，热改它就是真故障；"
                "「无关变更」实验不许用它（conf/s5.yaml::unrelated_change.guard）")
        if int(value) < 1:
            raise ValueError(f"token_budget 必须 ≥ 1：{value}")
        old = self.token_budget
        self.token_budget = int(value)
        return {"key": "token_budget", "old": old, "new": int(value),
                "read_by_policy": self.policy,
                "noop": True,
                "note": f"policy={self.policy} 不读 token_budget，本次变更下游零影响"}

    def set_isolate_long(self, on: bool, long_max_num_seqs: int | None = None) -> dict:
        """长请求独立排队/独立组批的开关（S6 第三类动作）。

        语义：开的瞬间起，长请求进 `admit_q_long`，只在**长侧**组批；
        短请求继续走原队列，两个类别的批永不混装 —— 这正是"尾效应"故障的解药
        （短请求不再排在一批长 prefill 后面）。

        **没有引入第二个提交者**：主循环一次只从一侧取，`engine.add_batch` 仍然串行，
        所以 pause/resume 不会交错，G2 的"整批进同一 step"由结构保证，不需要锁。

        边界：`budget` 策略下长请求本来就有老化置顶，隔离会让预算按类切开，
        语义变化太大，先拒掉；`passthrough` 没有组批概念，也拒。
        """
        if self.policy == "passthrough":
            raise ValueError("passthrough 没有组批概念，不能隔离长请求")
        if self.policy == "budget":
            raise ValueError(
                "budget 策略下长请求已有老化置顶，按类隔离会让预算切片语义变化过大；"
                "本动作只在 fcfs 上开放")
        old = {"on": self.isolate_long_on, "long_max_num_seqs": self.long_max_num_seqs}
        if on:
            n = int(long_max_num_seqs or 0)
            if n < 1:
                raise ValueError(f"隔离长请求必须给 long_max_num_seqs >= 1：{long_max_num_seqs}")
            if n > self.max_num_seqs:
                raise ValueError(
                    f"long_max_num_seqs={n} 超过总并发上限 {self.max_num_seqs}："
                    f"长侧独占的槽数不可能多于总数")
            self.isolate_long_on = True
            self.long_max_num_seqs = n
        else:
            self.isolate_long_on = False
            # 关闭时把长队列里积压的请求**并回主队列**（尾部追加，保持 FIFO 先后）
            while not self.admit_q_long.empty():
                self.admit_q.put_nowait(self.admit_q_long.get_nowait())
            self._pending.extend(self._pending_long)
            self._pending_long.clear()
        return {"key": "isolate_long", "old": old["on"], "new": bool(on),
                "old_long_max_num_seqs": old["long_max_num_seqs"],
                "new_long_max_num_seqs": self.long_max_num_seqs,
                "inflight_long_now": self._inflight_long,
                "note": ("长请求转独立队列并独立组批" if on else "长请求并回主队列")}

    # ---------------------------------------------------------------- 主循环
    async def run(self) -> None:
        while True:
            if self.policy == "passthrough":
                # 只取一条：若走 _collect 会一次拿走最多 15 条，而这里只提交第一条，
                # 其余就被静默吞掉了（自检 t_passthrough 抓到的就是这个）。
                await self._submit_passthrough(await self.admit_q.get())
                continue
            q, pending, long_side = self._pick_source()
            batch = await self._collect(q, pending, long_side)
            if batch:
                await self._submit_barrier(batch, long_side=long_side)

    def _pick_source(self) -> tuple[asyncio.Queue, deque, bool]:
        """选这一批从哪个队列取：隔离关闭时永远取短队列（= 旧行为）。

        隔离打开时**按类交替**（上一批 long 就优先 short），并在被选一侧为空、
        另一侧有货时换边。交替而不是"谁多给谁"：后者在长请求持续到达时会把
        短请求按在地上，那是另一种饿死（S2 的冻结策略就是被这件事否掉的）。

        长请求在飞数到达 `long_max_num_seqs` 时一律让给短请求 —— 这是隔离的
        全部意义：短请求不再排在一批长 prefill 后面。
        """
        if not self.isolate_long_on:
            return self.admit_q, self._pending, False

        long_ready = bool(self._pending_long) or not self.admit_q_long.empty()
        short_ready = bool(self._pending) or not self.admit_q.empty()
        if self._inflight_long >= self.long_max_num_seqs:
            long_ready = False
        # 两侧都空时**必须**选短队列：选长队列会把主循环睡死在长侧，
        # 短请求到了也没人取（a-len-p 第一次跑就是这样把系统卡住的：
        # 140 成功 / 90 rejected / 70 still_queued）。
        take_long = long_ready and (not self._last_was_long or not short_ready)
        if take_long:
            return self.admit_q_long, self._pending_long, True
        return self.admit_q, self._pending, False

    def free_slots(self) -> int:
        return max(0, self.max_num_seqs - self._inflight_n)

    def _other_side_waiting(self, long_side: bool) -> bool:
        """**另一侧**是否还有请求在等（只在不隔离时恒为 False）。

        "有活"的口径包含 `_pending`：被装箱/截断退回的请求还没进批，它们同样在等，
        而且往往是最老的。只看 `admit_q.empty()` 会把"退回来的一堆"当成"没人等"，
        于是又一次占住循环。

        隔离关闭时直接 False —— 这条短路是"对既有 run 零影响"的保证：
        没有另一侧，就没有可让的槽，行为必须与修复前完全一致。
        """
        if not self.isolate_long_on:
            return False
        if long_side:
            return bool(self._pending) or not self.admit_q.empty()
        return bool(self._pending_long) or not self.admit_q_long.empty()

    async def _collect(self, q: asyncio.Queue | None = None,
                       pending: deque | None = None,
                       long_side: bool = False) -> list[Any]:
        """等空槽 → 组候选池 → 按策略装箱，返回**本批成员**。

        候选池的来源顺序有讲究：
          1. `_pending` 先出（上一批因装不下被退回来的，必须保持 FIFO 先到先试，
             否则被退回来的请求会被新来的持续插队——那就是饿死）；
          2. 再按 `max_wait` 从准入队列补到"空槽数"为止。

        `max_wait` 的语义（预注册，跑完不许改）：
          - 批**满了**（候选数用尽空槽）立刻闭批，不等满 max_wait；
          - 队列里**还有**就直接拿，不睡；
          - 队列**空了**才睡，最多睡到 deadline；期间来一条收一条。
        所以 max_wait 是"批未满时最多额外等多久"，不是"每条请求固定等多久"。
        它直接换成了延迟：`queue_wait` 会因此上一个台阶，必须如实报。

        `batch_target` 的语义（S3 起，ADR 0004 D-18，v2）：
          - 1（默认）= S2 行为：有空槽就发车，批大小 = 那一刻的空槽数；
          - >1 = 先攒到最多 N 条候选、按策略装箱，然后**只等本批实际装下的条数个空槽**。
          空槽是上一批完成时一个个腾出来的，不等就只能发 1–3 条（S2 §4.5 的不动点），
          `max_wait` 救不了它——饱和时限制来自空槽而不是队列长度。
          代价是并发在 `[max_num_seqs−批大小, max_num_seqs]` 之间摆动、均值低于上限，
          容量会掉（pilot 实测 fcfs 从 5.9 掉到 2.9）。这是"用并发换批大小"，不是免费的。

        v1 的教训（pilot 1，2026-12-09）：第一版"先等 N 个空槽再装箱"，让 budget 装 2.43 条
        也要等 8 个槽，每轮白等 5.6 个，两版容量都塌到 2.92 rps。等槽数必须等于**本批实际
        用到的槽数**，否则等槽本身就成了容量瓶颈，跟策略无关了。
        """
        q = self.admit_q if q is None else q
        pending = self._pending if pending is None else pending
        # 长侧还要额外限**批大小**：只在飞数受限时，一个长批仍可能一次抓走 8 个槽
        # （a-len-p3 就是这样：长批占 8/15 槽近 2 s，短请求排队从 445 飙到 1919）。
        room = None
        if long_side and self.isolate_long_on:
            room = max(1, self.long_max_num_seqs - self._inflight_long)
        if self.batch_target <= 1:
            return await self._collect_free_slot(q, pending, room=room)

        # S3 攒批：先收候选 → 装箱 → 等"本批条数"个空槽 → 提交
        target = self.batch_target if room is None else max(1, min(self.batch_target, room))
        cands = await self._gather_candidates(target, q, pending)
        chosen, left, info = self._pack(cands, target)
        # 退回队列的保持原顺序，下次仍按 FIFO 先试
        pending.extend(left)
        self._last_pack = info
        if not chosen:
            return []

        need = len(chosen)          # ← 等实际用到的槽数，不是 target
        free = self.free_slots()
        if free >= need:
            return chosen

        # ---------------------------------------------------------------- 等槽
        # 这里是 S6 那条结论的落点：`await self._slot_free.wait()` 会**占住整个主循环**，
        # 单循环设计下，一侧等槽期间另一侧根本不会被 `_pick_source` 选中 —— 饿死。
        # a-len-p3 实测：隔离把短 prefill 从 393 修到 255（生效），却把短排队从 445
        # 推到 1919（反噬），根因就是这个循环。
        #
        # 修法（拍板：等槽时截断本批）：
        #   空槽 > 0 且**另一侧有活** → 按当前空槽数截断发车，余下按 FIFO 退回 pending；
        #   否则 → 原样等（与修复前逐位相同）。
        #
        # 为什么"另一侧有活"这个条件是必须的，不是偷懒：
        # 无条件截断等于把 batch_target 废掉 —— 空槽 1 个就发 1 条，`batch_target=8`
        # 的"等够 8 个空槽"永远走不到，批大小退回 S2 的 1.03。而 batch_target 是
        # ADR 0004 D-18 预注册的容量/延迟权衡，不能在修饿死的时候顺手拆掉。
        # 隔离关闭时没有"另一侧"，所以本函数对既有 run 的行为**一字不变**，
        # G2 的边界证据与 34 份历史 manifest 全部不受影响。
        while True:
            if free > 0 and self._other_side_waiting(long_side):
                keep, back = chosen[:free], chosen[free:]
                # 退回**队首**且保持原顺序：它们比新到的请求先到，必须继续先试，
                # 否则被截断的请求会被新流量持续插队（那就是另一种饿死）。
                pending.extendleft(reversed([(rec, 0) for rec in back]))
                self._last_pack = {**self._last_pack,
                                   "truncated_to_free_slots": free,
                                   "truncated_back_to_pending": len(back),
                                   "truncated_because": "另一侧有请求在等，不能占住循环"}
                return keep
            self._slot_free.clear()
            await self._slot_free.wait()
            free = self.free_slots()
            if free >= need:
                return chosen

    async def _collect_free_slot(self, q: asyncio.Queue | None = None,
                                pending: deque | None = None,
                                room: int | None = None) -> list[Any]:
        """S2 原路径：有空槽就发，批大小 = 那一刻的空槽数。batch_target=1 时走这里。"""
        q = self.admit_q if q is None else q
        pending = self._pending if pending is None else pending
        while self.free_slots() <= 0:
            self._slot_free.clear()
            await self._slot_free.wait()
        limit = self.free_slots()
        if room is not None:
            limit = min(limit, room)

        cands = await self._gather_candidates(limit, q, pending)
        chosen, left, info = self._pack(cands, limit)
        pending.extend(left)
        self._last_pack = info
        return chosen

    async def _gather_candidates(self, limit: int, q: asyncio.Queue | None = None,
                                 pending: deque | None = None) -> list[tuple[Any, int]]:
        """凑候选池：`pending` 先出，再按 `max_wait` 从该侧的准入队列补到 limit 为止。"""
        q = self.admit_q if q is None else q
        pending = self._pending if pending is None else pending
        cands: list[tuple[Any, int]] = []
        while pending and len(cands) < limit:
            cands.append(pending.popleft())
        if not cands:
            if self.isolate_long_on:
                # 隔离时不许无条件 await：那一侧可能整段时间都没有该类请求，
                # 而另一侧正在积压。短超时轮询让主循环每 50 ms 回去重新选源。
                try:
                    cands.append((await asyncio.wait_for(q.get(), 0.05), 0))
                except asyncio.TimeoutError:
                    return []
            else:
                cands.append((await q.get(), 0))

        if self.max_wait_ms <= 0:
            while len(cands) < limit:
                try:
                    cands.append((q.get_nowait(), 0))
                except asyncio.QueueEmpty:
                    break
        else:
            # 用 monotonic 而不是 perf_counter_ns：这里只做时长比较，
            # 落库的时刻仍走 now_ns()，两套钟不混算。
            deadline = time.monotonic() + self.max_wait_ms / 1000.0
            while len(cands) < limit:
                try:
                    cands.append((q.get_nowait(), 0))
                    continue
                except asyncio.QueueEmpty:
                    pass
                remain = deadline - time.monotonic()
                if remain <= 0:
                    break
                try:
                    cands.append((await asyncio.wait_for(q.get(), timeout=remain), 0))
                except asyncio.TimeoutError:
                    break
        return cands

    def _pack(self, cands: list[tuple[Any, int]], limit: int
              ) -> tuple[list[Any], list[tuple[Any, int]], dict[str, Any]]:
        """按策略决定本批成员。

        fcfs：来者不拒，取到空槽用尽为止（不看 token）。
        budget：在 token 预算内装箱；装不下的退回下一批。
                装不下就退回，正是长请求被饿死的来源——所以有老化：
                连续被跳过 `starvation_n` 次的请求**置顶**，下一批第一个装它。
                注意是"置顶"而不是"强行塞进去"：塞进去会让批超预算，
                引擎就会把这一批拆成两个 step，边界当场失效（G2 靠这个判）。
        """
        if self.policy != "budget":
            return [r for r, _ in cands[:limit]], [], {"n_skipped": 0, "used_tokens": None}

        budget = self.token_budget or 0
        aged = [c for c in cands if c[1] >= self.starvation_n]
        fresh = [c for c in cands if c[1] < self.starvation_n]
        order = aged + fresh          # 老化置顶，组内仍按到达顺序

        chosen: list[Any] = []
        left: list[tuple[Any, int]] = []
        used = 0
        forced_solo = 0
        for rec, skips in order:
            tok = int(rec.prompt_tokens or 0)
            if len(chosen) >= limit:
                left.append((rec, skips))
                continue
            if used + tok <= budget:
                chosen.append(rec)
                used += tok
                continue
            if not chosen:
                # 单条就超预算：永远等不到能装下它的批，必须单发，
                # 否则就是无限期饿死。记账，不许静默。
                chosen.append(rec)
                used += tok
                forced_solo += 1
                continue
            left.append((rec, skips + 1))

        return chosen, left, {
            "n_skipped": len(left),
            "used_tokens": used,
            "token_budget": budget,
            "starvation_n": self.starvation_n,
            "n_aged_promoted": len(aged),
            "n_forced_solo": forced_solo,
        }

    # ---------------------------------------------------------------- 提交
    async def _submit_barrier(self, batch: Sequence[Any], *, long_side: bool = False) -> None:
        formed_ns = now_ns()
        batch_id = self._next_id()
        for rec in batch:
            rec.batch_id = batch_id

        collectors, submit_ns, detail = await self.engine.add_batch(batch)
        # 整批共用同一个 processing_start：这就是 barrier 的定义——
        # queue_wait 因此包含"等成批"的时间，prefill 从交给引擎那一刻起算。
        for rec in batch:
            rec.processing_start_ns = submit_ns

        meta = self._meta(batch_id, batch, formed_ns, submit_ns, detail)
        self.batches.append(meta)
        if self.on_batch is not None:
            await self.on_batch(meta)

        # 自由槽位派发：不在这里等整批跑完，否则就退回串行了。
        # 在飞数按"条"记（一个请求一个 task），批完成一条就还一个槽。
        self._inflight_n += len(batch)
        if long_side:
            self._inflight_long += len(batch)
            self._last_was_long = True
        else:
            self._last_was_long = False
        for rec, col in zip(batch, collectors):
            task = asyncio.create_task(self.spawn(rec, col))
            self._inflight.add(task)
            if long_side:
                self._long_tasks.add(task)
            task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._inflight.discard(task)
        self._inflight_n = max(0, self._inflight_n - 1)
        if task in self._long_tasks:
            self._long_tasks.discard(task)
            self._inflight_long = max(0, self._inflight_long - 1)
        if self.free_slots() > 0:
            self._slot_free.set()

    async def _submit_passthrough(self, rec: Any) -> None:
        """S1 语义：来一条交一条，不等返回。只用于回归对照，不是 S2 的组批策略。"""
        batch_id = self._next_id()
        rec.batch_id = batch_id
        collectors, submit_ns, detail = await self.engine.add_batch([rec], pause=False)
        rec.processing_start_ns = submit_ns
        meta = self._meta(batch_id, [rec], submit_ns, submit_ns, detail)
        self.batches.append(meta)
        task = asyncio.create_task(self.spawn(rec, collectors[0]))
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        if self.on_batch is not None:
            await self.on_batch(meta)

    # ---------------------------------------------------------------- 记账
    def _next_id(self) -> str:
        self._seq += 1
        return f"b{self._seq:05d}"

    def _meta(self, batch_id: str, batch: Sequence[Any], formed_ns: int,
              submit_ns: int, detail: dict[str, Any]) -> BatchMeta:
        tokens = [int(r.prompt_tokens or 0) for r in batch]
        waits = [max(0, formed_ns - r.enqueued_ns) if r.enqueued_ns else 0 for r in batch]
        oldest = max(range(len(batch)), key=lambda i: waits[i])
        # 把生效的策略参数与装箱结果记进账本：不然事后无法判断"这批为什么这么小"
        detail = {**detail, "max_wait_ms_cfg": self.max_wait_ms,
                  "batch_target_cfg": self.batch_target,
                  "policy": self.policy, **self._last_pack}
        # `batches` 表只有 notes 这一个自由文本列，没有 timing 列 ——
        # 所以"截断发生过"这件事**必须写进 notes**，否则它只活在内存里。
        # 按 B.14「抓不到的等于没发生」：一次没落库的处置痕迹，事后无法证明处置落地
        # （a-len-p5 就是这样：跑完才发现"截断到底触发了没有"查不到）。
        notes: list[str] = []
        if detail.get("pause_error"):
            notes.append(f"pause 失败已降级为普通 gather：{detail['pause_error']}")
        if "truncated_to_free_slots" in detail:
            notes.append(
                f"等槽截断：按当前 {detail['truncated_to_free_slots']} 个空槽发车，"
                f"余 {detail.get('truncated_back_to_pending')} 条退回 pending 队首")
        return BatchMeta(
            batch_id=batch_id,
            policy=self.policy,
            formed_ns=formed_ns,
            submit_ns=submit_ns,
            n_seqs=len(batch),
            sum_prompt_tokens=sum(tokens),
            max_prompt_tokens=max(tokens) if tokens else 0,
            min_prompt_tokens=min(tokens) if tokens else 0,
            max_wait_ms=round(waits[oldest] / 1e6, 3),
            oldest_request_id=batch[oldest].request_id,
            request_ids=[r.request_id for r in batch],
            notes=("；".join(notes) or None),
            timing=detail,
        )
