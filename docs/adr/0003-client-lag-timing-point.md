# ADR 0003 — `client_lag` 的计时点，与它和 `arrival_lag` 的分工

- 日期：2026-12-09
- 状态：已生效（S2 收尾）
- 相关：`AGENT.md` B.6 / B.8、`PLAN.md` §7、`src/p1/metrics/timing.py`、`src/p1/loadgen/open.py`、`docs/adr/0002`（D-15）

S2 收尾时 `make accept` 卡在 G1-2 上：`client_lag` P99 = 5.347 ms，越过 5 ms。
本文记录这个数是怎么来的、为什么它其实是测量 bug，以及为什么修好之后必须再加一个
`arrival_lag` 一起报——否则修好的那个数会把真实的开环误差遮住一个数量级。

---

## 1. 现象

| run | 策略 | client_lag p50 | p99 | max | >5 ms |
|---|---|---|---|---|---|
| n-s101 | passthrough | 0.037 | 1.171 | 1.366 | 0 |
| s2-smoke1 | fcfs 串行 | 0.038 | 3.845 | 9.789 | 2 |
| s2-smoke2 | fcfs 自由槽位 | 0.043 | 3.835 | 9.775 | 2 |
| s2-smoke3 | fcfs W=0 | 0.060 | 3.857 | 9.767 | 2 |
| s2-smoke4 | fcfs W=50 | 0.062 | **5.347** | 9.796 | 3 |

三个特征指向"系统性"而不是"抖动"：

1. `max` 在四个 fcfs run 里稳定落在 **9.767–9.796 ms**；
2. 超标请求的**时间位置逐条重合**（t = 3.45 / 7.96 / 13.17 / 22.19 / 34.59 / 44.54 / 57.96 s）——
   因为同 seed 的计划相同，而"慢"发生在计划的某些位置上；
3. passthrough 的 n-s101 一条都没有（max 1.366 ms）。

## 2. 第一次归因，以及它是错的

`max ≈ 9.79 ms` 恰好等于 D-15 定的自旋窗 10 ms，于是推断：组批服务下事件循环更忙，
`asyncio.sleep` 过冲从 ~7 ms 涨到 ~9.8 ms，把 10 ms 的余量吃穿。

按这个推断把自旋窗改到 20 ms（`spin_us=20_000`）复跑，**结果变差**：
P99 从 5.347 涨到 **15.887 ms**。假设被证伪。

## 3. 真因

`sent_ns` 原本记在 `_one()` 协程内部第一行：

```python
async def _one(self, client, item, res):
    res.sent_ns = now_ns()          # ← 协程被调度到才执行
    async with client.stream("POST", ...) as r:
```

而 `run()` 是 `create_task(_one(...))` 之后**立刻**去等下一个到达时刻。于是
`sent_ns` 测的不是"发车晚了多少"，而是"这个任务多久之后才被事件循环调起"。
组批服务下同时有 ~7 条 SSE 流在读，循环积压更多，这个差值就涨到 9.8 ms；
而**自旋越久积压越多**，所以加宽窗口是帮倒忙——两个现象由此自洽。

## 4. 决策

### D-16 `sent_ns` 记在发车决策处

`run()` 在 `create_task` 之前记 `res.sent_ns = now_ns()`；`_one()` 里只保留
"若为空则补记"的兜底分支。语义因此变成**"决定发车的时刻"**，与
`_wait_until()` 的精度（自旋后亚微秒）对齐。

自旋窗**维持 D-15 的 10 ms**，不改。ADR 0002 的结论仍然成立。

### D-17 同时报 `arrival_lag_ms`，且定义收进 `timing.py`

修好之后的数字是 P99 **0.035 ms**——好得可疑，因为 `sent_ns` 在 `client.stream()`
之前，建连与 accept 都不在里面。PLAN §7 给 `client_lag` 写的原式是
`arrived_at - planned_at`，与实现的 `sent - planned` 差着"建连 + accept + 网络"。

实测这个差额不小：

| 指标 | p50 | p95 | p99 | max |
|---|---|---|---|---|
| `client_lag`（发车 − 计划） | 0.012 | — | **0.035** | 3.769 |
| `arrival_lag`（服务端收到 − 计划） | 0.988 | 2.321 | **11.368** | 11.989 |

（s2-smoke6，n=187，单位 ms）

11.4 ms 对 286 ms 的到达间隔是 **4.0%** 的开环误差。只报 0.035 ms 会把开环精度
说好一个数量级，所以：

- `arrival_lag_ms()` 加进 `src/p1/metrics/timing.py`（B.8：派生量只许一处定义），
  `summary.arrival_lag_ms` 与 `summary.client_lag_ms` **并列**出现；
- **G1-2 仍判 `client_lag`**：它是 S1 预注册的判据，换指标等于换门禁；
  但报告里必须两者并列，并把 `arrival_lag` 的 p99 写进 known_gaps。

## 5. 影响与代价

- 历史 run 的 `client_lag` 含"协程调度延迟"，**不能与新 run 直接比**：
  n-s101 的 1.171 ms、smoke1–4 的 3.8–5.3 ms 都是旧口径。跨口径比较要在报告里标明。
- `sent_ns` 提前之后，`e2e_ms`（finish − arrived）不受影响（它用服务端时间点）。
- `arrival_lag` 暴露的 11.4 ms 来自**每请求新建 TCP 连接**（`max_keepalive_connections=0`
  是刻意的，避免连接复用把服务端状态带进到达时刻）。要压下去只能改连接策略，
  那会引入新的混淆，本阶段不动，如实记为 known_gap。

## 6. 验证

`s2-smoke6-fcfs-w50-s101`（参数与 smoke4 一字不差，只改了计时点）：

- `make accept` **10/10 PASS**（G1-2：p99 0.035 ms，n=212，max 3.769 ms）
- 边界 182/182 PASS，`scheduled_ts` 极差全为 0.000 ms
- `make test` 72/72、组批器自检 50/50
