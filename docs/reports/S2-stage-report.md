# S2 阶段报告 — 组批两版：把批次边界从引擎手里拿回来

- 报告日期：2026-12-09
- 阶段：S2（11 天计划中的 D3）
- 门禁：**G2 通过**，tag `g2`（提交 `46207d7`）；其后一个修复提交 `b086c59`（见 §7 第 7 条）
- 对应计划：`PLAN.md` §4 / §5 S2 六项
- 决策记录：`docs/adr/0003-client-lag-timing-point.md`（D-16 / D-17）；环境类见 `docs/adr/0001`
- 交付物索引：代码 `src/p1/service/{batcher,engine,app,config}.py`、`src/p1/run.py`；结果 `results/s2-smoke*/`、`results/cal-*/`

> 本文只记录**已经测到的东西**。拿不到的量写在 §8 `known_gaps`，不估算、不补 0。
> 每个数字都能追到某个 run 的 `summary.json`、库里的某一行，或某个脚本产物。

---

## 1. 一句话结论

服务层从"来一条交一条"变成"自己决定批次成员、整批原子提交"，**批次边界与引擎侧实际执行完全一致**：
8 个 run 共 **1,203 个批次**（其中 6 个 run 的 957 个已入库，smoke1/smoke2 早于账本、只能从服务端
trace 判），`scheduled_ts` 组内极差**全部恰为 0.000 ms**（不是"小于容差"，是逐位相等）。
验收 run `s2-smoke7` 上 `make accept` **10/10**、`make test` **72/72**、组批器自检 **50/50**。

这一阶段有三件事和计划写的不一样，都是被实测推翻后改的：

1. **交接单 §5 的 `asyncio.gather(add_request...)` 不成立**——12 次提交只有 1 次落进同一 step；
   改用 `pause_generation(mode="keep")` 冻结调度后 7/8 批极差为 0.000 ms。
2. **严格串行派发在数学上走不通**——`TTFT ≈ 批周期/2 + prefill ≈ 1.1 s`，与策略无关；
   且 `max_wait` 与它互斥（稳定条件要求 W ≥ 1.27 s）。改成自由槽位派发后 p95 从 1841 ms 降到 167 ms。
3. **token 预算在这套架构下不成为约束**——批大小受"同时释放的槽数"限制（最大 10 条），
   预算 16,384 从未触及，两版策略在现有参数下不可区分。这条是 S3 的主要风险。

另外查出并修掉了一个把所有人都骗过的测量 bug：`client_lag` 的 9.8 ms 尾部不是网络抖动，
是 `sent_ns` 记在了协程内部（测的是"任务被调度到"的延迟）。见 §4.7。

## 2. S2 要回答的问题与答案

| 问题 | 答案 | 证据 |
|---|---|---|
| 批次边界能由服务层掌握吗 | 能，但必须冻结调度。`gather` 不行 | §4.1，7 个 run 极差全 0.000 ms |
| 边界与引擎侧执行一致吗（G2） | 一致，1,203/1,203 批 | §5 |
| 组批的等待记在谁头上 | 服务侧。引擎侧排队从 559 ms 降到 1.6 ms | §4.3 |
| 两版策略有区别吗 | **在这套参数下没有**，因为预算不是约束 | §4.5 |
| 容量拐点在哪 | **5.5–5.9 rps**（D-13 的 4.0 rps 仍有余量） | §4.6 |
| KV 池能钉死吗 | 能，328 blocks = 20,992 token 可复现 | §4.2 |
| 测量本身可信吗 | 修了一个 bug 之后可信；开环误差 p99 11.4 ms | §4.7 |

## 3. 交付物

### 3.1 代码

| 路径 | 作用 |
|---|---|
| `src/p1/service/batcher.py` | **新增**。准入队列 + 自由槽位派发 + `max_wait` 定时器 + token 预算装箱 + 老化防饿死 |
| `src/p1/service/engine.py` | 新增 `add_batch()`（pause 屏障提交）与 `stream_collector()`（按 collector 读） |
| `src/p1/service/app.py` | dispatcher 换成组批器；`batch_id` 进 trace、done 事件与 SSE；`batches.jsonl` |
| `src/p1/service/config.py` | 新增 `policy` / `max_wait_ms` / `starvation_n` / `kv_cache_memory_bytes` |
| `src/p1/run.py` | 批次账本入库、warmup 填满一批、策略参数走 manifest、`arrival_lag` 汇总 |
| `src/p1/metrics/timing.py` | 新增 `arrival_lag_ms()`（与 `client_lag_ms` 并列的唯一出处） |
| `src/p1/loadgen/open.py` | `sent_ns` 计时点修正；`warmup` 改并发 |

### 3.2 配置

| 路径 | 内容 |
|---|---|
| `conf/service/pinned-kv.yaml` | `policy: fcfs` + `kv_cache_memory_bytes: 3095396352`（328 blocks = 20,992 token） |
| `conf/service/pinned-kv-budget.yaml` | 同上，只把 `policy` 换成 `budget` |
| `conf/runs/s2-smoke{1..7}-*.yaml` | 逐步验证的 7 份 manifest（每步一个 run_id，B.5） |
| `conf/runs/cal-{6,10,12,14}rps-*.yaml` | 到达率重标 + 两版对比 + 长输入，6 份 |

### 3.3 脚本（均可复跑）

| 脚本 | 复跑能验证什么 | 规模 |
|---|---|---|
| `scripts/s2_probe_barrier.py` | gather / pause / pause_fast 三种提交方式的单步率与开销 | 3 轮共 24 次整批提交（gather 12 / pause 8 / pause_fast 4） |
| `scripts/s2_probe_overlap.py` | 有请求在飞时提交新批，边界是否仍单 step、prefill 是否与 decode 混步 | 3 个场景 |
| `scripts/s2_verify_batcher.py` | 组批策略与记账（槽位、max_wait、装箱、老化、passthrough） | **50 项** |
| `scripts/s2_check_boundary.py` | G2 判据：trace 版与库版双路，区分"不一致"与"判不了" | 逐批 |

自动化判据合计：**72（S1 继承）+ 50（组批器）+ 10（G1 验收）= 132 项**，全部无 GPU 可复跑。

## 4. 实测结果

### 4.1 探针 1：`gather` 被证伪，`pause` 成立

15 条整批提交，重复 12 次：

| 提交方式 | 单步批 | 拆步形态 | 极差 | 自身开销 |
|---|---|---|---|---|
| `gather` | **1/12** | `[8,7] [9,6] [12,3] [14,1] [13,2] [11,4]…` | 11.6–14.3 ms | 3–7 ms |
| `pause`（公开接口） | 7/8 | 仅长批 1 次（KV 不足，见 §4.2） | **0.000 ms** | 21.0–21.3 ms |
| `pause_fast`（底层协程） | 3/3 短批 | — | **0.000 ms** | **1.1–1.6 ms** |

根因在引擎侧源码，不是玄学：`vllm/v1/engine/core.py:1820` 的 `_process_input_queue`
收到**第一条**消息就退出阻塞等待，随后只排空"那一刻已在队列里"的消息就 `step()`；
而 15 次 `add_request` 是一条条流进去的（gather 本身耗时 3–7 ms），引擎在中间就开步了。

**判据侧的一个副产品**：`scheduled_ts` 在 `core/sched/scheduler.py:760` 每个 step 只取一次
（`time.monotonic()`），同 step 的请求共用同一个浮点值。所以"同 step"应当表现为**逐位相等**，
而不是"极差 < 2 ms"。探针因此把"组内唯一值数 == 1"作为硬判据，2 ms 只作兜底。

`pause` 的开销差在公开封装里的一句 `await asyncio.sleep(0.02)`——占 21 ms 的 95%。
改用 `engine_core.pause_generation_async` 后降到 1.1–1.6 ms/批。
代价是用了内部接口：失败时降级为普通 `gather` 并把原因写进批次 `notes`（不静默）。

### 4.2 KV 池同配置两次跑差 4 倍

| 轮次 | KV 池 | 15×1010 长批结果 |
|---|---|---|
| 第 2 轮 | **20,992 token**（328 blocks） | `[15]` 单步，极差 0.000 ms |
| 第 3 轮 | **5,120 token**（80 blocks） | `[4,4,4,3]` 四波串行，极差 **6.8 s** |

同一台机器、相隔 2 分钟、配置一字未改。15×1010 = 15,150 token 在 5,120 的池里物理装不进一批，
看上去像"屏障失效"，实际是容量不足。PLAN §3 记的是"两次差 16%"，实测是 4 倍。

处置：新增 `conf/service/pinned-kv.yaml`，`kv_cache_memory_bytes = 3,095,396,352 B`
（328 blocks × 9,437,184 B），与 S0/S1 记录的 20,992 token 逐位对齐。此后 **5 个 run 的 KV 池
全部是 20,992**，`/info` 可查。

### 4.3 派发模型：串行在数学上走不通

严格串行（一批跑完才交下一批）是 barrier 的直觉实现，实测：

| | 批数 | 批大小 | 批时长 p50 | 吞吐 | `queue_wait` p50 | TTFT p95 |
|---|---|---|---|---|---|---|
| 串行（smoke1） | 39 | 1–11（均值 5.46） | 1.56 s | 3.45 rps | 752 ms | **1841 ms** |
| 自由槽位（smoke2） | 207 | 1–2（均值 1.03） | — | — | 37 ms | **167 ms** |

串行下系统自平衡在"等上一批跑完"：吞吐 3.45 rps 恰好等于到达率，`TTFT ≈ 批周期/2 + prefill`，
**与策略参数无关**。更要命的是它与 `max_wait` 互斥：批大小 ≈ `1 + λW`，要吞吐不塌必须
`W ≥ T − 1/λ`，代入 λ=3.5、T=1.56 得 **W ≥ 1.27 s**——预注册的 50 ms 会把容量压到 0.73 rps。

改成自由槽位（`max_num_seqs − 在飞数 ≥ 批内条数` 才提交）后，线程不再串行。
担心的"prefill 与 decode 混步"经验证不存在：

| 场景 | step 数 | 极差 | 新批 prefill | 混步 |
|---|---|---|---|---|
| 空引擎 + 5 条（对照） | 1 | 0.000 ms | 143.6 ms | 否 |
| 10 在飞 + 5 新（满 15） | 1 | 0.000 ms | **150.3 ms** | **否**（0/1500 个在飞输出落在 prefill 窗内） |
| 8 在飞 + 5 新（13/15） | 1 | 0.000 ms | 140.8 ms | 否 |

`enable_chunked_prefill=False` 时引擎不会把 prefill 与 decode 放进同一个 step，
所以重叠派发既不破坏边界、也不污染 prefill——满 15 时 prefill 只多 6.7 ms（+4.7%）。

**等待的所有权因此翻转**，这是 D6 想要的效果：

| | 服务侧 `queue_wait` p50 | 引擎侧 `queue_wait` max |
|---|---|---|
| S1 passthrough（n-s101） | 0.071 ms | **559 ms** |
| S2 fcfs（smoke3） | **42.9 ms** | 1.5 ms |

### 4.4 `max_wait` 的代价与收益

| | 批数 | 均值 | fill_ratio | `queue_wait` p50 | TTFT p95 | prefill p50 |
|---|---|---|---|---|---|---|
| W=0（smoke3） | 205 | 1.03 | 0.069 | 42.9 ms | 184.8 ms | 77.6 ms |
| W=50（smoke4） | 181 | 1.17 | 0.078 | 91.1 ms | **238.8 ms** | 79.3 ms |

`max_wait_ms` 的 p50 从 0.08 跳到 **50.5 ms**，是定时器的直接签名。代价是 TTFT +54 ms，
换来批大小 +0.14 条——**每 1 毫秒延迟换 0.0026 条批**。在 3.5 rps 这个欠载点上，
组批的账算不过来；它只可能在饱和区有意义。

prefill 77.6 → 79.3 ms 基本不动，说明屏障给出的仍是干净 prefill。

### 4.5 token 预算不成为约束（S3 的主要风险）

`max_num_batched_tokens = 16,384` 是第二道闸。实测：

| 档 | 批内 token 最大 | 预算 | 跳过 | 老化置顶 | 强制单发 |
|---|---|---|---|---|---|
| short（202 tok） | **1,414** | 16,384 | 0 | 0 | 0 |
| long（1000–1200 tok） | **11,524** | 16,384 | 0 | 0 | 0 |

即便专门加跑一份长输入 manifest 想把预算顶满，批最大也只到 10 条（15×1100 ≈ 16,500 才够），
**仍然够不着 16,384**。原因是结构性的：barrier 要求整批原子提交，批大小不能超过"此刻空着的槽数"，
而满负载时槽是一个个释放的，批就被压在 1–10 条。**批大小由空槽释放的同步性决定，不由 token 预算决定。**

12 rps 下的两版对比（唯一可比的饱和点）：

| run | 批数 | 均值 | TTFT p95 | 边界 |
|---|---|---|---|---|
| fcfs | 111 | 2.13 | 18,568 ms | 126/126 PASS |
| budget | 96 | 2.46 | 19,068 ms | 111/111 PASS |

差 2.7%，方向不稳定（长档跑的是 budget，p95 36,373 ms，无法与 fcfs 对照）。
**结论：在现有参数下两版不可区分。** 这不是实现问题——装箱、跳过、老化的 13 项判据全部 PASS，
是负载与容量上限让这道闸门形同虚设。G3 要求"两策略 P95 差 > 20%"，照现在跑十二组拿不到。

### 4.6 到达率重标：容量 5.5–5.9 rps

D-13 的 0.5 / 3.5 / 4.0 是在 S0 旧配置（缓存开关全开、预算 2048、KV 26,624）下标定的。
在最终配置下重标，**用"首提交→末完成"窗口算吞吐**（用 `n/完工时长` 会被启动与排空尾巴污染，
我先踩了一次，得出 3.77 rps 的错误结论）：

| run | 到达率 | 吞吐 | 在飞均值/峰值 | TTFT p50 | TTFT p95 |
|---|---|---|---|---|---|
| smoke3 | 3.5 | 3.45（到达受限） | 6.8 / 15 | 122 ms | 185 ms |
| cal-6 | 6 | **5.4** | 12.8 / 15 | 746 ms | 1,251 ms |
| cal-14 | 14 | **5.88** | 13.7 / 15 | 14,355 ms | 25,542 ms |

在飞已经顶到 15，引擎侧排队却始终 0.7–0.8 ms——**饱和的是服务侧，不是引擎**。
容量 ≈ 15 / 2.4 s ≈ 6 rps。D-13 的 high=4.0 仍在容量以内，三档需要整体上移到 2 / 5 / 7 量级。

### 4.7 `client_lag` 的 9.8 ms 是测量 bug，不是网络

这是本阶段最值得记的一件事，因为**第一次归因是错的**。

现象：四个 fcfs run 的 `client_lag` 尾部逐条重合（t = 3.45 / 7.96 / 13.17 / 22.19 / 34.59 / 44.54 / 57.96 s），
`max` 恒定在 9.767–9.796 ms，而 passthrough 的 n-s101 一条都没有（max 1.366）。
`make accept` 因此卡在 G1-2（p99 5.347 ms > 5 ms）。

第一次归因：`max ≈ 9.79 ms` 恰好等于 D-15 的自旋窗 10 ms，判断为 sleep 过冲吃穿窗口。
按此把自旋改到 20 ms，**P99 反而涨到 15.887 ms**，假设当场被证伪。

真因：`sent_ns` 记在 `_one()` 协程内部第一行，而 `run()` 是 `create_task` 之后立刻去等下一个到达时刻。
于是它测的是"这个任务多久之后才被事件循环调起"，组批服务下同时有 ~7 条 SSE 流在读，
这个差值就涨到 9.8 ms；而**自旋越久积压越多**，所以加宽窗口帮倒忙。两个现象由此自洽。

修法：把记点移到 `create_task` 之前（`_one` 内保留兜底分支），自旋窗退回 D-15 的 10 ms。
P99 从 5.347 降到 **0.035 ms**。

修好之后又补了一件事：`sent_ns` 在 `client.stream()` 之前，建连与 accept 都不在里面，
而 PLAN §7 给 `client_lag` 写的原式是 `arrived_at − planned_at`。实测差额不小：

| 指标 | p50 | p95 | p99 | max |
|---|---|---|---|---|
| `client_lag`（发车 − 计划） | 0.012 | 0.016 | **0.037** | 0.078 |
| `arrival_lag`（服务端收到 − 计划） | 0.974 | 1.982 | **11.234** | 11.388 |

（s2-smoke7，n=187，单位 ms）

11.2 ms 对 286 ms 的到达间隔是 **3.9% 的开环误差**。只报 0.035 ms 会把开环精度说好一个数量级，
所以 `arrival_lag_ms()` 收进 `timing.py`（B.8 唯一出处），summary 里两者并列。
**G1-2 仍判 `client_lag`**——它是 S1 预注册的判据，换指标等于换门禁。

### 4.8 批次账本

`s2-smoke7`：182 个批次、212 条请求全部带 `batch_id`，join 检查全为 0：

| 检查 | 结果 |
|---|---|
| 有 `batch_id` 但 join 不上 batches 的请求 | 0 |
| `n_seqs` 与实际 join 条数不一致的批 | 0 |
| 孤儿批（无请求指向） | 0 |
| warmup 批 | 1 个、`n_seqs=15`（不入账本、不入统计） |

## 5. G2 判据与验收

**判据**（交接单 §8 预注册）：同批 `scheduled_ts` 极差 < 2 ms、|scheduled − submit| < 5 ms、
整批同一 step（唯一值数 == 1）。

| run | 批次 | 单 step | 极差 max | \|sched−submit\| max | 来源 |
|---|---|---|---|---|---|
| s2-smoke1（串行） | 39 | 39/39 | 0.000 ms | 0.829 ms | trace |
| s2-smoke2（自由槽位） | 207 | 207/207 | 0.000 ms | — | trace |
| s2-smoke3（W=0 + ledger） | 205 | 205/205 | 0.000 ms | 1.265 ms | 库 |
| s2-smoke4（W=50） | 181 | 181/181 | 0.000 ms | 1.397 ms | 库 |
| s2-smoke6（计时点修正） | 182 | 182/182 | 0.000 ms | 2.513 ms | 库 |
| s2-smoke7（warmup 并发） | 182 | 182/182 | 0.000 ms | 1.233 ms | 库 |
| cal-12 fcfs / budget | 111 / 96 | 111/111、96/96 | 0.000 ms | 1.089 / 1.291 ms | 库 |

smoke1/smoke2 跑在 batch ledger 落库（第 4 步）之前，`batches` 表里没有它们的行，只能拿服务端
trace 的 `batches.jsonl` 判——两条路读的是同一批事实，但"入库后还能不能 join"只有后 6 个 run 能证。

合计 **1,203 个批次，1,203 个单 step，极差全部恰为 0.000 ms**。
这不是"落在容差内"，而是同 step 共用同一个时间戳的必然结果——
容差只在时钟域混用或计时点漂移时才会起作用，本阶段没有触发。

**验收 run**：`s2-smoke7-fcfs-w50-s101`

| 判据 | 结果 |
|---|---|
| `make accept` | **10/10 PASS**（G1-2：client_lag p99 0.037 ms，n=212） |
| `make test` | 72/72 |
| 组批器自检 | 50/50 |
| 边界 | 182/182，极差全 0.000 ms |
| `make replay` | REPLAY OK（`46ce2dd7…`） |

`g2` tag 指向 `46207d7`（smoke6 那次验收）。其后 `b086c59` 修了 warmup 并发化（§7 第 7 条），
对 G2 判据无影响，但 main 比 tag 多这一个提交。

## 6. 决策记录

| # | 决策 | 一句话理由 | 详见 |
|---|---|---|---|
| — | barrier 用 `pause_generation(mode="keep")`，不用 `gather` | gather 12 次只有 1 次单 step，根因在输入队列的取法 | §4.1 |
| — | 派发改**自由槽位**，不串行 | 串行下 TTFT ≈ 批周期/2，且与 max_wait 互斥 | §4.3 |
| — | KV 池钉死 3,095,396,352 B | 同配置两次跑差 4 倍，批上限不能是观测量 | §4.2 |
| — | 策略参数走 `manifest.policy_config`，不进服务配置 | 进服务配置会躲过 manifest 哈希，等于留"跑完再调"的后门 | §3.2 |
| — | `policy` 不进 manifest 覆盖，单开 `pinned-kv-budget.yaml` | policy 要能被 conf 哈希追到，覆盖它会让哈希与实跑脱钩 | §3.2 |
| **D-16** | `sent_ns` 记在发车决策处 | 记在协程内部测的是调度延迟，不是发车延迟 | ADR 0003 |
| **D-17** | `client_lag` 与 `arrival_lag` 并列报 | 前者 0.035 ms、后者 11.2 ms，只报前者会把开环精度说好 10 倍 | ADR 0003 |

## 7. 踩过的坑与修法

| # | 现象 | 根因 | 修法 |
|---|---|---|---|
| 1 | 15 条 gather 提交被拆成 `[8,7]` | 引擎收到第一条就退出阻塞等待并 step | 改 pause 屏障（§4.1） |
| 2 | 长批被拆 4 波、极差 6.8 s | KV 池 20,992 → 5,120，同配置漂 4 倍 | 钉死 `kv_cache_memory_bytes`（§4.2） |
| 3 | 串行派发 TTFT p95 1841 ms | 吞吐=到达率，系统自平衡在批周期上 | 改自由槽位（§4.3） |
| 4 | 自检发现 passthrough 吞请求 | `_collect` 一次取 15 条、只提交第 1 条 | passthrough 单取一条 |
| 5 | `make accept` 一直在验旧 run | `latest_finished` 按 `started_ns` 排序，而它是 per-VM 单调钟，WSL 重启归零（库里 smoke2=467 s、smoke3=71.7 s 倒挂） | 改 `ORDER BY rowid` |
| 6 | `client_lag` 恒有 9.8 ms 尾巴 | `sent_ns` 记在协程内，测的是调度延迟；自旋越久越糟 | 记点前移（§4.7） |
| 7 | "warmup 填满一批"实际是 15 次 batch=1 | `lg.warmup` 是 `for` 循环里逐条 `await` | 改 `asyncio.gather` 并发；验证 trace 只多 1 个 15 条的批 |
| 8 | 库版边界校验报"212 条全缺 scheduled_ts" | requests 表列名是 `engine_metrics_json`，脚本读 `engine_metrics_s` | 显式换载体 |
| 9 | 过载 run 的边界被判 FAIL | `still_queued` 的请求没有引擎时间点，本来就判不了 | 区分"判不了"与"不一致"，单独计数 |
| 10 | shell 里 `\n` 变成 `/n`、`$VAR` 变成空 | Git Bash → wsl.exe 的中间层会做路径/变量处理 | 写字面路径、用 `chr(10).join` 拼文件 |

## 8. known_gaps（S2 结束时仍未做到 / 有口径限制）

1. **两版策略不可区分**：批大小受空槽释放同步性限制（最大 10 条），预算 16,384 从未触及。
   G3 的"P95 差 > 20%"在现有参数下拿不到。要么抬 `max_wait` 让批变大，要么加长输入把预算做小——
   两条都会改变延迟，属实验设计决策，S2 没自行决定。
2. **批大小与填充率极低**：mean 1.16、fill_ratio 0.078。3.5 rps 下准入队列几乎总是空的，
   "组批"在欠载区无从发生。`batch ≈ λW`，50 ms 只能凑出 1.2 条。
3. **`arrival_lag` p99 11.2 ms**：每请求新建 TCP 连接（`max_keepalive_connections=0` 是刻意的），
   建连 + accept 占了全部。对 286 ms 的到达间隔是 3.9%，是开环精度的真实上限。
4. **`batch_id` 在未完成请求上丢失**：它随 SSE `done` 事件回传，`still_queued` 的请求收不到，
   库里那批就成了"无请求指向的空批"。过载 run（长档 142/262 条未完成）会显形。
5. **屏障在饱和期有 ~10% 的时间税**：`pause_ms` 从空载 1 ms 涨到 ~50 ms（等一个 decode step），
   99 批 × 52 ms 约占窗口的 1/10。这条会压低吞吐上限，S3 报吞吐时必须说明。
6. **历史 `client_lag` 跨口径不可比**：n-s101（1.171 ms）与 smoke1–5 都含协程调度延迟，
   不能与 smoke6/7 直接比。
7. **单 seed、单次运行**：S2 的 run 全部是 seed 101、单次，只用于验证机制，不做统计推断。
8. **服务与负载器同机、未绑核**（继承 S1 §8 第 2 条），会影响 `client_lag` 与吞吐。
9. **`pause_fast` 依赖引擎内部接口**：`engine_core.pause_generation_async` 不在公开 API 里，
   vLLM 升级可能破。失败时会降级为普通 gather 并把原因写进批次 `notes`，不会静默。
10. **未做多策略组合扫描**：`max_wait × starvation_n × 到达率` 的三维空间只各取了一个点。

## 9. 复现方式

```bash
cd /mnt/d/AIOps

# 1) 纯 CPU 自检（约 3 分钟）
make test                                    # 72 项
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py   # 50 项

# 2) 边界判据（读库，不占 GPU）
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_check_boundary.py \
    --run-id s2-smoke7-fcfs-w50-s101         # 应 182/182 PASS

# 3) 验收（读库与产物）
make accept RUN_ID=s2-smoke7-fcfs-w50-s101   # 应 10/10 PASS

# 4) 探针（需要 GPU，各约 1 分钟）
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_probe_barrier.py \
    --config conf/service/pinned-kv.yaml
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_probe_overlap.py \
    --config conf/service/pinned-kv.yaml

# 5) 重跑一个 run（run_id 已占，必须改 manifest 换 id）
make run MANIFEST=conf/runs/s2-smoke7-fcfs-w50-s101.yaml
```

## 10. 对后续阶段的影响

| 阶段 | S2 留给它的东西 |
|---|---|
| S3 | 到达率三档要上移到 2/5/7（容量 5.5–5.9）；**两版不可区分是首要风险**，必须先定 `max_wait` 档位或改输入长度；KV 已钉死、屏障税 ~10% 要写进吞吐结论 |
| S4 | "是否排队"现在看**服务侧** `queue_wait`（与 S1 结论相反）；`arrival_lag` 11 ms 会抬高告警判据的噪声底 |
| S5 | 混叠对齐必须用同一窗口口径，且 `client_lag` 只在同口径内可比 |
| S6 | 处置"长请求单独排队"已有现成落点：`_pack` 的跳过 + 老化逻辑 |
| S8 | §5 的 1,203 批表可直接做"逐批边界对齐"的证据图；§4.7 的证伪过程是"误诊案例"的素材 |

## 11. 下一步

S3 主实验。开工前必须先定两件事：

1. **到达率三档**：容量 5.5–5.9 rps，建议 2 / 5 / 7（欠载 / 临界 / 饱和）；
2. **让两版真的分开**：`max_wait` 取几档（50 / 200 / 500 ms），或把输入加长到接近
   `max_model_len=2048`——前者用延迟换批大小，后者让 token 预算真正成为约束。

这两条不定，十二组会跑成两条重合的曲线。
