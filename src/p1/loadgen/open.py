"""正式 open-loop 负载器（S1 第 3 步）。

和 S0 的 `minimal.py` 的区别，都是为了 G1 那三条：
    ① 同 seed 重放序列 hash 一致
    ② client_lag P99 < 5 ms
    ③ 一条命令起停

设计上的四个硬选择：

1) **计划先整体生成，再执行。** 到达时刻与 prompt 选择全部在发第一个请求之前
   用 `random.Random(seed)` 抽完，执行期只是"照单发"。这样即使某次运行中途有
   请求被拒、超时、或负载器自己在飞上限打满，**序列本身不受影响** ——
   否则同 seed 两次跑出来的 hash 会因为运行时状况不同而不一致，hash 校验就失去意义。

2) **发车不看上一条的脸色。** 每条请求独立 task，绝不 await 前一条返回
   （AGENT.md C 红线：串行发送跑到达率实验）。在飞上限打满时记 `client_overflow`
   并继续按计划推进，不阻塞、不丢序号。

3) **sleep 到点前 10 ms 收手，剩下自旋。** 纯 `asyncio.sleep` 在空闲事件循环里
   会晚醒最多约 7 ms（S1 实测 0.5 rps × 60 s：p99 7.33 ms），正好会顶到 G1 的
   5 ms 线；而自旋窗口只要小于过冲量就毫无作用（1 ms 那组 p99 仍是 4.02 ms）。
   10 ms 窗口把残余压到 74 µs。代价是每次到达前占用单核 10 ms（3.5 rps 下 3.5%），
   且自旋发生在目标时刻之前，不推迟后续到达。**它可关**（`spin_us=0`），
   验收里跑了四种配置做对照。

4) **长短两类由 token 数定义，不由字符数。** prompt 池在构建时用服务端同一个
   tokenizer 实测每条的真实 token 数并记录下来，发送时不再 encode
   （红线：高到达率窗口把 CPU tokenize 混进来会把 CPU 瓶颈当 GPU 排队）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import httpx

NS_PER_S = 1_000_000_000


def now_ns() -> int:
    return time.perf_counter_ns()


# ============================================================================
# prompt 池
# ============================================================================

# 句子池：拼到目标 token 数用。内容无意义，但要求**每次构建完全相同**，
# 否则同 seed 的序列 hash 不可复现。
_SENTENCES = [
    "推理服务的首字延迟由排队、预填充与解码三段构成。",
    "批处理调度器决定每个批次能装多少条请求，这直接影响吞吐与尾延迟。",
    "当到达率超过服务容量时，请求会在准入队列里累积。",
    "测量排队时间必须使用单调时钟，且不能与墙上时钟混算。",
    "预填充阶段的计算量随输入长度线性增长。",
    "解码阶段每步只产生一个 token，但需要反复读整个 KV 缓存。",
    "批内最长请求会拖住整批的完成时刻，这叫尾效应。",
    "关闭前缀缓存后，相同的 prompt 不会跳过预填充。",
    "KV 缓存容量决定了单批能容纳多少 token。",
    "把 token 预算当成物理约束的替代品，会让转折点无法归因。",
    "观察窗内的对比必须来自同一批请求，否则前后不可比。",
    "撤销一个处置动作，要能回到执行前的配置版本。",
]


@dataclass(frozen=True)
class PromptSpec:
    prompt_id: str
    prompt_class: str          # short / long
    target_tokens: int
    text: str
    tokens: int                # 用服务端同一 tokenizer 实测

    def to_json(self) -> dict[str, Any]:
        return {
            "prompt_id": self.prompt_id,
            "prompt_class": self.prompt_class,
            "target_tokens": self.target_tokens,
            "tokens": self.tokens,
        }


@dataclass
class PromptPool:
    """按 token 长度分档的 prompt 集合，全部预先 tokenize。"""

    short: list[PromptSpec]
    long: list[PromptSpec]
    tokenizer_id: str

    @property
    def all(self) -> list[PromptSpec]:
        return [*self.short, *self.long]

    def by_id(self, pid: str) -> PromptSpec:
        for p in self.all:
            if p.prompt_id == pid:
                return p
        raise KeyError(pid)

    @classmethod
    def build(
        cls,
        tokenizer: Any,
        *,
        tokenizer_id: str = "",
        short_targets: Sequence[int] = (200,),
        long_targets: Sequence[int] = (1000, 1100, 1200),
    ) -> "PromptPool":
        def make(pid: str, pclass: str, target: int) -> PromptSpec:
            text = _text_near(tokenizer, target)
            n = len(tokenizer.encode(text))
            # 目标只是"档位"，实际 token 数才是口径；偏差 >5% 说明拼句逻辑坏了
            if abs(n - target) / target > 0.05:
                raise RuntimeError(
                    f"{pid}: 目标 {target} token，实际 {n}，偏差过大——拼句逻辑有问题")
            return PromptSpec(pid, pclass, target, text, n)

        short = [make(f"s{i}-{t}", "short", t) for i, t in enumerate(short_targets)]
        long_ = [make(f"l{i}-{t}", "long", t) for i, t in enumerate(long_targets)]
        return cls(short=short, long=long_, tokenizer_id=tokenizer_id)

    def to_json(self) -> dict[str, Any]:
        return {
            "tokenizer": self.tokenizer_id,
            "short": [p.to_json() for p in self.short],
            "long": [p.to_json() for p in self.long],
        }


def _text_near(tokenizer: Any, target_tokens: int) -> str:
    """用整句累加逼近目标 token 数。确定性：同 tokenizer + 同 target → 同文本。

    不按字符裁剪：裁到一半的句子会让 token 边界与整句不同，后续想复核
    "这条 prompt 到底多少 token" 就得多算一遍。
    每加一句就重新 encode：句子粒度下最多几十次，池子构建总耗时仍在百毫秒级，
    比"每 4 句算一次"的省时更值得换来确定性——后者在临界点上会多拼一句。
    """
    parts: list[str] = []
    n = 0
    while n < target_tokens:
        parts.append(_SENTENCES[len(parts) % len(_SENTENCES)])
        n = len(tokenizer.encode("".join(parts)))
        if len(parts) > 200:  # 防御：tokenizer 异常时不要死循环
            raise RuntimeError("拼句 200 次仍未到目标 token 数，检查 tokenizer")
    return "".join(parts)


# ============================================================================
# 计划
# ============================================================================


@dataclass(frozen=True)
class PlannedRequest:
    seq: int
    offset_ns: int             # 相对 t0 的计划到达偏移
    prompt_id: str
    prompt_class: str
    prompt_tokens: int
    max_tokens: int


@dataclass(frozen=True)
class Phase:
    """一个负载相位（S4）。`start_s` 之后按本相位的 rate / mix 抽样。

    存在的理由是"中途切换"这一类故障：run 前段正常、后段坏掉，
    才能把"故障发生时刻"变成一个有意义的基准（ADR 0005 D-24）。
    整段异常没有这个时刻，MTTD 就只能量到规则引擎自己跑得多快。

    **相位是中性概念**：负载器只知道"第 45 秒起换一批参数"，
    不知道这次换参数是不是一次故障注入（B.12 标签隔离）。
    """
    start_s: float
    rate: float
    prompt_mix: str

    def to_json(self) -> dict[str, Any]:
        return {"start_s": self.start_s, "arrival_rate_rps": self.rate,
                "prompt_mix": self.prompt_mix}


@dataclass
class Plan:
    seed: int
    rate: float
    duration_s: float
    prompt_mix: str
    items: list[PlannedRequest]
    pool_json: dict[str, Any] = field(default_factory=dict)
    phases: list[Phase] = field(default_factory=list)

    # ---------------------------------------------------------------- 指纹
    def canonical(self) -> str:
        """序列的规范文本。

        只含"计划本身"：序号、到达偏移、prompt 身份与其 token 数、输出上限。
        不含运行时的任何东西（在飞上限、超时、成功与否），
        否则同 seed 两次跑出的 hash 会因为运行时状况不同而不一致。

        **相位不进指纹**：相位的作用是改变后续抽样的 rate 与 mix，其结果已经
        逐条体现在 items 里（prompt_id 与 offset_ns）。把相位再写一遍等于
        同一个事实记两处，改一处忘另一处就会对不上（B.8 的同一条理由）。
        """
        lines = [
            f"{it.seq}|{it.offset_ns}|{it.prompt_id}|{it.prompt_tokens}|{it.max_tokens}"
            for it in self.items
        ]
        return "\n".join(lines)

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical().encode("utf-8")).hexdigest()

    def to_json(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "rate_rps": self.rate,
            "duration_s": self.duration_s,
            "prompt_mix": self.prompt_mix,
            "phases": [p.to_json() for p in self.phases],
            "n_items": len(self.items),
            "plan_sha256": self.sha256(),
            "pool": self.pool_json,
            "items_head": [
                {"seq": it.seq, "offset_ns": it.offset_ns, "prompt_id": it.prompt_id,
                 "prompt_tokens": it.prompt_tokens}
                for it in self.items[:5]
            ],
        }


def build_plan(
    *,
    seed: int,
    rate: float,
    duration_s: float,
    pool: PromptPool,
    prompt_mix: str = "short",
    max_tokens: int = 64,
    long_ratio: float = 0.5,
    phases: Sequence[Phase] | None = None,
) -> Plan:
    """生成整段到达序列。

    抽样顺序固定：每条先抽 prompt（决定长短），再抽到达间隔。
    全部用同一个 `Random(seed)`，且**不消费任何运行时信息**——
    这是"同 seed 序列 hash 一致"的唯一保证方式。

    `phases` 为 None 时退化成单相位（= 本文件在 S3 及之前的行为，逐位不变）。
    多相位时每个间隔用**当前相位**的 rate 抽样、每条 prompt 用当前相位的 mix 抽，
    于是"第 45 秒起换参数"这件事被完整地编码进了 items 序列里。
    """
    if rate <= 0:
        raise ValueError("rate 必须 > 0")
    if prompt_mix not in ("short", "mixed", "long"):
        raise ValueError(f"prompt_mix 只能是 short/mixed/long，收到 {prompt_mix!r}")

    if phases is None:
        phases = [Phase(start_s=0.0, rate=rate, prompt_mix=prompt_mix)]
    else:
        phases = list(phases)
        _validate_phases(phases, duration_s)

    rng = random.Random(seed)
    end_ns = int(duration_s * NS_PER_S)
    items: list[PlannedRequest] = []

    def pick(mix: str) -> PromptSpec:
        if mix == "short":
            return pool.short[rng.randrange(len(pool.short))]
        if mix == "long":
            return pool.long[rng.randrange(len(pool.long))]
        if rng.random() < long_ratio:
            return pool.long[rng.randrange(len(pool.long))]
        return pool.short[rng.randrange(len(pool.short))]

    offset = 0
    seq = 0
    pi = 0
    while offset < end_ns:
        # 相位边界按 offset 推进；offset 单调递增，所以只需一个游标
        while pi + 1 < len(phases) and offset >= int(phases[pi + 1].start_s * NS_PER_S):
            pi += 1
        ph = phases[pi]
        p = pick(ph.prompt_mix)
        items.append(PlannedRequest(
            seq=seq, offset_ns=offset, prompt_id=p.prompt_id,
            prompt_class=p.prompt_class, prompt_tokens=p.tokens, max_tokens=max_tokens,
        ))
        seq += 1
        # 泊松：间隔 Exp(rate)。首条固定在 0，不是"先抽间隔再判窗口"
        # （S0 的 bug：短窗口里一条都发不出去）
        offset += int(rng.expovariate(ph.rate) * NS_PER_S)

    return Plan(seed=seed, rate=rate, duration_s=duration_s, prompt_mix=prompt_mix,
                items=items, pool_json=pool.to_json(), phases=list(phases))


def _validate_phases(phases: Sequence[Phase], duration_s: float) -> None:
    """相位表的硬约束。错在这里比错在跑完 90 s 之后便宜得多。"""
    if not phases:
        raise ValueError("phases 不能为空；单相位请直接不传 phases")
    if abs(phases[0].start_s) > 1e-9:
        raise ValueError(f"相位 0 必须从 0 s 开始，收到 {phases[0].start_s}")
    prev = -1.0
    for i, ph in enumerate(phases):
        if ph.start_s <= prev:
            raise ValueError(f"phases 必须按 start_s 严格递增：第 {i} 项 {ph.start_s}")
        if ph.rate <= 0:
            raise ValueError(f"phase[{i}].rate 必须 > 0，收到 {ph.rate}")
        if ph.prompt_mix not in ("short", "mixed", "long"):
            raise ValueError(f"phase[{i}].prompt_mix 非法：{ph.prompt_mix!r}")
        if ph.start_s >= duration_s:
            raise ValueError(
                f"phase[{i}].start_s={ph.start_s} 不在 (0, {duration_s}) 内——"
                f"这个相位一条请求都收不到")
        prev = ph.start_s


# ============================================================================
# 执行
# ============================================================================


@dataclass
class ReqResult:
    """一条请求的完整观测。字段刚好够直接喂 `writer.request_row`。"""

    request_id: str
    seq: int
    prompt_id: str
    prompt_class: str
    prompt_tokens: int
    max_tokens: int
    planned_ns: int
    sent_ns: int | None = None
    first_delta_ns: int | None = None
    done_ns: int | None = None
    http_status: int | None = None
    status: str = "pending"        # success/error/rejected/timeout/still_queued/client_overflow
    error: str | None = None
    done: dict[str, Any] | None = None

    def client_lag_ms(self) -> float | None:
        if self.sent_ns is None:
            return None
        return round((self.sent_ns - self.planned_ns) / 1e6, 3)


def request_id_for(run_id: str, item: PlannedRequest) -> str:
    # 长度可控、可读、可回查：run_id 已含 seed 与档位信息
    return f"{run_id}-{item.seq:05d}"


class OpenLoop:
    def __init__(
        self,
        base_url: str,
        plan: Plan,
        pool: PromptPool,
        *,
        run_id: str,
        max_in_flight: int = 128,
        timeout_s: float = 120.0,
        spin_us: int = 10_000,
        drain_s: float = 30.0,
        t0_ns: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.plan = plan
        self.pool = pool
        self.run_id = run_id
        self.max_in_flight = max_in_flight
        self.timeout_s = timeout_s
        self.spin_us = spin_us
        self.drain_s = drain_s
        # t0 允许由调用方先定好再传进来：稳态窗口的起点要落库，而落库发生在跑之前
        self.t0_ns = t0_ns or 0
        self.results: list[ReqResult] = []
        self._inflight = 0

    # ---------------------------------------------------------------- 等待
    async def _wait_until(self, target_ns: int) -> None:
        """睡到 target 前 spin_us，然后自旋到点。

        S1 定 10 ms（`scripts/s1_lag_probe.py`），S2 起改 20 ms（ADR 0003）。

        为什么自旋窗口是 10 ms 而不是 1 ms（S1 实测，`scripts/s1_lag_probe.py`）：
        0.5 rps × 60 s、n=34 的四组对比——
            spin_us=0      p95 4.09  p99 7.33  max 7.33 ms
            spin_us=1000   p95 3.62  p99 4.02  max 4.02 ms
            spin_us=5000   p95 0.68  p99 2.34  max 2.34 ms
            spin_us=10000  p95 0.067 p99 0.074 max 0.074 ms
        也就是说 `asyncio.sleep` 在空闲事件循环里会晚醒最多约 7 ms；
        自旋窗口小于过冲量时，醒了就已经迟到，spin 一点用都没有（1 ms 那组就是）。
        10 ms 覆盖住观测到的最大过冲，残余只剩"spin 退出到打 sent_ns"的几十微秒。

        代价：每次到达前占用事件循环最多 spin_us。10 ms @ 3.5 rps = 3.5% 占空；
        且自旋发生在**目标时刻之前**，不会推迟下一条到达（offset 单调递增）。
        """
        spin_ns = self.spin_us * 1000
        while True:
            d = target_ns - now_ns()
            if d <= 0:
                return
            if d > spin_ns:
                await asyncio.sleep((d - spin_ns) / NS_PER_S)
            else:
                while now_ns() < target_ns:
                    pass
                return

    # ---------------------------------------------------------------- 主循环
    async def run(self) -> list[ReqResult]:
        limits = httpx.Limits(max_connections=None, max_keepalive_connections=0)
        async with httpx.AsyncClient(limits=limits, timeout=self.timeout_s) as client:
            if not self.t0_ns:
                self.t0_ns = now_ns()
            tasks: list[asyncio.Task] = []
            for item in self.plan.items:
                await self._wait_until(self.t0_ns + item.offset_ns)
                res = ReqResult(
                    request_id=request_id_for(self.run_id, item),
                    seq=item.seq,
                    prompt_id=item.prompt_id,
                    prompt_class=item.prompt_class,
                    prompt_tokens=item.prompt_tokens,
                    max_tokens=item.max_tokens,
                    planned_ns=self.t0_ns + item.offset_ns,
                )
                self.results.append(res)
                if self._inflight >= self.max_in_flight:
                    # 负载器自己装不下：记下来但不冒充"服务端拒收"，也不进分母
                    res.status = "client_overflow"
                    res.error = f"in-flight 上限 {self.max_in_flight} 已达"
                    continue
                self._inflight += 1
                # sent_ns 必须在这里记（决定发车的时刻），不能等 _one 被调度到。
                # 2026-12-09 实测：写在协程内部时，它测的是"任务被事件循环调起"的延迟，
                # 而不是"发车晚了多少"。组批服务下事件循环积压更多，这个差值涨到
                # 9.8 ms（四个 run 的尾部还逐条重合，看着像确定性故障），
                # 一度把 client_lag P99 顶到 5.347 ms 越过 G1-2 的 5 ms 线。
                # 加宽自旋窗治不了这个——它只会让积压更久（实测 p99 反而 15.9 ms）。
                res.sent_ns = now_ns()
                tasks.append(asyncio.create_task(self._one(client, item, res)))

            if tasks:
                deadline = self.t0_ns + int((self.plan.duration_s + self.drain_s) * NS_PER_S)
                done, pending = await asyncio.wait(
                    tasks, timeout=max(0.0, (deadline - now_ns()) / NS_PER_S))
                for t in pending:
                    # 请求可能还在服务端跑：记 still_queued，不记 timeout
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
        return self.results

    async def _one(self, client: httpx.AsyncClient, item: PlannedRequest,
                   res: ReqResult) -> None:
        body = {
            "prompt": self.pool.by_id(item.prompt_id).text,
            "max_tokens": item.max_tokens,
            "request_id": res.request_id,
        }
        try:
            if res.sent_ns is None:
                # 兜底：正常路径由 run() 在 create_task 之前写好
                res.sent_ns = now_ns()
            async with client.stream("POST", f"{self.base_url}/generate", json=body) as r:
                res.http_status = r.status_code
                if r.status_code != 200:
                    res.status = "rejected"
                    res.error = (await r.aread()).decode("utf-8", "ignore")[:200]
                    return
                async for line in r.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    ev = json.loads(line[6:])
                    kind = ev.get("type")
                    if kind == "delta":
                        if res.first_delta_ns is None:
                            res.first_delta_ns = now_ns()
                    elif kind == "error":
                        res.status = "error"
                        res.error = str(ev.get("message"))[:300]
                    elif kind == "done":
                        res.done_ns = now_ns()
                        res.done = ev
                        if ev.get("error"):
                            res.status = "error"
                            res.error = str(ev["error"])[:300]
                        else:
                            res.status = "success"
                        return
            if res.done_ns is None:
                res.status = "error"
                res.error = "流结束但没收到 done"
        except (httpx.TimeoutException, asyncio.TimeoutError):
            res.status = "timeout"
            res.error = f"超时 > {self.timeout_s}s"
        except asyncio.CancelledError:
            res.status = "still_queued"
            res.error = "运行窗结束仍在飞"
            raise
        except Exception as e:  # noqa: BLE001
            res.status = "error"
            res.error = f"{type(e).__name__}: {e}"[:300]
        finally:
            self._inflight -= 1

    # ---------------------------------------------------------------- 汇总
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.results:
            out[r.status] = out.get(r.status, 0) + 1
        return out

    def dump(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as f:
            for r in self.results:
                f.write(json.dumps(
                    {**r.__dict__, "client_lag_ms": r.client_lag_ms()},
                    ensure_ascii=False) + "\n")
        return p


# ============================================================================
# tokenizer / 便捷入口
# ============================================================================


def load_tokenizer(model_path: str) -> Any:
    """只读 tokenizer，不碰 GPU（负载器不该占显存，也不该初始化推理栈）。"""
    from transformers import AutoTokenizer  # noqa: PLC0415

    return AutoTokenizer.from_pretrained(model_path, trust_remote_code=False)


def percentile(values: Iterable[float], q: float) -> float | None:
    """分位数。实现只有一处（p1.metrics.timing.pct），这里只是转发。"""
    from p1.metrics import timing  # noqa: PLC0415

    return timing.pct(list(values), q)


async def warmup(base_url: str, pool: PromptPool, *, n: int = 1,
                 max_tokens: int = 8) -> list[dict[str, Any]]:
    """首请求有 10–70 ms 一次性开销（ADR 0001 D-10），每 run 开头必须剔除。

    **必须并发发**（S2 收尾修正）：原实现是 `for` 循环里一条一条 `await` 到 `done`，
    于是 n=15 变成 15 次 batch=1，只暖了 batch=1 的路径——与"warmup 填满一批"的
    决定正好相反。证据：smoke6 的 trace 比库里多出 15 个批（那 15 条 warmup 各自成批）。
    并发发之后服务端的 max_wait 会把它们收进同一批，才真的暖到 batch=n。

    warmup 行仍标 is_warmup=1 且不进统计（D-10），只是它们现在属于同一批。
    """
    p = pool.short[0]

    async def one(client: httpx.AsyncClient, k: int) -> dict[str, Any] | None:
        body = {"prompt": p.text, "max_tokens": max_tokens,
                "request_id": f"warmup-{k}"}
        async with client.stream("POST", f"{base_url}/generate", json=body) as r:
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    ev = json.loads(line[6:])
                    if ev.get("type") == "done":
                        return ev
        return None

    async with httpx.AsyncClient(timeout=120.0) as client:
        got = await asyncio.gather(*[one(client, i) for i in range(n)])
    return [g for g in got if g is not None]
