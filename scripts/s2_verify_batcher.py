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


async def t_slots() -> None:
    """自由槽位：批内条数 = min(队列现有, 空槽)，没有空槽就不取。"""
    async def take(cap: int, inflight: int, queued: int) -> list[FakeRec]:
        q: asyncio.Queue = asyncio.Queue()
        for r in make_recs(queued):
            q.put_nowait(r)
        b = BarrierBatcher(engine=FakeEngine(), admit_q=q, max_num_seqs=cap,
                           spawn=lambda r, c: asyncio.sleep(0), log=lambda *_: None)
        b._inflight_n = inflight
        return await asyncio.wait_for(b._collect(), timeout=0.5)

    got = await take(cap=5, inflight=0, queued=10)
    check("空槽全空时按上限取（cap5 取 5）", len(got) == 5, f"{len(got)} 条")
    got = await take(cap=5, inflight=3, queued=10)
    check("只剩 2 个槽时只取 2（不许超 max_num_seqs）", len(got) == 2, f"{len(got)} 条")
    got = await take(cap=5, inflight=0, queued=2)
    check("队列不够时取满队列（不等待填充）", len(got) == 2, f"{len(got)} 条")

    # 槽位全占时阻塞
    q: asyncio.Queue = asyncio.Queue()
    for r in make_recs(3):
        q.put_nowait(r)
    b = BarrierBatcher(engine=FakeEngine(), admit_q=q, max_num_seqs=5,
                       spawn=lambda r, c: asyncio.sleep(0), log=lambda *_: None)
    b._inflight_n = 5
    task = asyncio.create_task(b._collect())
    await asyncio.sleep(0.05)
    check("槽位占满时阻塞等槽（不硬塞）", not task.done())
    b._inflight_n = 4
    b._slot_free.set()
    got = await asyncio.wait_for(task, timeout=0.5)
    check("腾出 1 个槽后立刻取 1 条", len(got) == 1, f"{len(got)} 条")


async def t_no_serial() -> None:
    """自由槽位：小批不必等前一批跑完就能提交（否则吞吐被批周期锁死）。"""
    q: asyncio.Queue = asyncio.Queue()
    for r in make_recs(2):          # 先来 2 条 -> 第 1 批
        q.put_nowait(r)
    eng = FakeEngine()
    b = BarrierBatcher(engine=eng, admit_q=q, max_num_seqs=5,
                       spawn=lambda r, c: asyncio.sleep(0.2), log=lambda *_: None)
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.05)
    for r in make_recs(2, prefix="s"):   # 第 1 批还在跑时再来 2 条 -> 第 2 批
        q.put_nowait(r)
    await asyncio.sleep(0.05)
    check("两批同时在飞（没等前一批跑完）", len(eng.calls) == 2, f"{len(eng.calls)} 次：{eng.calls}")
    check("在飞计数 = 两批条数之和", b._inflight_n == 4, str(b._inflight_n))
    await asyncio.sleep(0.35)
    check("批跑完后在飞计数归零", b._inflight_n == 0, str(b._inflight_n))
    check("在飞数从未超过 max_num_seqs", b._inflight_n <= b.max_num_seqs)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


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


async def t_max_wait() -> None:
    """max_wait 定时器：批没满就等，满了或到点就闭批。"""

    def mk(cap: int, wait_ms: float, n_seed: int) -> tuple[Any, asyncio.Queue]:
        q: asyncio.Queue = asyncio.Queue()
        for r in make_recs(n_seed):
            q.put_nowait(r)
        b = BarrierBatcher(engine=FakeEngine(), admit_q=q, max_num_seqs=cap,
                           spawn=lambda r, c: asyncio.sleep(0), max_wait_ms=wait_ms,
                           log=lambda *_: None)
        return b, q

    # 1) 等到期内有新请求 -> 收进同一批；但批没满（3 < 15）就仍要等满窗口，
    #    否则等于 W=0（"队列一空就闭批"正是没有 max_wait 的行为）
    b, q = mk(cap=15, wait_ms=50, n_seed=1)
    t0 = time.perf_counter()
    task = asyncio.create_task(b._collect())
    await asyncio.sleep(0.01)
    for r in make_recs(2, prefix="p"):
        q.put_nowait(r)
    got = await asyncio.wait_for(task, timeout=1.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    check("max_wait 期间到达的请求被收进同一批", len(got) == 3, f"{len(got)} 条")
    check("批未满时等满窗口再闭批（否则等价于 W=0）", 45 <= elapsed_ms <= 200,
          f"{elapsed_ms:.1f} ms（配置 50 ms）")

    # 2) 一直没人来 -> 到点闭批
    b, q = mk(cap=15, wait_ms=50, n_seed=1)
    t0 = time.perf_counter()
    got = await asyncio.wait_for(b._collect(), timeout=1.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    check("一直没人来时按 max_wait 超时闭批", 45 <= elapsed_ms <= 200,
          f"{elapsed_ms:.1f} ms（配置 50 ms）")
    check("超时闭批时批内只有已到的 1 条", len(got) == 1, f"{len(got)} 条")

    # 3) 批已满（空槽用尽）-> 立刻闭批，不等 max_wait
    b, q = mk(cap=2, wait_ms=200, n_seed=3)
    t0 = time.perf_counter()
    got = await asyncio.wait_for(b._collect(), timeout=1.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    check("批满立刻闭批（不等满 max_wait）", len(got) == 2 and elapsed_ms < 50,
          f"{len(got)} 条 / {elapsed_ms:.1f} ms")

    # 4) max_wait=0 -> 有多少拿多少（第 1 步行为，不许被定时器改掉）
    b, q = mk(cap=15, wait_ms=0, n_seed=2)
    t0 = time.perf_counter()
    got = await asyncio.wait_for(b._collect(), timeout=1.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    check("max_wait=0 时不等待（退化为有多少拿多少）", len(got) == 2 and elapsed_ms < 20,
          f"{len(got)} 条 / {elapsed_ms:.1f} ms")

    # 5) 生效值进账本（否则事后无法解释这批为什么这么小）
    b, q = mk(cap=15, wait_ms=37.5, n_seed=1)
    seen: list[Any] = []
    b.on_batch = lambda m: _collect_meta(seen, m)
    await b._submit_barrier(await b._collect())
    check("生效的 max_wait 记进批次账本", seen[0].timing.get("max_wait_ms_cfg") == 37.5,
          str(seen[0].timing.get("max_wait_ms_cfg")))

    # 6) 负值直接拒绝
    try:
        BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(), max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0), max_wait_ms=-1)
    except ValueError:
        check("max_wait 为负直接拒绝", True)
    else:
        check("max_wait 为负直接拒绝", False)


async def t_budget_pack() -> None:
    """token 预算装箱：预算内尽量装、装不下的退回、老化置顶、单条超预算强制单发。"""

    def rec(tokens: int, rid: str) -> FakeRec:
        return FakeRec(request_id=rid, prompt_tokens=tokens)

    def pack(budget: int, items: list[tuple[int, int]], n: int = 3, limit: int = 15):
        b = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(), max_num_seqs=limit,
                           spawn=lambda r, c: asyncio.sleep(0), policy="budget",
                           token_budget=budget, starvation_n=n, log=lambda *_: None)
        cands = [(rec(t, f"r{i}"), s) for i, (t, s) in enumerate(items)]
        chosen, left, info = b._pack(cands, limit)
        return chosen, left, info

    # 1) 预算内尽量装，装不下的退回并记一次跳过
    chosen, left, info = pack(1900, [(1200, 0), (200, 0), (200, 0), (200, 0), (200, 0)])
    check("装箱不超预算（1200+200×3=1800 ≤ 1900）", len(chosen) == 4,
          f"{len(chosen)} 条 / used={info['used_tokens']}")
    check("装不下的退回下一批而不是丢弃", len(left) == 1 and left[0][1] == 1,
          f"退回 {len(left)} 条，跳过计数 {left[0][1] if left else '-'}")
    check("账本记下预算与装箱结果",
          info["token_budget"] == 1900 and info["n_skipped"] == 1, str(info))

    # 2) 遇到装不下的就跳过它、继续装后面的（这才是"装箱"而非"截断"）
    chosen, left, _ = pack(1000, [(400, 0), (900, 0), (400, 0), (200, 0)])
    check("跳过装不下的长请求、继续装后面的短请求", [r.prompt_tokens for r in chosen] == [400, 400, 200],
          f"{[r.prompt_tokens for r in chosen]}")

    # 3) 老化置顶：跳过次数到点的请求排到队首（不是强塞，避免超预算被引擎拆步）
    chosen, left, info = pack(1000, [(700, 0), (900, 2)], n=2)
    check("跳过 N 次的请求置顶（900 抢在 700 前）", chosen[0].prompt_tokens == 900,
          f"首条 {chosen[0].prompt_tokens}")
    check("被挤掉的短请求退回并累加跳过计数", left and left[0][0].prompt_tokens == 700 and left[0][1] == 1,
          str([(r.prompt_tokens, s) for r, s in left]))

    # 4) 单条就超预算：必须单发，否则永久饿死（并记账）
    chosen, left, info = pack(1000, [(2000, 0)])
    check("单条超预算时强制单发（不许无限等待）",
          len(chosen) == 1 and info["n_forced_solo"] == 1, str(info))

    # 5) fcfs 不看预算：同样候选全取
    b = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(), max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0), policy="fcfs",
                       token_budget=1000, log=lambda *_: None)
    cands = [(rec(2000, f"f{i}"), 0) for i in range(3)]
    chosen, left, _ = b._pack(cands, 15)
    check("fcfs 不受 token 预算约束（全取）", len(chosen) == 3 and not left, f"{len(chosen)} 条")

    # 6) 装不下退回的请求，下一批优先被取（否则会被新来的持续插队 = 饿死）
    q: asyncio.Queue = asyncio.Queue()
    for t in (400, 900, 400):
        q.put_nowait(rec(t, f"q{t}"))
    b = BarrierBatcher(engine=FakeEngine(), admit_q=q, max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0), policy="budget",
                       token_budget=1000, log=lambda *_: None)
    first = await b._collect()
    check("第一次装箱：装上 400+400，900 被退回", [r.prompt_tokens for r in first] == [400, 400],
          f"{[r.prompt_tokens for r in first]}")
    check("退回的进了 _pending", len(b._pending) == 1 and b._pending[0][0].prompt_tokens == 900,
          str([(r.prompt_tokens, s) for r, s in b._pending]))
    second = await b._collect()
    check("下一批优先取退回的 900（不会被新请求插队）",
          [r.prompt_tokens for r in second] == [900], f"{[r.prompt_tokens for r in second]}")

    # 7) budget 没给预算直接拒绝
    try:
        BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(), max_num_seqs=15,
                       spawn=lambda r, c: asyncio.sleep(0), policy="budget")
    except ValueError:
        check("policy=budget 缺 token_budget 直接拒绝", True)
    else:
        check("policy=budget 缺 token_budget 直接拒绝", False)

    # 8) 空轮询不许把候选吞掉：limit 小于候选数时，多的退回
    chosen, left, _ = pack(10_000, [(200, 0)] * 5, limit=3)
    check("候选多于空槽时只取空槽数、其余退回", len(chosen) == 3 and len(left) == 2,
          f"取 {len(chosen)} 退 {len(left)}")


async def _collect_meta(sink: list[Any], meta: Any) -> None:
    sink.append(meta)


async def t_batch_target() -> None:
    """S3 攒批：batch_target>1 时必须等够 N 个空槽才发车（ADR 0004 D-18）。

    这条是 S3 的命门：空槽是一个个释放的，不等就只能发 1–3 条，
    token 预算永远咬不住，fcfs 与 budget 就是同一台机器（S2 §4.5）。
    """

    def mk(cap: int, target: int, n_seed: int) -> BarrierBatcher:
        q: asyncio.Queue = asyncio.Queue()
        for r in make_recs(n_seed):
            q.put_nowait(r)
        return BarrierBatcher(engine=FakeEngine(), admit_q=q, max_num_seqs=cap,
                              spawn=lambda r, c: asyncio.sleep(0), batch_target=target,
                              log=lambda *_: None)

    # 1) 默认 1 = S2 行为：空槽全空时取满空槽（不许被攒批悄悄改掉）
    b = mk(cap=5, target=1, n_seed=10)
    got = await asyncio.wait_for(b._collect(), timeout=0.5)
    check("batch_target=1 仍是 S2 行为（cap5 取 5）", len(got) == 5, f"{len(got)} 条")

    # 2) target=8、15 个空槽 -> 只取 8，多出来的留在队列
    b = mk(cap=15, target=8, n_seed=12)
    got = await asyncio.wait_for(b._collect(), timeout=0.5)
    check("batch_target=8 时只取 8 条（不是取满 15）", len(got) == 8, f"{len(got)} 条")
    check("多出来的 4 条留在准入队列（没被吞）", b.admit_q.qsize() == 4,
          f"剩 {b.admit_q.qsize()} 条")

    # 3) 空槽不够时阻塞等槽，不拿小批凑数
    b = mk(cap=15, target=8, n_seed=12)
    b._inflight_n = 10          # free = 5 < 8
    task = asyncio.create_task(b._collect())
    await asyncio.sleep(0.05)
    check("空槽 5 < target 8 时阻塞（不拿 5 条凑一批）", not task.done())
    b._inflight_n = 7           # free = 8
    b._slot_free.set()
    got = await asyncio.wait_for(task, timeout=0.5)
    check("腾到 8 个空槽后一次取 8 条", len(got) == 8, f"{len(got)} 条")

    # 4) target 超过 max_num_seqs 直接拒绝（否则永远等不到，组批器静默死等）
    try:
        mk(cap=5, target=8, n_seed=1)
    except ValueError:
        check("batch_target > max_num_seqs 直接拒绝（否则永久阻塞）", True)
    else:
        check("batch_target > max_num_seqs 直接拒绝（否则永久阻塞）", False)

    # 5) 生效值进账本（否则事后无法解释这批为什么是 8 条）
    b = mk(cap=15, target=8, n_seed=8)
    seen: list[Any] = []
    b.on_batch = lambda m: _collect_meta(seen, m)
    await b._submit_barrier(await b._collect())
    check("生效的 batch_target 记进批次账本", seen[0].timing.get("batch_target_cfg") == 8,
          str(seen[0].timing.get("batch_target_cfg")))

    # 6) 等槽数 = 本批实际装下的条数，不是 target（v1 的缺陷，pilot 1 抓出来的）
    #    同样的 5 个空槽：fcfs 装 8 条 -> 等 8 个槽 -> 阻塞；budget 只装 3 条 -> 立刻发。
    def mk_tok(policy: str, n: int = 8, tokens: int = 650) -> BarrierBatcher:
        q: asyncio.Queue = asyncio.Queue()
        for i in range(n):
            q.put_nowait(FakeRec(request_id=f"{policy}{i}", prompt_tokens=tokens,
                                 enqueued_ns=now_ns()))
        return BarrierBatcher(engine=FakeEngine(), admit_q=q, max_num_seqs=15,
                              spawn=lambda r, c: asyncio.sleep(0), policy=policy,
                              batch_target=8, token_budget=2048, starvation_n=3,
                              log=lambda *_: None)

    bf = mk_tok("fcfs")
    bf._inflight_n = 10          # free = 5
    task = asyncio.create_task(bf._collect())
    await asyncio.sleep(0.05)
    check("fcfs 装 8 条但只有 5 个空槽 -> 继续等槽（不拆批）", not task.done())
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    bb = mk_tok("budget")
    bb._inflight_n = 10          # free = 5，但预算只装 3 条
    got = await asyncio.wait_for(bb._collect(), timeout=0.5)
    check("budget 只装 3 条 -> 等 3 个槽就发，不为 8 个槽白等",
          len(got) == 3, f"{len(got)} 条")


async def t_budget_decoupled() -> None:
    """S3：预算从引擎闸门解耦到组批器（ADR 0004 D-19）。

    解耦前 budget 的预算恒等于引擎 max_num_batched_tokens（16,384），
    所以它永远咬不住；解耦后才能"引擎仍 16,384、组批器按 2,048 装箱"，
    既不破 G2 的单 step 边界，也不新开实验组。
    """

    def mk(policy: str, budget: int, n: int = 4, tokens: int = 650, limit: int = 8):
        b = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(),
                           max_num_seqs=15, spawn=lambda r, c: asyncio.sleep(0),
                           policy=policy, token_budget=budget, log=lambda *_: None)
        cands = [(FakeRec(request_id=f"{policy}{i}", prompt_tokens=tokens), 0)
                 for i in range(n)]
        return b._pack(cands, limit)

    chosen_b, left_b, info = mk("budget", 2048)
    check("budget=2048 装 3 条 ×650=1950，第 4 条退回",
          len(chosen_b) == 3 and info["used_tokens"] == 1950,
          f"{len(chosen_b)} 条 used={info['used_tokens']}")
    check("退回的那条累加跳过计数", len(left_b) == 1 and left_b[0][1] == 1,
          str([(r.prompt_tokens, s) for r, s in left_b]))
    chosen_f, left_f, _ = mk("fcfs", 2048)
    check("同样候选 fcfs 取满 4 条（预算对它不生效）",
          len(chosen_f) == 4 and not left_f, f"{len(chosen_f)} 条")
    check("同一批候选上两版批大小不同（S3 要的分离就来自这里）",
          len(chosen_b) != len(chosen_f),
          f"budget {len(chosen_b)} vs fcfs {len(chosen_f)}")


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


async def t_hot_limit() -> None:
    """S4：运行中改并发上限（`f-conc` 走这条路）。

    这个入口最危险的失败不是"改错了值"，而是**改成一个不报错、不超时、
    就是不干活的状态**：新上限 < batch_target 时空槽数永远到不了 N，
    组批器永久阻塞。构造期有断言挡它，热改会把那道保护绕过去，所以必须单独测。
    """
    def mk(cap: int, bt: int) -> BarrierBatcher:
        return BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(),
                              max_num_seqs=cap, spawn=lambda r, c: asyncio.sleep(0),
                              batch_target=bt, log=lambda *_: None)

    b = mk(15, 8)
    r = b.set_max_num_seqs(8)
    check("热降上限生效（15→8）", b.max_num_seqs == 8 and r["old"] == 15 and r["new"] == 8)
    check("降到等于 batch_target 时标出会退化为串行批",
          r["degraded_to_serial"] is True,
          "等全部 8 个槽空才发车，不是普通的并发上限")

    try:
        b.set_max_num_seqs(6)
        check("降到 batch_target 以下被拒（否则组批器永久死等）", False)
    except ValueError as e:
        check("降到 batch_target 以下被拒（否则组批器永久死等）", True, str(e)[:60])
    check("被拒后上限没被改动（不许改一半）", b.max_num_seqs == 8)

    try:
        b.set_max_num_seqs(0)
        check("上限 0 被拒", False)
    except ValueError as e:
        check("上限 0 被拒", True, str(e)[:40])

    # S5：token_budget 在 fcfs 臂上必须可证明为 no-op，在 budget 臂上必须被拒
    # （ADR 0006 D-34；conf/s5.yaml::unrelated_change.guard）
    bf = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(), max_num_seqs=15,
                        spawn=lambda r, c: asyncio.sleep(0), batch_target=8,
                        token_budget=16384, log=lambda *_: None)
    rf = bf.set_token_budget(1536)
    check("fcfs 臂热改 token_budget：值变了、且标 noop",
          bf.token_budget == 1536 and rf["noop"] is True and rf["old"] == 16384,
          f"old={rf['old']} new={rf['new']} read_by={rf['read_by_policy']}")

    qq: asyncio.Queue = asyncio.Queue()
    for rec in make_recs(6):
        qq.put_nowait(rec)
    bfc = BarrierBatcher(engine=FakeEngine(), admit_q=qq, max_num_seqs=15,
                         spawn=lambda r, c: asyncio.sleep(0), batch_target=1,
                         token_budget=2048, log=lambda *_: None)
    before = [rec.request_id for rec in await asyncio.wait_for(bfc._collect(), 0.5)]
    bfc.set_token_budget(512)
    qq2: asyncio.Queue = asyncio.Queue()
    for rec in make_recs(6):
        qq2.put_nowait(rec)
    bfc.admit_q = qq2
    after = [rec.request_id for rec in await asyncio.wait_for(bfc._collect(), 0.5)]
    check("改 token_budget 后 fcfs 取批结果逐条不变（no-op 是可验证的）",
          before == after, f"{len(before)} 条 → {len(after)} 条")

    bb = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(), max_num_seqs=15,
                        spawn=lambda r, c: asyncio.sleep(0), batch_target=1,
                        policy="budget", token_budget=2048, log=lambda *_: None)
    try:
        bb.set_token_budget(512)
        check("budget 臂热改 token_budget 被拒（对它是真参数）", False)
    except ValueError as e:
        check("budget 臂热改 token_budget 被拒（对它是真参数）", True, str(e)[:50])
    check("被拒后 budget 臂的预算没被改动（不许改一半）", bb.token_budget == 2048)

    # S6：长请求隔离（ADR 0007 §6）。三件事各自都能坏，且都是安静地坏。
    bi = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(),
                        max_num_seqs=15, spawn=lambda r, c: asyncio.sleep(0),
                        batch_target=1, log=lambda *_: None)
    r = bi.set_isolate_long(True, 3)
    check("开启隔离：开关与长侧上限都生效",
          bi.isolate_long_on is True and bi.long_max_num_seqs == 3 and r["new"] is True,
          f"long_max={r['new_long_max_num_seqs']}")

    try:
        bi.set_isolate_long(True, 99)
        check("长侧上限超过总并发上限被拒", False)
    except ValueError as e:
        check("长侧上限超过总并发上限被拒", True, str(e)[:60])
    check("被拒后没有改一半（仍是 3）", bi.long_max_num_seqs == 3)

    # 交替取源：上一批 long 之后必须优先 short，否则短请求会被长请求按住
    bi._last_was_long = True
    bi.admit_q_long.put_nowait(make_recs(1)[0])
    bi.admit_q.put_nowait(make_recs(1)[0])
    q_sel, pend_sel, is_long = bi._pick_source()
    check("交替取源：上一批是 long，这一批优先 short",
          is_long is False and q_sel is bi.admit_q)

    bi._last_was_long = False
    q_sel, pend_sel, is_long = bi._pick_source()
    check("交替取源：该长侧时取长队列", is_long is True and q_sel is bi.admit_q_long)

    bi._inflight_long = 3
    q_sel, _, is_long = bi._pick_source()
    check("长侧在飞达到上限时让位给短请求", is_long is False,
          "隔离的意义就是短请求不再排在长 prefill 后面")
    bi._inflight_long = 0

    # 两侧都空时必须选短队列：选长侧会把主循环睡死，短请求到了也没人取
    # （a-len-p 第一次跑就是这样卡住的：140 成功 / 90 rejected / 70 still_queued）
    empty = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(),
                           max_num_seqs=15, spawn=lambda r, c: asyncio.sleep(0),
                           batch_target=1, log=lambda *_: None)
    empty.set_isolate_long(True, 3)
    q_sel, _, is_long = empty._pick_source()
    check("两侧都空时选短队列（不许睡死在长侧）", is_long is False and q_sel is empty.admit_q)

    # 关闭时积压并回主队列（不能丢）。注意前面几步已经往两个队列里各塞过记录，
    # 所以这里按实际条数算，不写死 +1（第一次就是写死了才红）。
    bi.admit_q_long.put_nowait(make_recs(1)[0])
    before_q, n_long = bi.admit_q.qsize(), bi.admit_q_long.qsize()
    bi.set_isolate_long(False)
    check("关闭隔离：长队列积压并回主队列且不丢",
          n_long > 0 and bi.admit_q.qsize() == before_q + n_long
          and bi.admit_q_long.empty() and bi.isolate_long_on is False,
          f"主队列 {before_q}+{n_long} → {bi.admit_q.qsize()}")

    # 收紧之后，空槽数要按新上限算（在飞 10 条时已无空槽）
    b._inflight_n = 10
    check("收紧后空槽按新上限算（在飞 10 > 上限 8 → 0 槽）", b.free_slots() == 0,
          f"free_slots={b.free_slots()}")

    # 放宽之后必须唤醒等待者，否则新空槽白给
    b._slot_free.clear()
    b._inflight_n = 0
    r = b.set_max_num_seqs(15)
    check("放宽上限后唤醒等槽的组批器", b._slot_free.is_set() and r["new"] == 15)

    # 收紧后的实际取批条数也要跟着变
    q: asyncio.Queue = asyncio.Queue()
    for rec in make_recs(20):
        q.put_nowait(rec)
    b2 = BarrierBatcher(engine=FakeEngine(), admit_q=q, max_num_seqs=15,
                        spawn=lambda rec, c: asyncio.sleep(0), batch_target=1,
                        log=lambda *_: None)
    b2.set_max_num_seqs(8)
    got = await asyncio.wait_for(b2._collect(), timeout=0.5)
    check("收紧后 _collect 只取新上限那么多（8 条，不是 15）", len(got) == 8,
          f"{len(got)} 条")


async def t_isolate_slot_starvation() -> None:
    """**一侧等槽时另一侧仍能发车**（S6 那条结论的回归用例）。

    S6 实测（a-len-p3）：隔离把短 prefill 从 393 修到 255（生效），
    却把短排队从 445 推到 1919（反噬）。根因不是"隔离错了"，是
    `_collect` 里 `while free_slots() < need: await _slot_free.wait()` 占住整个主循环，
    单循环设计下一侧等槽会饿死另一侧。

    这个用例盯三件事，缺一件修法就不成立：
      1. 空槽不够但**另一侧有活** → 截断发车，不阻塞；
      2. 被截断的请求**退回队首且保序**（否则会被新流量持续插队，另一种饿死）；
      3. 隔离**关闭**时行为与修复前逐位相同（仍然老实等够 need 个槽）——
         34 份历史 run 与 G2 的边界证据都建立在这个行为上。
    """

    def mk(n: int, prefix: str) -> list[FakeRec]:
        return make_recs(n, prefix=prefix)

    async def build(inflight: int, free_target: int) -> BarrierBatcher:
        """铺一个"短侧有 3 条在等、长侧有 2 条在等、只剩 free_target 个空槽"的局面。"""
        b = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(),
                           max_num_seqs=4, spawn=lambda r, c: asyncio.sleep(0),
                           batch_target=2, log=lambda *_: None)
        b.set_isolate_long(True, 2)
        for r in mk(3, "S"):
            b.admit_q.put_nowait(r)
        for r in mk(2, "L"):
            b.admit_q_long.put_nowait(r)
        b._inflight_n = 4 - free_target
        b._last_was_long = False          # 让 _pick_source 选长侧
        return b

    # ---- 1) 只剩 1 个空槽、长侧要 2 个、短侧有活 → 必须截断发车，不许阻塞
    b = await build(inflight=3, free_target=1)
    got = await asyncio.wait_for(
        b._collect(b.admit_q_long, b._pending_long, True), timeout=0.5)
    check("一侧等槽时另一侧仍能发车（长侧截断为 1 条，不占住循环）",
          len(got) == 1 and got[0].request_id == "L0", f"发出 {[r.request_id for r in got]}")
    check("截断的余下退回 pending 队首且保序",
          [r.request_id for r, _ in b._pending_long] == ["L1"],
          f"pending_long={[r.request_id for r, _ in b._pending_long]}")
    check("截断事实进账本（timing 里能查到为什么这批变小）",
          b._last_pack.get("truncated_to_free_slots") == 1
          and b._last_pack.get("truncated_back_to_pending") == 1,
          str({k: v for k, v in b._last_pack.items() if k.startswith("truncated")}))

    # ---- 2) 短侧接着也能发车（这就是"没被饿死"）
    got_s = await asyncio.wait_for(b._collect(b.admit_q, b._pending, False), timeout=0.5)
    check("轮到另一侧时它也能发车（短侧拿到批）",
          len(got_s) >= 1 and got_s[0].request_id == "S0",
          f"短侧发出 {[r.request_id for r in got_s]}")

    # ---- 3) 空槽为 0 时仍然要等（没槽可发时截断无意义，不许空转出 0 条批）
    b0 = await build(inflight=4, free_target=0)
    t0 = asyncio.create_task(b0._collect(b0.admit_q_long, b0._pending_long, True))
    await asyncio.sleep(0.05)
    check("空槽为 0 时不发空批（继续等，不空转）", not t0.done())
    b0._inflight_n = 3
    b0._slot_free.set()
    got0 = await asyncio.wait_for(t0, timeout=0.5)
    check("槽一腾出来就发车", len(got0) == 1, f"{[r.request_id for r in got0]}")

    # ---- 4) 隔离关闭：行为与修复前一致 —— 仍然等够 need 个槽，不截断。
    # 这一条是"零回归"的保证，不是可选项。
    b2 = BarrierBatcher(engine=FakeEngine(), admit_q=asyncio.Queue(),
                        max_num_seqs=4, spawn=lambda r, c: asyncio.sleep(0),
                        batch_target=2, log=lambda *_: None)
    for r in mk(2, "S"):
        b2.admit_q.put_nowait(r)
    b2._inflight_n = 3                     # 只剩 1 槽，但 need=2
    t2 = asyncio.create_task(b2._collect(b2.admit_q, b2._pending, False))
    await asyncio.sleep(0.05)
    check("隔离关闭时**不截断**（仍然等够 batch_target 个槽，行为与修复前一致）",
          not t2.done(), "截断只在另一侧有活时才触发")
    b2._inflight_n = 2                     # 腾到 2 个槽
    b2._slot_free.set()
    got2 = await asyncio.wait_for(t2, timeout=0.5)
    check("隔离关闭时等够槽后按 batch_target 整批发出", len(got2) == 2,
          f"{[r.request_id for r in got2]}")

    # ---- 5) 不丢请求：截断前后总条数守恒
    b3 = await build(inflight=3, free_target=1)
    before = (b3.admit_q.qsize() + b3.admit_q_long.qsize() + len(b3._pending)
              + len(b3._pending_long))
    k = await asyncio.wait_for(b3._collect(b3.admit_q_long, b3._pending_long, True),
                               timeout=0.5)
    after = (b3.admit_q.qsize() + b3.admit_q_long.qsize() + len(b3._pending)
             + len(b3._pending_long) + len(k))
    check("截断不丢请求（发出 + 留下 == 原有）", before == after,
          f"{before} → {after}")

    # ---- 6) 空槽够时不许截断（截断是例外路径，不许变成常态）
    b4 = await build(inflight=1, free_target=3)
    got4 = await asyncio.wait_for(b4._collect(b4.admit_q_long, b4._pending_long, True),
                                  timeout=0.5)
    check("空槽够时按 target 整批发（不触发截断）",
          len(got4) == 2 and "truncated_to_free_slots" not in b4._last_pack,
          f"{len(got4)} 条")


async def main() -> int:
    await t_collect_cap()
    await t_wait_first()
    await t_slots()
    await t_no_serial()
    await t_meta()
    await t_max_wait()
    await t_budget_pack()
    await t_batch_target()
    await t_budget_decoupled()
    await t_ids_monotonic()
    await t_passthrough()
    await t_pause_degraded()
    await t_hot_limit()
    t_bad_policy()
    await t_isolate_slot_starvation()
    print(f"\n共 {TOTAL} 项，PASS {TOTAL - len(FAILS)}，FAIL {len(FAILS)}")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
