"""指标定义唯一出处（AGENT.md B.8）。

报告、图表、notebook 一律从这里引用，不许另写一套公式。

五个时间点（全部 ns，单调钟 perf_counter_ns）：
    arrived           服务收到请求
    enqueued          进入准入队列（tokenize 之后）
    processing_start  交给引擎开始处理
    first_token       收到第一个输出 token
    finish            收到结束标记

派生量（PLAN §7）：
    client_lag   = arrived(at client) - planned_at        # 由负载器算，不在服务内
    queue_wait   = processing_start - enqueued
    prefill      = first_token - processing_start
    decode_span  = finish - first_token
    ttft         = first_token - arrived
    decode_rate  = (output_tokens - 1) / decode_span
"""

from __future__ import annotations

import math
from typing import Any, Sequence

# 五个时间点的规范名字与落盘字段名
POINTS = ("arrived", "enqueued", "processing_start", "first_token", "finish")
FIELDS = tuple(f"{p}_ns" for p in POINTS)

NS_PER_MS = 1_000_000
NS_PER_S = 1_000_000_000


def _ms(delta_ns: int | None) -> float | None:
    return None if delta_ns is None else round(delta_ns / NS_PER_MS, 3)


def client_lag_ms(planned_ns: int | None, sent_ns: int | None) -> float | None:
    """client_lag = 实际发出 - 计划发出（ms）。G1 判它 P99 < 5 ms。

    两列任一缺失就返回 None：warmup 探针与手工请求没有计划时刻，
    给它们补 0 会造出一个假的 0 ms lag，比缺失更有害（B.7）。
    """
    if planned_ns is None or sent_ns is None:
        return None
    return _ms(sent_ns - planned_ns)


def arrival_lag_ms(planned_ns: int | None, arrived_ns: int | None) -> float | None:
    """arrival_lag = 服务端收到 - 计划到达（ms）。PLAN §7 给 client_lag 写的原式。

    和 `client_lag_ms`（发车 - 计划）不是一回事，差额 = 建连 + accept + 网络：
        client_lag 测"我们准时发车了吗"
        arrival_lag 测"请求准时到服务端了吗"
    2026-12-09 实测（s2-smoke6）：client_lag p99 0.035 ms，arrival_lag p99 11.37 ms。
    只报前者会把开环精度说好一个数量级，所以两个都报。

    两侧都是 perf_counter_ns（同机同 CLOCK_MONOTONIC），可直接相减（B.6）。
    """
    if planned_ns is None or arrived_ns is None:
        return None
    return _ms(arrived_ns - planned_ns)


def pct(values: Sequence[float], q: float) -> float | None:
    """最近秩法分位数（向上取秩，不插值）。

    为什么不用线性插值：样本少时插值会造出一个"并没有任何请求达到"的数字，
    报告里写 p99=198.7 却找不到那条 198.7 ms 的请求，等于不可追。
    最近秩法至少保证返回的值来自某一条真实请求。
    """
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))
    return s[k]


def steady_window_start_ns(load_t0_ns: int | None, discard_start_s: float,
                           fallback_first_planned_ns: int | None = None) -> int | None:
    """稳态窗口起点 = 负载起跑时刻 + 预注册的丢弃时长。

    开环泊松从空系统起跑时，前 `max_num_seqs / λ` 秒并发会一路爬到上限，
    这段"冷启动堆积"不是稳态（n-s101 实测：t≈3.2 s 的 5 条 ttft 487–700 ms）。
    丢多少秒写在 manifest 里、随 manifest 哈希进库，不是跑完再截。

    老 run（v1 迁移而来）没有 load_t0_ns，退回用计划里的第一条到达时刻，
    这样即便 t0 缺失也不会把整段当成窗口外。
    """
    base = load_t0_ns if load_t0_ns is not None else fallback_first_planned_ns
    if base is None:
        return None
    return base + int(round(discard_start_s * NS_PER_S))


def in_steady_window(planned_ns: int | None, start_ns: int | None) -> bool:
    """这条请求是否落在稳态窗口内。

    用 planned_ns（计划到达）而不是 arrived_ns：窗口是"负载计划"的属性，
    用实际到达会把 client_lag 的抖动也算进边界判定。
    计划时刻缺失（不该发生，只有 warmup 会缺）按窗口内处理，宁可多算不丢。
    """
    if start_ns is None or planned_ns is None:
        return True
    return planned_ns >= start_ns


def derive(rec: dict[str, Any]) -> dict[str, Any]:
    """从一条请求的五段打点算派生量（ms）。缺字段就返回 None，不补 0。"""
    a = rec.get("arrived_ns")
    e = rec.get("enqueued_ns")
    p = rec.get("processing_start_ns")
    f = rec.get("first_token_ns")
    z = rec.get("finish_ns")
    n_out = rec.get("output_tokens")

    decode_span_ns = None if (z is None or f is None) else z - f
    decode_rate = None
    if decode_span_ns and decode_span_ns > 0 and n_out:
        decode_rate = round((n_out - 1) / (decode_span_ns / NS_PER_S), 2)

    return {
        # 三段主指标
        "queue_wait_ms": _ms(None if (p is None or e is None) else p - e),
        "prefill_ms": _ms(None if (f is None or p is None) else f - p),
        "decode_span_ms": _ms(decode_span_ns),
        # 端到端口径
        "ttft_ms": _ms(None if (f is None or a is None) else f - a),
        "e2e_ms": _ms(None if (z is None or a is None) else z - a),
        # 吞吐
        "decode_rate_tok_s": decode_rate,
        # 客户端侧（仅负载器来源的行有值）
        "client_lag_ms": client_lag_ms(rec.get("planned_ns"), rec.get("sent_ns")),
    }


def engine_segments(metrics: dict[str, Any] | None, arrived_ns: int | None = None) -> dict[str, Any]:
    """第二路：把 vLLM RequestStateStats 换算成同一套段名（ms）。

    字段语义（vllm/v1/metrics/stats.py）：
        queued_time  = scheduled_ts - queued_ts
        prefill_time = first_token_ts - scheduled_ts
        decode_time  = last_token_ts - first_token_ts

    **时钟域警告（2026-12-08 实测踩过）**：
    `queued_ts / scheduled_ts / first_token_ts / last_token_ts` 是 `time.monotonic()`，
    与本进程 `perf_counter_ns()` 同域（同机同 CLOCK_MONOTONIC），可直接相减。
    但 `arrival_time` 是 **wall clock（epoch 秒）**，量级 ~1.79e9，
    绝不能和上面四个混算——混了会得到 -1.79e12 ms 这种垃圾（见 AGENT.md B.6）。
    ttft 的第二路因此要用"我们的 arrived（同域）+ 引擎的 first_token_ts"来拼，
    而不是去减 engine 的 arrival_time。
    """
    if not metrics:
        return {}

    def g(k: str) -> float | None:
        v = metrics.get(k)
        return float(v) if v else None

    q, s = g("queued_ts"), g("scheduled_ts")
    ft, lt = g("first_token_ts"), g("last_token_ts")

    out: dict[str, Any] = {}
    if q and s:
        out["queue_wait_ms"] = round((s - q) * 1000, 3)
    if s and ft:
        out["prefill_ms"] = round((ft - s) * 1000, 3)
    if ft and lt:
        out["decode_span_ms"] = round((lt - ft) * 1000, 3)
    if ft and arrived_ns is not None:
        out["ttft_ms"] = round((ft - arrived_ns / NS_PER_S) * 1000, 3)
    if lt and arrived_ns is not None:
        out["e2e_ms"] = round((lt - arrived_ns / NS_PER_S) * 1000, 3)
    return out


def engine_points(metrics: dict[str, Any] | None) -> dict[str, Any]:
    """引擎侧单调钟时间点，统一换到 ns，供逐点对齐。

    arrival_time 单独拎出来标明是 wall clock，不参与任何减法。
    """
    if not metrics:
        return {}

    def ns(k: str) -> int | None:
        v = metrics.get(k)
        return None if not v else int(round(float(v) * NS_PER_S))

    return {
        "queued_ns": ns("queued_ts"),
        "scheduled_ns": ns("scheduled_ts"),
        "first_token_ns": ns("first_token_ts"),
        "last_token_ns": ns("last_token_ts"),
        "arrival_wallclock_s": metrics.get("arrival_time"),
        "_clock_note": "queued/scheduled/first/last 为 monotonic；arrival 为 wall clock，不同域",
    }


def point_deltas(ours: dict[str, Any], theirs: dict[str, Any]) -> dict[str, Any]:
    """逐点相减（ms）= 我方观测时刻 - 引擎内部时刻。

    预期符号：first_token / finish 我们略晚（IPC 与事件循环延迟），
    queued / scheduled 我们要更早或接近。偏差的绝对值就是这段链路的观测开销。
    """
    pairs = (
        ("enqueued_ns", "queued_ns"),
        ("processing_start_ns", "scheduled_ns"),
        ("first_token_ns", "first_token_ns"),
        ("finish_ns", "last_token_ns"),
    )
    out: dict[str, Any] = {}
    for mine, eng in pairs:
        a, b = ours.get(mine), theirs.get(eng)
        out[f"{mine}_minus_engine_{eng}"] = (
            None if a is None or b is None else round((a - b) / NS_PER_MS, 3)
        )
    return out


def alignment(ours: dict[str, Any], theirs: dict[str, Any]) -> dict[str, Any]:
    """两路逐段相减（ms）。用于 G0 的 <5 ms 判定，以及发现口径错误。"""
    keys = ("queue_wait_ms", "prefill_ms", "decode_span_ms", "ttft_ms", "e2e_ms")
    return {
        k: None if ours.get(k) is None or theirs.get(k) is None
        else round(ours[k] - theirs[k], 3)
        for k in keys
    }
