"""准入队列 + barrier 组批器（S2 第 1 步：policy=fcfs，尚无 max_wait 定时器）。

这一步只做两件事：**把批次边界从引擎手里拿回服务层**（PLAN D6 / AGENT.md B.16），
以及**证明拿回来的边界与引擎实际执行一致**（G2 的前半）。
max_wait 定时器是第 2 步、token 预算装箱是第 3 步、ledger 落库是第 4 步，这里都不做。

组批规则（第 1 步，刻意最简）：
  - 准入队列里有几条就拿几条，最多 `max_num_seqs`（= 引擎 --max-num-seqs，D8 同一上限）；
  - 队列空就等第一条，**不做任何等待填充**——"等多久"是 max_wait 的职责，
    现在先不引入它，否则第 1 步的边界数据会被一个未定参数污染；
  - 严格串行：一批完全跑完才取下一批。这不是偷懒，是 barrier 的必然——
    pause 冻结的是**全引擎**（PAUSED_ALL），上一批还在 decode 时冻结它等于自杀；
    而背靠背提交又会被引擎并进同一个 step（实测两批 7+8 被并成 [10,5]），
    边界当场失效。代价是没有流水线（D7 的尾效应因此更明显），必须如实报。

为什么不能"取一条就丢给引擎"（S1 的 passthrough 行为）：那样批次成员由引擎的
continuous batching 决定，"填充/等待"无法归因，这正是 S2 要修的东西。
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
        on_batch: Callable[[BatchMeta], Awaitable[None]] | None = None,
        log: Callable[[str], None] = print,
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"未知 policy {policy!r}，只支持 {POLICIES}")
        self.engine = engine
        self.admit_q = admit_q
        self.max_num_seqs = max_num_seqs
        self.spawn = spawn
        self.policy = policy
        self.on_batch = on_batch
        self.log = log
        self._seq = 0
        self._inflight: set[asyncio.Task] = set()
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

    async def _collect(self) -> list[Any]:
        """等第一条，然后把**此刻已经在队列里**的都拿走（不等待填充）。"""
        first = await self.admit_q.get()
        batch = [first]
        while len(batch) < self.max_num_seqs:
            try:
                batch.append(self.admit_q.get_nowait())
            except asyncio.QueueEmpty:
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

        tasks = [asyncio.create_task(self.spawn(rec, col))
                 for rec, col in zip(batch, collectors)]
        self._inflight.update(tasks)
        for t in tasks:
            t.add_done_callback(self._inflight.discard)
        # 严格串行：等整批结束才返回，下一批才可能被取走
        await asyncio.gather(*tasks, return_exceptions=True)

        if self.on_batch is not None:
            await self.on_batch(meta)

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
