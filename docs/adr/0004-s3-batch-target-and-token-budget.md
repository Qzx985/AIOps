# ADR 0004 — S3 的两根杠杆：攒批目标，与 token 预算从引擎闸门解耦

- 日期：2026-12-09
- 状态：已生效（S3 开工，pilot 之前）
- 相关：`PLAN.md` §5 S3 / §6 矩阵 / §7 统计口径、`AGENT.md` B.5 / B.10 / B.17、
  `docs/handoff/S3-handoff.md` §5 / §6、`docs/adr/0001`（D-11）、`conf/g3.yaml`
- 代码：`src/p1/service/{batcher,config,app}.py`、`src/p1/run.py`、`scripts/s2_verify_batcher.py`

S2 留下的首要风险是一句话：**批大小卡在 1–3 条，token 预算 16,384 从未被触及，
所以 fcfs 与 budget 在实现上是同一台机器**。照现在的参数跑 12 组，会得到两条重合的曲线，
G3 的"P95 差 > 20%"直接判负。本文记录怎么把它拆开、代价是什么、以及判定口径怎么定。

---

## 1. 问题：批大小是个不动点

S2 的实测（报告 §4.5）：3.5 rps 下批大小均值 1.16，12 rps 下 2.13（fcfs）/ 2.46（budget），
批内 token 最大 1,414（short）/ 11,524（long），**预算是 16,384**。两版在 12 rps 的
P95 TTFT 是 18,568 vs 19,068 ms（差 2.7%，方向不稳定）。

机制不是实现 bug，是结构性的：

- 批内条数 = **提交那一刻的空槽数**；
- 空槽是上一批完成时**一个个**腾出来的；
- 于是批大小近似自我复制：冷启动时队列空，第一批 1 条，之后就一直 1–3 条。

`max_wait` 救不了它：饱和时准入队列本来就是满的，"等填充"没有意义，
限制来自空槽而不是队列长度。S2 §4.4 已经量过这笔账——每 1 ms 延迟换 0.0026 条批。

## 2. D-18 攒批目标 `batch_target`

**语义**：`batch_target = N` 表示组批器要**等到至少 N 个空槽**才发车；`N = 1` 是 S2 原行为
（有 1 个空槽就发，批大小 = 那一刻的空槽数）。

**实现**（`batcher.py::_collect`）：把 `while free_slots() <= 0` 换成 `while free_slots() < N`，
`limit` 从 `free_slots()` 换成 `min(free_slots(), N)`。N=1 时两式逐字退化为原行为，
S2 的 50 项自检一项不改也必须全过——这是"默认值不许悄悄改变历史语义"的硬约束。

**必须预注册**：`manifest.policy_config.batch_target`。漏写会静默退回 N=1（两版直接重合），
所以 `check_env` 把它列为 fcfs/budget 的必填项；越界（`N > max_num_seqs`）直接拒绝——
空槽数永远到不了 N，组批器会**永久阻塞**且不报错，这是最坏的一种失败。

**代价（必须如实写进结论）**：等 N 个空槽意味着在飞数在 `[max_num_seqs−N, max_num_seqs]`
之间摆动、均值低于上限。**有效并发下降 → 容量下降**。这不是免费的，
所以三档到达率必须在 pilot 之后按实测容量重标（见 §6）。

## 3. D-19 token 预算与引擎闸门解耦

**原状**：`app.py` 里 `token_budget=cfg.max_num_batched_tokens`——组批器的预算
**就是**引擎的单步预算（16,384）。于是"预算"这个策略参数实际上不存在，
budget 与 fcfs 只在装箱代码路径上有区别，数值上完全等价。

**照交接单 §6 方案 B 直接做的后果**（否决）：

1. 降 `max_num_batched_tokens` 是**改引擎配置**，按 A.3 属新实验组，KV 池与启动行为要重测；
2. 更致命：它同时约束 fcfs。fcfs 不看预算，会按空槽数装 8 条长请求
   （8 × 1,100 ≈ 8,800 token）；若引擎单步预算被降到 4,096，这一批会被拆成两个 step，
   **G2 的"整批同一 step"当场失效**，屏障语义跟着塌。

**决定**：把预算做成**组批器自己的策略参数**，引擎的 `max_num_batched_tokens` 退回
"安全上限"的角色：

- `manifest.policy_config.token_budget` → `--token-budget` → `cfg.token_budget` → `BarrierBatcher.token_budget`；
- 未给时取引擎上限（S2 行为，向后兼容）；
- `app.py` 断言 `token_budget ≤ max_num_batched_tokens`：超了就会被拆步，宁可启动失败；
- budget 臂必须显式预注册 `token_budget`（不写就等于"预算不成为约束"，白跑）。

**为什么不违反 D-11**：D-11 要求"引擎单步预算必须显式设定，且批上限不能由配置假象决定"。
现在引擎仍是 16,384（显式、可复现），而**批上限由服务层策略决定**——这正是 D6
"组批权在服务层"的本意。改的是"谁来定批大小"，不是"引擎允许多少"。

**取值 2,048 的理由**：`enable_chunked_prefill=False` 时引擎要求单步预算 ≥ `max_model_len`
= 2,048，所以 2,048 是**不改引擎配置前提下最紧的预算**。mixed 档（202 与 1,010–1,212 各半，
均值 ≈ 650）下装 3 条（1,950 token），fcfs 装 8 条（≈ 5,200）——批大小差 2.7 倍，
是结构性差异，不是噪声。

## 4. D-20 "CI 不重叠"的口径

矩阵是单 seed（PLAN §6），每个条件只有一个 run——**跨 run 的抽样方差不存在**，
不是样本少，是没有第二个样本。所以 CI 只能来自单 run 内请求之间的重采样：

- **block bootstrap**，块长 = 一个批周期（`batches.submit_ns` 相邻间隔中位数 × 到达率），
  重采样 1,000 次，percentile 法取 95% 区间；
- 不用 iid bootstrap：同批请求共享 `processing_start` 与批内最长请求的尾效应，
  iid 会把区间做窄；
- **只在稳态窗口算**（`[load_t0 + discard_start_s, ∞)`）；
- **λ > 容量的点不参与 G3 判定**：那里 TTFT 非平稳（队列线性增长），P95 随观测时长漂移，
  bootstrap 区间没有统计意义。这类点只报"发散"，并记"两版容量不同"。

参数固化在 `conf/g3.yaml`（预注册，先 commit 再跑）。

## 5. D-21 run 时长与窗口

- `duration_s = 90`（原 60）。理由：2 rps 档 60 s 只有约 120 条，扣掉冷启动窗口后
  P95 实际由第 5 大值决定，抖得没法判 CI；90 s 把它推到约 164 条。12 组多花约 6 min 机时。
- `discard_start_s = ceil(max_num_seqs / λ)`：2 rps → 8 s、5 → 3 s、7 → 3 s。
  **规则不变**（PLAN §7 v2：N 只由 cap/λ 推出，不按结果调），
  只是 λ 变了所以值跟着变，逐 run 写进 manifest 并随哈希落库。

## 6. 已知风险与代价

| # | 风险 | 处置 |
|---|---|---|
| 1 | `batch_target` 压低容量，7 rps 可能整段落在过载平台 | pilot 先量两版容量，按 `conf/g3.yaml::design.rates_rule` 重标三档 |
| 2 | short 档 8×202=1,616 < 2,048，预算仍咬不住 | 预计 short 组无分离；如实报，G3 靠 mixed 档。不许为了让 short 分开把预算压到 2,048 以下（破 max_model_len） |
| 3 | 攒批把批做大后，屏障税（饱和时 ≈50 ms/批）占比变化 | 报吞吐时必须说明；`batches.timing.pause_ms` 已在账本里 |
| 4 | 单 seed，G3 只证明"这个条件下可分" | 不外推到别的 seed；S7 holdout 才验外推 |
| 5 | 批变大 → 单批 prefill token 变多 → prefill 段变长（这是"批大"的必然代价，不是 bug） | 曲线里 prefill 与 queue_wait 分列，不许只看 TTFT |

## 7. 验证

- `make test` **72/72**（回归，未改 S1 语义）；
- `scripts/s2_verify_batcher.py` **61/61**（S2 的 50 项 + 新增 11 项：
  `batch_target` 6 项、预算解耦 4 项、账本留档 1 项）；
- `batch_target=1` 时 S2 的 50 项判据逐项仍过（默认值不改历史语义）；
- pilot（`s3-pilot-*`）待跑：确认两版真的分开、批大小到预期、容量实测值。
  **pilot 通过之前不写 12 份 `m-*` manifest**——那 12 个 run_id 每个只能跑一次。
