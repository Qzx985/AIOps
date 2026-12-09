#!/usr/bin/env python3
"""S1 第 3 步验收：负载器的计划可复现、到达分布对、client_lag 达标。

G1 的两条在这里先验一遍（不需要 GPU）：
  - 同 seed 重放序列 hash 一致（换 seed 必须变）
  - client_lag P99 < 5 ms

做法：起一个**假 SSE 服务**（uvicorn + FastAPI，本地回显 done），
只测客户端这条链路（调度 + HTTP + SSE 解析）。它不产生任何实验数据，
也不代表真实服务延迟——真实闭环在 S1 第 4 步 `make run` 里跑。

验收项：
  1. prompt 池：短档 ≈200 token、长档 1000/1100/1200，文本互不相同，池内无重复
  2. 计划：同 seed 同参数两次 hash 相同；换 seed 变；首条 offset=0；
     条数 ≈ rate×duration；泊松间隔均值 ≈ 1/rate
  3. mixed 档两类都出现且比例接近设定值
  4. 实跑 30 s @3.5 rps：全部 success、client_lag p99 < 5 ms、request_id 唯一且连续
  5. 同一计划跑第二遍（新 run_id）序列 hash 不变（这才是"重放"的意思）
  6. 自旋 vs 纯 sleep 的 lag 对比（信息项：不判 PASS/FAIL，只报数）
  7. 记录能直接转成 writer 的行并入库（loadgen → DB 的接缝不漏字段）

用法：
    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s1_verify_loadgen.py
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# 注意：本文件有 `from __future__ import annotations`，注解会变成字符串。
# FastAPI 解析字符串注解时查的是**模块全局**，所以 Request/FastAPI 必须在模块级导入；
# 写在函数里会让 FastAPI 把 request 当成查询参数，请求直接 422。
import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402

from p1.loadgen import open as lg  # noqa: E402
from p1.metrics import timing  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import build_run_spec, request_row  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_stub() -> tuple[str, object]:
    """起一个只回 SSE 的假服务。用途：测客户端链路，不代表服务端性能。"""
    app = FastAPI()

    @app.post("/generate")
    async def generate(request: Request):
        body = await request.json()
        rid = body.get("request_id", "?")

        async def sse():
            yield f"data: {json.dumps({'type': 'start', 'request_id': rid})}\n\n"
            for i in range(3):
                yield f"data: {json.dumps({'type': 'delta', 'text': f't{i}'})}\n\n"
                await asyncio.sleep(0.005)
            a = lg.now_ns()
            done = {
                "type": "done",
                "request_id": rid,
                "arrived_ns": a,
                "enqueued_ns": a + 100_000,
                "processing_start_ns": a + 150_000,
                "first_token_ns": a + 40_000_000,
                "finish_ns": a + 60_000_000,
                "prompt_tokens": 200,
                "tokenize_ms": 0.6,
                "output_tokens": 3,
                "finish_reason": "length",
                "timings_ms": {},
                "engine_segments_ms": {},
                "engine_metrics_s": {"queued_ts": 1.0},
                "align_ms": {},
                "points_align_ms": {},
                "error": None,
            }
            yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream")

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                          log_level="warning", access_log=False))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("假服务没起来")
    return f"http://127.0.0.1:{port}", server


def model_path() -> str:
    cfg = yaml.safe_load((ROOT / "conf/service/default.yaml").read_text(encoding="utf-8"))
    return str(cfg["model"])


def lag_stats(results: list[lg.ReqResult]) -> dict[str, float | None]:
    lags = [r.client_lag_ms() for r in results if r.client_lag_ms() is not None]
    return {
        "n": len(lags),
        "p50": lg.percentile(lags, 0.50),
        "p95": lg.percentile(lags, 0.95),
        "p99": lg.percentile(lags, 0.99),
        "max": max(lags) if lags else None,
    }


def main() -> int:
    # ---------------------------------------------------------------- 1 prompt 池
    t0 = time.time()
    tok = lg.load_tokenizer(model_path())
    pool = lg.PromptPool.build(tok, tokenizer_id=model_path())
    build_s = time.time() - t0
    check("prompt 池构建完成", len(pool.short) + len(pool.long) == 4,
          f"{len(pool.short)} 短 / {len(pool.long)} 长，耗时 {build_s:.1f}s")
    check("短档 token 数 ≈200（±5%）",
          all(abs(p.tokens - 200) / 200 <= 0.05 for p in pool.short),
          str([p.tokens for p in pool.short]))
    check("长档 token 数落在 1000–1260",
          all(1000 <= p.tokens <= 1260 for p in pool.long),
          str([p.tokens for p in pool.long]))
    texts = {p.text for p in pool.all}
    check("四条 prompt 文本互不相同（避免前缀重复）", len(texts) == 4, f"{len(texts)} 条")

    # ---------------------------------------------------------------- 2 计划确定性
    kw = dict(seed=101, rate=3.5, duration_s=30.0, pool=pool, prompt_mix="short")
    p1 = lg.build_plan(**kw)
    p2 = lg.build_plan(**kw)
    check("同 seed 同参数：序列 hash 一致", p1.sha256() == p2.sha256(), p1.sha256()[:16])
    p3 = lg.build_plan(**{**kw, "seed": 102})
    check("换 seed：序列 hash 变", p1.sha256() != p3.sha256(), p3.sha256()[:16])
    check("首条 offset = 0（不是先抽间隔再判窗口）", p1.items[0].offset_ns == 0)
    expect_n = 3.5 * 30
    check("条数 ≈ rate×duration（±25%）",
          abs(len(p1.items) - expect_n) / expect_n < 0.25, f"{len(p1.items)} 条")
    gaps = [(b.offset_ns - a.offset_ns) / 1e9 for a, b in zip(p1.items, p1.items[1:])]
    mean_gap = sum(gaps) / len(gaps)
    check("泊松间隔均值 ≈ 1/rate（±10%）",
          abs(mean_gap - 1 / 3.5) / (1 / 3.5) < 0.10, f"{mean_gap * 1000:.0f} ms / 期望 286 ms")

    pm = lg.build_plan(**{**kw, "prompt_mix": "mixed"})
    n_long = sum(1 for it in pm.items if it.prompt_class == "long")
    frac = n_long / len(pm.items)
    check("mixed 档长短都出现且接近 50%", 0.35 < frac < 0.65, f"长请求占 {frac:.0%}")

    # ---------------------------------------------------------------- 3 实跑（自旋）
    base, server = start_stub()
    print(f"       假服务在 {base}（仅测客户端链路）")
    plan_a = lg.build_plan(seed=101, rate=3.5, duration_s=30.0, pool=pool, prompt_mix="short")
    loop_a = lg.OpenLoop(base, plan_a, pool, run_id="t-s1-spin", spin_us=1000)
    res_a = asyncio.run(loop_a.run())
    st = lag_stats(res_a)
    counts = loop_a.counts()
    check("30 s @3.5 rps 全部 success", counts.get("success") == len(res_a),
          f"{counts} / 共 {len(res_a)}")
    check("client_lag P99 < 5 ms（G1 口径）", (st["p99"] or 99) < 5.0,
          f"p50={st['p50']} p95={st['p95']} p99={st['p99']} max={st['max']} ms")
    ids = [r.request_id for r in res_a]
    check("request_id 唯一且序号连续",
          len(set(ids)) == len(ids) and [r.seq for r in res_a] == list(range(len(res_a))),
          f"{len(ids)} 条")

    # ---------------------------------------------------------------- 4 重放一致性
    plan_b = lg.build_plan(seed=101, rate=3.5, duration_s=30.0, pool=pool, prompt_mix="short")
    check("同计划重建：hash 与首跑一致（重放的前提）", plan_b.sha256() == plan_a.sha256(),
          plan_b.sha256()[:16])

    # ---------------------------------------------------------------- 5 自旋 vs 纯 sleep
    plan_c = lg.build_plan(seed=101, rate=3.5, duration_s=15.0, pool=pool, prompt_mix="short")
    loop_c = lg.OpenLoop(base, plan_c, pool, run_id="t-s1-sleep", spin_us=0)
    res_c = asyncio.run(loop_c.run())
    st_c = lag_stats(res_c)
    print(f"       [信息] 纯 sleep 15 s：p50={st_c['p50']} p95={st_c['p95']} "
          f"p99={st_c['p99']} max={st_c['max']} ms（n={st_c['n']}）")

    # ---------------------------------------------------------------- 6 入库接缝
    tmp = Path(tempfile.mkdtemp(prefix="p1_loadgen_"))
    store = obsdb.ObsDB(tmp / "obs.db")
    (tmp / "m.yaml").write_text("run_id: t-s1-spin\n# 自检用假 manifest\n", encoding="utf-8")
    spec = build_run_spec(
        run_id="t-s1-spin", policy="passthrough", arrival_rate_rps=3.5, seed=101,
        prompt_mix="short", duration_s=30.0,
        manifest_path=str(tmp / "m.yaml"), model="Qwen3-8B",
        model_revision="b968826", dtype="bfloat16",
    )
    store.start_run(spec)
    rows = [
        request_row(
            run_id="t-s1-spin", request_id=r.request_id, prompt_class=r.prompt_class,
            max_tokens=r.max_tokens, planned_ns=r.planned_ns, sent_ns=r.sent_ns,
            done=r.done, status=r.status, error=r.error,
        ).params()
        for r in res_a
    ]
    n = store.insert_requests(rows)
    check("记录可整批入库（loadgen → writer）", n == len(rows), f"{n} 行")

    back = store.raw_requests("t-s1-spin")
    check("入库条数与成功数一致", len(back) == counts.get("success"),
          f"{len(back)} vs {counts.get('success')}")
    sample = back[0]
    lag_db = timing.client_lag_ms(sample["planned_ns"], sample["sent_ns"])
    lag_src = next(r.client_lag_ms() for r in res_a if r.request_id == sample["request_id"])
    check("client_lag 从库重算 == 负载器记录", lag_db == lag_src, f"{lag_db} vs {lag_src}")
    ttft_db = timing.derive({
        "arrived_ns": sample["arrived_ns"], "enqueued_ns": sample["enqueued_ns"],
        "processing_start_ns": sample["processing_start_ns"],
        "first_token_ns": sample["first_token_ns"], "finish_ns": sample["finish_ns"],
        "output_tokens": sample["output_tokens"],
    })["ttft_ms"]
    check("库内 ttft = first_token - arrived（40.0 ms）", ttft_db == 40.0, f"{ttft_db} ms")
    store.finish_run("t-s1-spin")
    store.close()

    server.should_exit = True  # type: ignore[attr-defined]

    failed = [n_ for n_, ok, _ in _results if not ok]
    print()
    print(f"共 {len(_results)} 项，PASS {len(_results) - len(failed)}，FAIL {len(failed)}")
    if failed:
        print("失败项：" + "；".join(failed))
        return 1
    print("LOADGEN OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
