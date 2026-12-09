"""vLLM AsyncLLM 封装。

为什么用进程内 Python API 而不是 vLLM 自带 HTTP 服务：
S2 的 barrier 组批要求批次边界由服务层掌握（AGENT.md B.16 / PLAN D6）。
走 HTTP 服务的话组批权在引擎的 continuous batching 手里，进场后成员不受控，
"填充/等待"就无法归因。这里必须拿到 add_request / generate 这一层。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Sequence

from vllm.engine.arg_utils import AsyncEngineArgs
from vllm.engine.async_llm_engine import AsyncLLMEngine
from vllm.outputs import RequestOutput
from vllm.sampling_params import SamplingParams

from .config import ServiceConfig


class EngineService:
    def __init__(self, cfg: ServiceConfig, engine: AsyncLLMEngine) -> None:
        self.cfg = cfg
        self.engine = engine
        self._tok = engine.get_tokenizer()

    @classmethod
    async def create(cls, cfg: ServiceConfig) -> "EngineService":
        args = AsyncEngineArgs(**cfg.engine_kwargs())
        t0 = time.perf_counter()
        # 构造会拉起独立 EngineCore 进程并阻塞等待就绪（本机约 40 s，含 torch.compile）
        engine = await asyncio.to_thread(AsyncLLMEngine.from_engine_args, args)
        startup_s = time.perf_counter() - t0
        svc = cls(cfg, engine)
        svc.startup_seconds = round(startup_s, 2)
        return svc

    # ---------------------------------------------------------------- tokenize
    def tokenize(self, text: str) -> tuple[list[int], float]:
        """返回 (token_ids, 耗时 ms)。

        单独成列是 S0 的硬要求：tokenize 在 CPU 上做，混进 prefill 会把
        CPU 瓶颈误判成 GPU 排队（AGENT.md C 红线）。
        这里自己 tokenize 再把 ids 交给引擎，引擎就不会在内部再算一次，
        CPU 时间因此可被完整归到我方这一段。
        """
        t0 = time.perf_counter()
        ids = self._tok.encode(text)
        return ids, round((time.perf_counter() - t0) * 1000, 3)

    def count_tokens(self, text: str) -> int:
        return len(self._tok.encode(text))

    # ---------------------------------------------------------------- barrier
    async def add_batch(
        self,
        recs: Sequence[Any],
        *,
        pause: bool = True,
    ) -> tuple[list[Any], int, dict[str, Any]]:
        """barrier 提交：整批同时进 EngineCore 输入队列，返回 (collectors, submit_ns, 明细)。

        **为什么不能只靠 asyncio.gather(add_request...)**（S2 探针实测，2026-12-09）：
        15 条 gather 提交，12 次里只有 1 次落进同一个 step，其余被拆成
        [8,7] [9,6] [12,3] [14,1]…，晚到的那 2–4 条 prefill 晚 12–14 ms。
        根因在引擎侧 `EngineCore._process_input_queue`（v1/engine/core.py:1820）：
        它收到**第一条**消息就退出阻塞等待，随后只排空"那一刻已在队列里"的消息就 step；
        而我们的 15 次 add 是一条条流进去的（gather 本身 3–7 ms），引擎在中间就开步了。

        所以真正的屏障是先把调度冻住（`pause_generation(mode="keep")` → PAUSED_ALL，
        step 被跳过、新请求仍可入队），add 完再 resume，让下一次 step 一次性取走整批。
        实测（同机、同配置）：pause 下 7/8 批极差恒为 0.000 ms，gather 下 1/12。

        用 `engine_core.pause_generation_async` 而不是 `AsyncLLM.pause_generation`：
        后者为了"输出排空"固定 `await asyncio.sleep(0.02)`，实测 21.0–21.3 ms/批，
        是 1.1–1.6 ms 的 15 倍；对 211 ms 的基线是 10% 的假开销。
        **代价**：用了引擎内部接口，vLLM 升级可能破——失败时降级为普通 gather
        并返回 pause_error，由调用方记进 batch 的 notes（不静默）。
        """
        t0 = time.perf_counter_ns()
        paused = False
        pause_error: str | None = None
        try:
            if pause:
                await self.engine.engine_core.pause_generation_async(
                    mode="keep", clear_cache=False)
                paused = True
        except Exception as e:  # noqa: BLE001
            pause_error = f"{type(e).__name__}: {e}"
        t_paused = time.perf_counter_ns()

        collectors = await asyncio.gather(*[
            self.engine.add_request(
                r.request_id,
                r.prompt_ids,
                SamplingParams(
                    temperature=r.temperature,
                    max_tokens=r.max_tokens,
                    seed=self.cfg.seed,
                ),
                prompt_text=r.prompt_text,
            )
            for r in recs
        ])
        t_added = time.perf_counter_ns()

        if paused:
            await self.engine.engine_core.resume_scheduler_async()
        t_submit = time.perf_counter_ns()

        detail = {
            "pause_ms": round((t_paused - t0) / 1e6, 3),
            "add_ms": round((t_added - t_paused) / 1e6, 3),
            "resume_ms": round((t_submit - t_added) / 1e6, 3),
            "paused": paused,
            "pause_error": pause_error,
        }
        return list(collectors), t_submit, detail

    async def stream_collector(self, collector: Any) -> AsyncIterator[RequestOutput]:
        """从 collector 读一条请求到结束（与 stream() 逐 token 语义一致）。

        barrier 提交后我们已经拿到 collector，逐条读它即可；
        不再走 generate()，否则引擎会把请求再加一次。
        """
        while True:
            out = await collector.get()
            yield out
            if out.finished:
                break

    # ---------------------------------------------------------------- generate
    async def stream(
        self,
        prompt_ids: list[int],
        prompt_text: str,
        max_tokens: int,
        request_id: str,
        temperature: float = 0.0,
    ) -> AsyncIterator[RequestOutput]:
        sp = SamplingParams(
            temperature=temperature,
            max_tokens=max_tokens,
            seed=self.cfg.seed,
        )
        async for out in self.engine.generate(
            prompt_ids,
            sp,
            request_id,
            prompt_text=prompt_text,
        ):
            yield out

    # ---------------------------------------------------------------- info
    def info(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "model": self.cfg.model,
            "model_revision": self.cfg.model_revision,
            "engine": {
                "dtype": self.cfg.dtype,
                "gpu_memory_utilization": self.cfg.gpu_memory_utilization,
                "max_model_len": self.cfg.max_model_len,
                "max_num_batched_tokens": self.cfg.max_num_batched_tokens,
                "max_num_seqs": self.cfg.max_num_seqs,
                "enable_prefix_caching": self.cfg.enable_prefix_caching,
                "enable_chunked_prefill": self.cfg.enable_chunked_prefill,
            },
            "startup_seconds": getattr(self, "startup_seconds", None),
        }
        # KV 池容量：引擎在独立进程里，不一定能从客户端读到，读不到就明说
        try:
            cc = self.engine.vllm_config.cache_config
            blocks = getattr(cc, "num_gpu_blocks", None)
            bs = getattr(cc, "block_size", None)
            d["kv_cache"] = {
                "num_gpu_blocks": blocks,
                "block_size": bs,
                "kv_cache_tokens": blocks * bs if (blocks and bs) else None,
            }
        except Exception as e:  # noqa: BLE001
            d["kv_cache"] = {"error": f"{type(e).__name__}: {e}"}
        return d

    async def shutdown(self) -> None:
        try:
            await asyncio.to_thread(self.engine.shutdown)
        except Exception:  # noqa: BLE001
            pass
