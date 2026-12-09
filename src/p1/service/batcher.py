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
        on_batch: Callable[[BatchMeta], Awaitable[None]] | None = None,
        log: Callable[[str], None] = print,
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"未知 policy {policy!r}，只支持 {POLICIES}")
        if max_wait_ms < 0:
            raise ValueError(f"max_wait_ms 不能为负：{max_wait_ms}")
        self.engine = engine
        self.admit_q = admit_q
        self.max_num_seqs = max_num_seqs
        self.spawn = spawn
        self.policy = policy
        self.max_wait_ms = max_wait_ms
        self.on_batch = on_batch
        self.log = log
        self._seq = 0
        self._inflight: set[asyncio.Task] = set()
        self._inflight_n = 0
        self._slot_free = asyncio.Event()
        self.batches: list[BatchMeta] = []

    # ---------------------------------------------------------------- 主循环
    async def run(self) -> None:
        while True:
            if self.policy == "passthrough":
                # 只取一条：若走 _collect 会一次拿走最多 15 条，而这里只提交第一条，
                # 其余就被静默吞掉了（自检 t_passthrough 抓到的就是这个）。
                await self._submit_passthrough(await self.admit_q.get())
            else:
                batch = await self._collect()
                if batch:
                    await self._submit_barrier(batch)

    def free_slots(self) -> int:
        return max(0, self.max_num_seqs - self._inflight_n)

    async def _collect(self) -> list[Any]:
        """等到有空槽 → 取第一条 → 按 `max_wait` 尽量凑满，凑不到就等到超时。

        max_wait 的语义（预注册，跑完不许改）：
          - 批**满了**（已用掉全部空槽）立刻闭批，不等满 max_wait；
          - 队列里**还有**就直接拿，不睡；
          - 队列**空了**才睡，最多睡到 deadline；期间来一条收一条。
        所以 max_wait 是"批未满时最多额外等多久"，不是"每条请求固定等多久"。
        它直接换成了延迟：`queue_wait` 会因此上一个台阶，必须如实报。

        max_wait_ms=0 时退化为"有多少拿多少"（第 1 步的行为）。
        """
        while self.free_slots() <= 0:
            self._slot_free.clear()
            await self._slot_free.wait()
        first = await self.admit_q.get()
        batch = [first]

        if self.max_wait_ms <= 0:
            while len(batch) < self.free_slots():
                try:
                    batch.append(self.admit_q.get_nowait())
                except asyncio.QueueEmpty:
                    break
            return batch

        # 用 monotonic 而不是 perf_counter_ns：这里只做时长比较，
        # 落库的时刻仍走 now_ns()，两套钟不混算。
        deadline = time.monotonic() + self.max_wait_ms / 1000.0
        while len(batch) < self.free_slots():
            try:
                batch.append(self.admit_q.get_nowait())
                continue
            except asyncio.QueueEmpty:
                pass
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            try:
                batch.append(await asyncio.wait_for(self.admit_q.get(), timeout=remain))
            except asyncio.TimeoutError:
                break
        return batch

    # ---------------------------------------------------------------- 提交
    async def _submit_barrier(self, batch: Sequence[Any]) -> None:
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
        for rec, col in zip(batch, collectors):
            task = asyncio.create_task(self.spawn(rec, col))
            self._inflight.add(task)
            task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._inflight.discard(task)
        self._inflight_n = max(0, self._inflight_n - 1)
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
        # 把生效的 max_wait 记进账本：不然事后无法判断"这批为什么这么小"
        detail = {**detail, "max_wait_ms_cfg": self.max_wait_ms}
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
            notes=(f"pause 失败已降级为普通 gather：{detail['pause_error']}"
                   if detail.get("pause_error") else None),
            timing=detail,
        )
