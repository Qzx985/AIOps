"""FastAPI + SSE 流式推理服务（S0 第 5–6 步）。

一条请求的生命周期：
    arrived(handler 入口) -> tokenize(单列计时) -> enqueued(准入队列)
    -> [dispatcher 取走] processing_start -> 引擎 prefill -> first_token
    -> decode -> finish -> 落 JSONL

S2 会把 dispatcher 换成 barrier 组批器；准入队列与五段打点的位置不变，
所以这里先把队列/dispatcher 的结构搭好，而不是直接调引擎。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from p1.metrics import timing
from p1.service.batcher import BarrierBatcher
from p1.service.config import ServiceConfig
from p1.service.engine import EngineService

CONFIG_ENV = "P1_CONFIG"


def now_ns() -> int:
    return time.perf_counter_ns()


@dataclass
class ReqRecord:
    # 身份
    request_id: str
    max_tokens: int
    temperature: float
    # 五段（AGENT.md B.7，缺就是缺，不补 0）
    arrived_ns: int
    enqueued_ns: int | None = None
    processing_start_ns: int | None = None
    first_token_ns: int | None = None
    finish_ns: int | None = None
    # 组批（S2）：由组批器写入，整批共用同一个 batch_id 与 processing_start
    batch_id: str | None = None
    # 单列的量
    prompt_tokens: int | None = None
    tokenize_ms: float | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None
    # 第二路（引擎内时间戳）
    engine_metrics: dict[str, Any] | None = None
    error: str | None = None
    # 内部
    prompt_text: str = ""
    prompt_ids: list[int] = field(default_factory=list)
    events: asyncio.Queue = field(default_factory=asyncio.Queue, compare=False)

    def header(self) -> dict[str, Any]:
        return {"type": "start", "request_id": self.request_id}


def _metrics_dict(out: Any) -> dict[str, Any] | None:
    m = getattr(out, "metrics", None)
    if m is None:
        return None
    try:
        return asdict(m)
    except TypeError:
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = ServiceConfig.load(app.state.config_path)
    # 覆盖项（S2：--max-wait-ms）必须在这里生效：lifespan 会重新从文件读 cfg，
    # 在 main() 里改一个局部 cfg 对象是改不到这里的。
    for k, v in (getattr(app.state, "cfg_overrides", None) or {}).items():
        if not hasattr(cfg, k):
            raise AttributeError(f"未知配置覆盖项 {k}")
        setattr(cfg, k, v)
    app.state.cfg = cfg

    session_dir = cfg.trace_path() / f"session-{time.strftime('%Y%m%d-%H%M%S')}"
    session_dir.mkdir(parents=True, exist_ok=True)
    app.state.session_dir = session_dir
    app.state.trace_fp = open(session_dir / "requests.jsonl", "w", encoding="utf-8")
    app.state.trace_lock = asyncio.Lock()
    app.state.batch_fp = open(session_dir / "batches.jsonl", "w", encoding="utf-8")
    app.state.admit_q = asyncio.Queue()
    app.state.running = set()

    app.state.engine = await EngineService.create(cfg)
    print(f"[startup] engine ready in {app.state.engine.startup_seconds}s", flush=True)
    print(f"[startup] traces -> {session_dir}", flush=True)
    print(f"[startup] policy={cfg.policy} max_num_seqs={cfg.max_num_seqs}", flush=True)

    # S2：组批权在服务层（D6）。passthrough 保留 S1 语义，只用于回归对照。
    # S3（ADR 0004）：token 预算从引擎闸门解耦成组批器自己的参数——
    # 引擎的 max_num_batched_tokens 退回"安全上限"的角色，组批器按 token_budget 装箱。
    # 两者必须满足 token_budget ≤ max_num_batched_tokens，否则一批超单步预算、
    # 被引擎拆成两个 step，G2 的"整批同一 step"当场失效。
    budget = cfg.token_budget or cfg.max_num_batched_tokens
    if budget > cfg.max_num_batched_tokens:
        raise ValueError(
            f"token_budget={budget} 超过引擎 max_num_batched_tokens="
            f"{cfg.max_num_batched_tokens}：这批会被拆成多个 step，边界失效")
    batcher = BarrierBatcher(
        engine=app.state.engine,
        admit_q=app.state.admit_q,
        max_num_seqs=cfg.max_num_seqs,
        spawn=lambda rec, col: _run_one(app, rec, col),
        policy=cfg.policy,
        max_wait_ms=cfg.max_wait_ms,
        # 装箱的上限取引擎单步 token 预算（第二道闸，ADR 0001 D-11）：
        # 超过它引擎会把一批拆成两个 step，边界就没了
        token_budget=budget,
        starvation_n=cfg.starvation_n,
        batch_target=cfg.batch_target,
        on_batch=lambda meta: _persist_batch(app, meta),
    )
    app.state.batcher = batcher
    dispatcher = asyncio.create_task(batcher.run(), name="batcher")
    app.state.dispatcher = dispatcher
    print(f"[startup] batcher ready (policy={cfg.policy}, "
          f"max_wait={cfg.max_wait_ms} ms, token_budget={budget}, "
          f"batch_target={cfg.batch_target}, starvation_n={cfg.starvation_n})", flush=True)

    try:
        yield
    finally:
        dispatcher.cancel()
        try:
            await dispatcher
        except asyncio.CancelledError:
            pass
        await app.state.engine.shutdown()
        app.state.trace_fp.close()
        app.state.batch_fp.close()


async def _run_one(app: FastAPI, rec: ReqRecord, collector: Any) -> None:
    """读一条请求到结束。组批器已经替我们把它交进引擎，这里只管读。

    S2 起入参是引擎返回的 collector（barrier 提交的产物），不再是 `engine.stream()`；
    五段打点的位置与语义一字未改（processing_start 由组批器在提交时刻统一写入）。
    """
    engine: EngineService = app.state.engine
    last_text = ""
    try:
        async for out in engine.stream_collector(collector):
            seq = out.outputs[0] if out.outputs else None
            if seq is not None and rec.first_token_ns is None and len(seq.token_ids) > 0:
                rec.first_token_ns = now_ns()

            text = seq.text if seq is not None else ""
            delta = text[len(last_text):] if text.startswith(last_text) else text
            last_text = text
            if delta:
                await rec.events.put({"type": "delta", "text": delta})

            if out.finished:
                rec.finish_ns = now_ns()
                rec.output_tokens = len(seq.token_ids) if seq is not None else 0
                rec.finish_reason = seq.finish_reason if seq is not None else None
                rec.engine_metrics = _metrics_dict(out)
                break
    except Exception as e:  # noqa: BLE001
        rec.error = f"{type(e).__name__}: {e}"
        await rec.events.put({"type": "error", "message": rec.error})
    finally:
        if rec.finish_ns is None:
            rec.finish_ns = now_ns()
        await _persist(app, rec)
        await rec.events.put({"type": "__end__"})


def _build_row(rec: ReqRecord) -> dict[str, Any]:
    """一条请求的完整结果。SSE 的 done 事件与落盘 JSONL 用同一份，避免两处走样。"""
    raw = {
        "arrived_ns": rec.arrived_ns,
        "enqueued_ns": rec.enqueued_ns,
        "processing_start_ns": rec.processing_start_ns,
        "first_token_ns": rec.first_token_ns,
        "finish_ns": rec.finish_ns,
        "output_tokens": rec.output_tokens,
    }
    ours = timing.derive(raw)
    theirs = timing.engine_segments(rec.engine_metrics, rec.arrived_ns)
    points = timing.engine_points(rec.engine_metrics)
    return {
        "request_id": rec.request_id,
        "batch_id": rec.batch_id,
        **raw,
        "prompt_tokens": rec.prompt_tokens,
        "tokenize_ms": rec.tokenize_ms,
        "output_tokens": rec.output_tokens,
        "finish_reason": rec.finish_reason,
        "max_tokens": rec.max_tokens,
        "timings_ms": ours,
        "engine_metrics_s": rec.engine_metrics,
        "engine_segments_ms": theirs,
        "engine_points": points,
        "align_ms": timing.alignment(ours, theirs),
        "points_align_ms": timing.point_deltas(raw, points),
        "error": rec.error,
    }


async def _persist(app: FastAPI, rec: ReqRecord) -> None:
    row = _build_row(rec)
    async with app.state.trace_lock:
        fp = app.state.trace_fp
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")
        fp.flush()


async def _persist_batch(app: FastAPI, meta: Any) -> None:
    """批次账本落到与 requests.jsonl 同目录的 batches.jsonl。

    S2 第 1 步只落文件、不落库：`requests.batch_id` 有 (run_id,batch_id) 复合外键，
    要写库就必须先写 batches 行——那是第 4 步（ledger 落库）的事，
    这一步先把边界数据拿到手，跑 G2 的探针。
    """
    async with app.state.trace_lock:
        fp = app.state.batch_fp
        fp.write(json.dumps(meta.to_json(), ensure_ascii=False) + "\n")
        fp.flush()


# 长请求判定阈值（token）。取短档 200 与长档 1000 的中点，两侧各留 400 的余量。
# 服务端**没有**客户端自报的类别（请求体只带 prompt / max_tokens / request_id），
# 所以"长请求"只能按 tokenize 后的实测 token 数判——这也更符合"按长度排队"的本意。
LONG_PROMPT_TOKENS = 600


def build_app(config_path: str | None = None,
              overrides: dict[str, Any] | None = None,
              *, admin_limit: bool = False) -> FastAPI:
    app = FastAPI(title="p1 inference service", lifespan=lifespan)
    app.state.config_path = config_path or os.environ.get(CONFIG_ENV)
    app.state.cfg_overrides = overrides or {}
    # S4：默认关闭。只有 manifest 声明了 config_changes 的 run 才会打开它
    # （由 run.py 透传），普通 run 的对外接口与 S3 完全一致。
    app.state.admin_limit_enabled = bool(admin_limit)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        eng = getattr(app.state, "engine", None)
        return JSONResponse(
            {
                "status": "ok" if eng is not None else "starting",
                "ready": eng is not None,
                "startup_seconds": getattr(eng, "startup_seconds", None),
                "queue_depth": app.state.admit_q.qsize() if hasattr(app.state, "admit_q") else None,
            }
        )

    @app.get("/info")
    async def info() -> JSONResponse:
        eng = getattr(app.state, "engine", None)
        if eng is None:
            return JSONResponse({"status": "starting"}, status_code=503)
        d = eng.info()
        d["policy"] = app.state.cfg.policy
        d["max_wait_ms"] = app.state.cfg.max_wait_ms
        d["starvation_n"] = app.state.cfg.starvation_n
        d["token_budget"] = app.state.cfg.token_budget or app.state.cfg.max_num_batched_tokens
        d["batch_target"] = app.state.cfg.batch_target
        d["kv_cache_tokens_hint"] = 26624
        d["session_dir"] = str(app.state.session_dir)
        return JSONResponse(d)

    @app.post("/admin/limit")
    async def admin_limit(request: Request) -> JSONResponse:
        """热改组批器的并发上限（S4 / ADR 0005 D-25）。

        **默认关闭**：只有服务以 `--admin-limit` 启动时才可用。
        理由：这是"运行中改变系统容量"的入口，开着它等于给任何本地进程
        一个降容量的开关；不跑故障实验时它不该存在。

        它改的是**组批器的 max_num_seqs**，不是引擎的。报告里不许写成
        "引擎 max_num_seqs 降到 8"（见 batcher.set_max_num_seqs 的说明）。
        """
        if not getattr(app.state, "admin_limit_enabled", False):
            return JSONResponse(
                {"error": "admin/limit 未启用（服务需以 --admin-limit 启动）"},
                status_code=403)
        batcher = getattr(app.state, "batcher", None)
        if batcher is None:
            return JSONResponse({"error": "batcher not ready"}, status_code=503)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not any(k in body for k in ("max_num_seqs", "token_budget")):
            return JSONResponse({"error": "缺 max_num_seqs 或 token_budget"}, status_code=400)
        keys = [k for k in ("max_num_seqs", "token_budget") if k in body]
        if len(keys) != 1:
            # 一次只改一个键：两条一起改，事后没人能说清"这个窗的坏是谁造成的"
            return JSONResponse({"error": "一次只能改一个键"}, status_code=400)
        key = keys[0]
        try:
            if key == "max_num_seqs":
                result = batcher.set_max_num_seqs(int(body[key]))
            else:
                cap = int(app.state.cfg.max_num_batched_tokens)
                if int(body[key]) > cap:
                    return JSONResponse(
                        {"error": f"token_budget={body[key]} 超过引擎安全上限 {cap}"},
                        status_code=409)
                result = batcher.set_token_budget(int(body[key]))
        except ValueError as e:
            # 越界的改动一律拒绝，不"尽力而为"：降到 batch_target 以下会让组批器
            # 永久阻塞且不报错，是最坏的一种失败。
            return JSONResponse({"error": str(e)}, status_code=409)
        # cfg 也同步：/info 与 summary 读的是它，两边不一致会让"这批为什么是 8 条"
        # 事后无法解释。
        if key == "max_num_seqs":
            app.state.cfg.max_num_seqs = result["new"]
        else:
            app.state.cfg.token_budget = result["new"]
        applied_ns = now_ns()
        print(f"[admin] {key} {result['old']} -> {result['new']}"
              + (f" (inflight={result['inflight_now']}, free={result['free_slots_now']})"
                 if key == "max_num_seqs" else " (policy 不读它，no-op)")
              , flush=True)
        return JSONResponse({**result, "applied_ns": applied_ns})

    @app.post("/admin/isolate")
    async def admin_isolate(request: Request) -> JSONResponse:
        """开关长请求隔离（S6 的 `isolate_long`，ADR 0007 §6）。

        与 /admin/limit 同一个总开关（`--admin-limit`）：不跑处置实验时这个入口不该存在。
        与 /admin/limit 分开是因为它改的不是容量，而是**调度路径**：
        两类请求从此各自组批，短请求不再排在一批长 prefill 后面。
        """
        if not getattr(app.state, "admin_limit_enabled", False):
            return JSONResponse(
                {"error": "admin/isolate 未启用（服务需以 --admin-limit 启动）"},
                status_code=403)
        batcher = getattr(app.state, "batcher", None)
        if batcher is None:
            return JSONResponse({"error": "batcher not ready"}, status_code=503)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if "on" not in body:
            return JSONResponse({"error": "缺 on（true/false）"}, status_code=400)
        try:
            result = batcher.set_isolate_long(
                bool(body["on"]), body.get("long_max_num_seqs"))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        applied_ns = now_ns()
        print(f"[admin] isolate_long {result['old']} -> {result['new']} "
              f"(long_max={result['new_long_max_num_seqs']})", flush=True)
        return JSONResponse({**result, "applied_ns": applied_ns})

    @app.post("/generate")
    async def generate(request: Request) -> Any:
        # 越早打 arrived 越好：这里在解析 body 之前
        arrived_ns = now_ns()
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "body must be JSON"}, status_code=400)

        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return JSONResponse({"error": "prompt must be non-empty string"}, status_code=400)
        max_tokens = int(body.get("max_tokens", 64))
        if max_tokens <= 0:
            return JSONResponse({"error": "max_tokens must be > 0"}, status_code=400)
        temperature = float(body.get("temperature", 0.0))
        request_id = str(body.get("request_id") or f"r-{uuid.uuid4().hex[:12]}")

        engine: EngineService = app.state.engine
        if engine is None:
            return JSONResponse({"error": "engine not ready"}, status_code=503)

        rec = ReqRecord(
            request_id=request_id,
            max_tokens=max_tokens,
            temperature=temperature,
            arrived_ns=arrived_ns,
            prompt_text=prompt,
        )
        rec.prompt_ids, rec.tokenize_ms = engine.tokenize(prompt)
        rec.prompt_tokens = len(rec.prompt_ids)
        rec.enqueued_ns = now_ns()
        bt = getattr(app.state, "batcher", None)
        # 服务端没有"客户端说的类别"：请求体只带 prompt / max_tokens / request_id，
        # 类别是靠 tokenize 后的实测 token 数判的。阈值取短/长两档的中点
        # （池子定义：short≈200，long≈1000–1200，见 loadgen.PromptPool.build）。
        if (bt is not None and bt.isolate_long_on
                and rec.prompt_tokens >= LONG_PROMPT_TOKENS):
            # 隔离开启时长请求走独立队列（S6 的第三类动作）。
            bt.admit_q_long.put_nowait(rec)
        else:
            app.state.admit_q.put_nowait(rec)

        async def sse():
            yield f"data: {json.dumps(rec.header(), ensure_ascii=False)}\n\n"
            while True:
                ev = await rec.events.get()
                if ev["type"] == "__end__":
                    row = _build_row(rec)
                    final = {
                        "type": "done",
                        "request_id": rec.request_id,
                        "batch_id": rec.batch_id,
                        # 五段原始点（B.7：五段必须真实落库）。S1 第 2 步起回带，
                        # 从派生 ms 反推原始 ns 是不可能的，所以只能在这里给。
                        "arrived_ns": rec.arrived_ns,
                        "enqueued_ns": rec.enqueued_ns,
                        "processing_start_ns": rec.processing_start_ns,
                        "first_token_ns": rec.first_token_ns,
                        "finish_ns": rec.finish_ns,
                        "prompt_tokens": rec.prompt_tokens,
                        "tokenize_ms": rec.tokenize_ms,
                        "output_tokens": rec.output_tokens,
                        "finish_reason": rec.finish_reason,
                        "timings_ms": row["timings_ms"],
                        "engine_segments_ms": row["engine_segments_ms"],
                        "engine_metrics_s": rec.engine_metrics,
                        "align_ms": row["align_ms"],
                        "points_align_ms": row["points_align_ms"],
                        "error": rec.error,
                    }
                    yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
                    break
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            sse(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


app = build_app()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    # S2：max_wait 属于策略参数，由 manifest 的 policy_config 预注册，
    # 经这里覆盖进 cfg。写在 manifest 里而不是服务配置里，是为了让
    # "跑之前定死"这件事落在 manifest 哈希上（B.5 / B.10）。
    ap.add_argument("--max-wait-ms", type=float, default=None)
    ap.add_argument("--starvation-n", type=int, default=None)
    # S3（ADR 0004）：攒批目标与 token 预算。同样是策略参数、同样由 manifest 预注册，
    # 走命令行覆盖进 cfg，不进服务配置文件——否则会躲过 manifest 哈希（B.10）。
    ap.add_argument("--batch-target", type=int, default=None)
    ap.add_argument("--token-budget", type=int, default=None)
    # S4（ADR 0005 D-25）：启用 POST /admin/limit（热改组批器并发上限）。
    # **默认关闭**——这是"运行中改变系统容量"的入口，不跑故障实验时不该存在。
    ap.add_argument("--admin-limit", action="store_true",
                    help="启用 /admin/limit（只给声明了 config_changes 的 run 用）")
    args = ap.parse_args()

    cfg = ServiceConfig.load(args.config)
    overrides: dict[str, Any] = {}
    if args.max_wait_ms is not None:
        overrides["max_wait_ms"] = args.max_wait_ms
    if args.starvation_n is not None:
        overrides["starvation_n"] = args.starvation_n
    if args.batch_target is not None:
        overrides["batch_target"] = args.batch_target
    if args.token_budget is not None:
        overrides["token_budget"] = args.token_budget
    application = build_app(args.config, overrides, admin_limit=args.admin_limit)
    import uvicorn

    uvicorn.run(
        application,
        host=args.host or cfg.host,
        port=args.port or cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
