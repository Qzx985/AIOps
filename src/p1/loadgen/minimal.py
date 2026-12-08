"""最小 open-loop 负载器（S0 第 9 步；S1 会扩成正式版）。

open-loop 的含义（AGENT.md C 红线）：发请求的时刻由预先算好的计划决定，
不受"上一条是否返回"影响。所以这里是一个调度协程按泊松间隔发起，
每条请求各自跑在独立 task 里，绝不 await 上一条的结果。

记录的量（每条请求）：
    planned_ns   计划发出的时刻（perf_counter_ns）
    sent_ns      实际发出时刻      -> client_lag = sent - planned
    first_delta_ns / done_ns      客户端观测
    server.*     服务端 done 事件里带回的五段与双路，原样保存，不重算

用法（作为库被 scripts/s0_calibrate_arrival.py 调用）：
    gen = OpenLoopGen(base_url, rate, duration_s, seed, prompt_pool)
    records = await gen.run()
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx


def now_ns() -> int:
    return time.perf_counter_ns()


def pct(values: list[float], q: float) -> float | None:
    """最近秩法分位数。样本少时也不插值造假。"""
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))
    return s[k]


@dataclass
class Req:
    request_id: str
    planned_ns: int
    sent_ns: int | None = None
    first_delta_ns: int | None = None
    done_ns: int | None = None
    http_status: int | None = None
    status: str = "pending"          # success / error / timeout / rejected / client_overflow
    error: str | None = None
    server: dict[str, Any] = field(default_factory=dict)


class OpenLoopGen:
    def __init__(
        self,
        base_url: str,
        rate: float,
        duration_s: float,
        seed: int,
        prompt_pool: list[str],
        max_tokens: int = 64,
        max_in_flight: int = 128,
        timeout_s: float = 120.0,
        tag: str = "cal",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.rate = rate
        self.duration_s = duration_s
        self.rng = random.Random(seed)
        self.prompt_pool = prompt_pool
        self.max_tokens = max_tokens
        self.max_in_flight = max_in_flight
        self.timeout_s = timeout_s
        self.tag = tag
        self.records: list[Req] = []
        self._inflight = 0
        self._overflow = 0

    # ---------------------------------------------------------------- 调度
    async def run(self) -> list[Req]:
        limits = httpx.Limits(max_connections=None, max_keepalive_connections=0)
        async with httpx.AsyncClient(limits=limits, timeout=self.timeout_s) as client:
            t0 = now_ns()
            end_ns = t0 + int(self.duration_s * 1e9)
            tasks: list[asyncio.Task] = []
            i = 0
            # 首条立即发（计划时刻 = t0）。若先抽间隔再判窗口，
            # 短窗口里可能一条都发不出去（第一版预热就因此发了 0 条）。
            planned = t0
            while planned < end_ns:
                delta = (planned - now_ns()) / 1e9
                if delta > 0:
                    await asyncio.sleep(delta)
                rec = Req(
                    request_id=f"{self.tag}-r{self.rate:g}-s{self.rng.randrange(10**6)}-{i:04d}",
                    planned_ns=planned,
                )
                self.records.append(rec)
                if self._inflight >= self.max_in_flight:
                    self._overflow += 1
                    rec.status = "client_overflow"
                    rec.error = f"in-flight 上限 {self.max_in_flight} 已达"
                    i += 1
                    continue
                self._inflight += 1
                tasks.append(asyncio.create_task(self._one(client, rec)))
                i += 1
                # 泊松到达：下一条的间隔 Exp(rate)
                planned += int(self.rng.expovariate(self.rate) * 1e9)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        return self.records

    async def _one(self, client: httpx.AsyncClient, rec: Req) -> None:
        prompt = self.prompt_pool[hash(rec.request_id) % len(self.prompt_pool)]
        body = {"prompt": prompt, "max_tokens": self.max_tokens, "request_id": rec.request_id}
        rec.sent_ns = now_ns()
        try:
            async with client.stream("POST", f"{self.base_url}/generate", json=body) as r:
                rec.http_status = r.status_code
                if r.status_code != 200:
                    rec.status = "rejected"
                    rec.error = (await r.aread()).decode("utf-8", "ignore")[:200]
                    return
                async for line in r.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    ev = json.loads(line[6:])
                    t = ev.get("type")
                    if t == "delta" and rec.first_delta_ns is None:
                        rec.first_delta_ns = now_ns()
                    elif t == "error":
                        rec.status = "error"
                        rec.error = str(ev.get("message"))[:300]
                    elif t == "done":
                        rec.done_ns = now_ns()
                        rec.server = ev
                        if ev.get("error"):
                            rec.status = "error"
                            rec.error = str(ev["error"])[:300]
                        else:
                            rec.status = "success"
                        return
            if rec.done_ns is None:
                rec.status = "error"
                rec.error = "流结束但没收到 done"
        except (httpx.TimeoutException, asyncio.TimeoutError):
            rec.status = "timeout"
        except Exception as e:  # noqa: BLE001
            rec.status = "error"
            rec.error = f"{type(e).__name__}: {e}"[:300]
        finally:
            self._inflight -= 1

    # ---------------------------------------------------------------- 汇总
    def summary(self) -> dict[str, Any]:
        ok = [r for r in self.records if r.status == "success" and r.server]

        def sv(key: str) -> list[float]:
            out = []
            for r in ok:
                v = (r.server.get("timings_ms") or {}).get(key)
                if v is not None:
                    out.append(float(v))
            return out

        def ev(key: str) -> list[float]:
            out = []
            for r in ok:
                v = (r.server.get("engine_segments_ms") or {}).get(key)
                if v is not None:
                    out.append(float(v))
            return out

        lag = [(r.sent_ns - r.planned_ns) / 1e6 for r in self.records if r.sent_ns]

        ttft = sv("ttft_ms")
        qw = sv("queue_wait_ms")
        pre = sv("prefill_ms")
        eqw = ev("queue_wait_ms")
        toks = [r.server.get("output_tokens") or 0 for r in ok]

        span_s = self.duration_s
        return {
            "rate_rps": self.rate,
            "duration_s": span_s,
            "submitted": len(self.records),
            "success": len(ok),
            "rejected": sum(1 for r in self.records if r.status == "rejected"),
            "timeout": sum(1 for r in self.records if r.status == "timeout"),
            "error": sum(1 for r in self.records if r.status == "error"),
            "client_overflow": self._overflow,
            "success_rate": round(len(ok) / len(self.records), 4) if self.records else None,
            "throughput_rps": round(len(ok) / span_s, 3),
            "output_tokens_total": sum(toks),
            "client_lag_ms": {
                "p50": round(pct(lag, 0.50), 3), "p95": round(pct(lag, 0.95), 3),
                "p99": round(pct(lag, 0.99), 3), "max": round(max(lag), 3) if lag else None,
            },
            "ttft_ms": {"n": len(ttft), "p50": round(pct(ttft, .5), 1),
                        "p95": round(pct(ttft, .95), 1), "p99": round(pct(ttft, .99), 1)},
            "queue_wait_ms": {"n": len(qw), "p50": round(pct(qw, .5), 2),
                             "p95": round(pct(qw, .95), 2), "max": round(max(qw), 2) if qw else None},
            "prefill_ms": {"n": len(pre), "p50": round(pct(pre, .5), 1),
                           "p95": round(pct(pre, .95), 1)},
            "engine_queue_wait_ms": {"n": len(eqw), "p50": round(pct(eqw, .5), 2),
                                     "p95": round(pct(eqw, .95), 2),
                                     "max": round(max(eqw), 2) if eqw else None},
        }

    def dump(self, out_dir: Path) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / f"records-r{self.rate:g}.jsonl"
        with p.open("w", encoding="utf-8") as f:
            for r in self.records:
                f.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
        return p
