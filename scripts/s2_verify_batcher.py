"""S2 组批器自检（纯 CPU，不需要 GPU / vLLM）。

只测**策略与记账**，不测引擎：引擎侧那一段由 `scripts/s2_probe_barrier.py` 负责
（它证明了 gather 不可用、pause_fast 可用）。这里用假引擎把组批器的行为钉死，
免得以后改 max_wait 或装箱时把"严格串行""整批同一 processing_start"悄悄改掉。

跑法：PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py
"""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.service.batcher import BarrierBatcher  # noqa: E402

FAILS: list[str] = []
TOTAL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global TOTAL
    TOTAL += 1
    if cond:
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAILS.append(name)
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def now_ns() -> int:
    return time.perf_counter_ns()


@dataclass
class FakeRec:
    request_id: str
    prompt_tokens: int
    max_tokens: int = 64
    temperature: float = 0.0
    prompt_ids: list[int] = field(default_factory=lambda: [1, 2, 3])
    prompt_text: str = "x"
    arrived_ns: int = 0
    enqueued_ns: int | None = None
    processing_start_ns: int | None = None
    first_token_ns: int | None = None
    finish_ns: int | None = None
    batch_id: str | None = None


class FakeEngine:
    """记录 add_batch 的调用；collector 只是一个占位对象。"""

    def __init__(self, pause_error: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.pause_flags: list[bool] = []
        self.pause_error = pause_error

    async def add_batch(self, recs: list[FakeRec], *, pause: bool = True):
        self.calls.append([r.request_id for r in recs])
        self.pause_flags.append(pause)
        detail = {"pause_ms": 1.0, "add_ms": 3.0, "resume_ms": 1.5,
                  "paused": pause and self.pause_error is None,
                  "pause_error": self.pause_error}
        return [object() for _ in recs], now_ns(), detail


def make_recs(n: int, prefix: str = "r", tokens: int = 200) -> list[FakeRec]:
    t = now_ns()
    return [FakeRec(request_id=f"{prefix}{i}", prompt_tokens=tokens, enqueued_ns=t)
            for i in range(n)]


async def t_collect_cap() -> None:
    q: asyncio.Queue = asyncio.Queue()
    for r in make_recs(20):
        q.put_nowait(r)
    eng = FakeEngine()
    done: list[str] = []

    async def spawn(rec: FakeRec, col: Any) -> None:
        done.append(rec.request_id)

    b = BarrierBatcher(engine=eng, admit_q=q, max_num_seqs=15, spawn=spawn, log=lambda *_: None)
    batch = await b._collect()
    check("取批不超过 max_num_seqs（塞 20 取 15）", len(batch) == 15, f"{len(batch)} 条")
    check("取批是 FIFO（先来的先走）", [r.request_id for r in batch][:3] == ["r0", "r1", "r2"],
          "r0,r1,r2 在前")
    rest = q.qsize()
    check("剩下的留在准入队列里（没被吞掉）", rest == 5, f"剩 {rest} 条")


async def t_wait_first() -> None:
    q: asyncio.Queue = asyncio.Queue()
    eng = FakeEngine()
    b = BarrierBatcher(engine=eng, admit_q=q, max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0), log=lambda *_: None)
    task = asyncio.create_task(b._collect())
    await asyncio.sleep(0.05)
    check("队列空时阻塞等第一条（不空转出一批 0 条）", not task.done())
    q.put_nowait(make_recs(1)[0])
    batch = await asyncio.wait_for(task, timeout=1.0)
    check("来一条就交一条（第 1 步没有 max_wait，不等待填充）", len(batch) == 1, f"{len(batch)} 条")


async def t_serial() -> None:
    """严格串行：第 1 批没跑完，第 2 批不许提交。"""
    q: asyncio.Queue = asyncio.Queue()
    for r in make_recs(6):
        q.put_nowait(r)
    eng = FakeEngine()
    order: list[str] = []

    async def spawn(rec: FakeRec, col: Any) -> None:
        await asyncio.sleep(0.02)
        order.append(rec.request_id)

    b = BarrierBatcher(engine=eng, admit_q=q, max_num_seqs=3, spawn=spawn, log=lambda *_: None)
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.01)
    check("第 1 批跑完之前，引擎只收到 1 次提交", len(eng.calls) == 1, f"{len(eng.calls)} 次")
    await asyncio.sleep(0.08)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    check("两批按序提交（第 2 批在第 1 批之后）",
          len(eng.calls) >= 2 and eng.calls[0] == ["r0", "r1", "r2"] and eng.calls[1] == ["r3", "r4", "r5"],
          f"{eng.calls}")
    check("批内请求全部完成才进下一批", order[:3] == ["r0", "r1", "r2"], f"{order[:3]}")


async def t_meta() -> None:
    q: asyncio.Queue = asyncio.Queue()
    recs = make_recs(3)
    # 人为让最老那条等更久：enqueued 早 40 ms
    recs[0].enqueued_ns = now_ns() - 40_000_000
    for r in recs:
        q.put_nowait(r)
    eng = FakeEngine()
    seen: list[Any] = []

    async def spawn(rec: FakeRec, col: Any) -> None:
        return None

    async def on_batch(meta: Any) -> None:
        seen.append(meta)

    b = BarrierBatcher(engine=eng, admit_q=q, max_num_seqs=15, spawn=spawn,
                       on_batch=on_batch, log=lambda *_: None)
    await b._submit_barrier(await b._collect())

    m = seen[0]
    check("batch_id 形如 b00001", m.batch_id == "b00001", m.batch_id)
    check("批内 request_id 全在账本里", m.request_ids == ["r0", "r1", "r2"], str(m.request_ids))
    check("n_seqs 与批内条数一致", m.n_seqs == 3, str(m.n_seqs))
    check("sum/max/min prompt_tokens 正确",
          (m.sum_prompt_tokens, m.max_prompt_tokens, m.min_prompt_tokens) == (600, 200, 200),
          f"{m.sum_prompt_tokens}/{m.max_prompt_tokens}/{m.min_prompt_tokens}")
    check("oldest_request_id 指向等最久的那条", m.oldest_request_id == "r0", m.oldest_request_id)
    check("max_wait_ms ≥ 40（等最久那条的队列停留）", m.max_wait_ms >= 40, f"{m.max_wait_ms} ms")
    same = {r.processing_start_ns for r in recs}
    check("整批共用一个 processing_start（barrier 的定义）", len(same) == 1, str(same))
    check("processing_start == submit_ns", same == {m.submit_ns}, f"{same} vs {m.submit_ns}")
    check("批内 batch_id 一致", {r.batch_id for r in recs} == {m.batch_id})
    check("pause 明细被记下（不含则无法归因屏障开销）",
          set(m.timing) >= {"pause_ms", "add_ms", "resume_ms", "paused"}, str(m.timing))


async def t_ids_monotonic() -> None:
    q: asyncio.Queue = asyncio.Queue()
    eng = FakeEngine()
    b = BarrierBatcher(engine=eng, admit_q=q, max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0), log=lambda *_: None)
    ids = []
    for _ in range(3):
        for r in make_recs(2):
            q.put_nowait(r)
        await b._submit_barrier(await b._collect())
        ids.append(b.batches[-1].batch_id)
    check("batch_id 单调递增且不重复", ids == ["b00001", "b00002", "b00003"], str(ids))


async def t_passthrough() -> None:
    q: asyncio.Queue = asyncio.Queue()
    for r in make_recs(3):
        q.put_nowait(r)
    eng = FakeEngine()
    b = BarrierBatcher(engine=eng, admit_q=q, max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0.05), policy="passthrough",
                       log=lambda *_: None)
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.02)
    check("passthrough 不等待返回（3 条各成一批、已全提交）", len(eng.calls) == 3, f"{len(eng.calls)} 次")
    check("passthrough 不调用 pause（保持 S1 语义）", eng.pause_flags == [False, False, False],
          str(eng.pause_flags))
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def t_pause_degraded() -> None:
    q: asyncio.Queue = asyncio.Queue()
    for r in make_recs(2):
        q.put_nowait(r)
    eng = FakeEngine(pause_error="AttributeError: no pause_generation_async")
    seen: list[Any] = []

    async def on_batch(meta: Any) -> None:
        seen.append(meta)

    b = BarrierBatcher(engine=eng, admit_q=q, max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0), on_batch=on_batch,
                       log=lambda *_: None)
    await b._submit_barrier(await b._collect())
    check("pause 失败不静默：notes 里写明降级原因",
          seen[0].notes is not None and "pause" in seen[0].notes.lower(), str(seen[0].notes))


def t_bad_policy() -> None:
    try:
        BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(), max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0), policy="lifo")
    except ValueError as e:
        check("未知 policy 直接拒绝（不许默默当成 fcfs）", True, str(e)[:40])
        return
    check("未知 policy 直接拒绝（不许默默当成 fcfs）", False)


async def main() -> int:
    await t_collect_cap()
    await t_wait_first()
    await t_serial()
    await t_meta()
    await t_ids_monotonic()
    await t_passthrough()
    await t_pause_degraded()
    t_bad_policy()
    print(f"\n共 {TOTAL} 项，PASS {TOTAL - len(FAILS)}，FAIL {len(FAILS)}")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
