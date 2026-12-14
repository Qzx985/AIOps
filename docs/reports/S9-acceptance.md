# S9 验收报告 — 任务书符合性复核与缺口补充

- 验收日期：2026-12-14
- 验收对象：`D:/AIOps` @ `d553275`（工作区另有本次验收新增的脚本/表/报告，未改 `src/` 与 `conf/`）
- 冻结基线：`freeze` = `795faf2`；判据 `conf/s6_v2.yaml`；阈值 `conf/slo_v3.yaml`
- 环境：WSL2 / Ubuntu，Python 3.12.16（`~/.venvs/p1`），vLLM 0.34.0，Qwen3-8B，RTX 3090 24 GB
- 复核方式：**只读**原观测库与 `results/`；没有新跑 GPU 实验，没有改写任何历史 run

---

## 0. 结论

### 0.1 一句话

**交付物齐全、链路可复现、每个数字能追回原始行；但"全部目标达成"不成立。**
按任务书"提交材料"验收：**可提交**。按研究目标验收：**部分达成**——调度、观测、检测/归因四条主线成立；
处置效果判据（G6）、holdout 分数（G7）、混叠对照的 P95 对齐三项未达成；其中前两项是 S8 已如实记录的结论，
第三项本次补了可达性证据（bootstrap 24.9%），仍不能改判为"对齐"。

本次验收另修了 1 个会让 G4 无法复算的评测缺陷，并补了 8 类任务书要求但报告里没有逐项落表的记录。

### 0.2 三项未达成（不是"补个表"能解决的）

| # | 未达成 | 实测 | 性质 |
|---|---|---|---|
| 1 | 处置效果验证（G6） | 处置后绝对 P95 227.8–232.4 ms（极差 2.0%），但故障段分母跨 run 差 2.3 倍；arrival 撤销 29.8%/36.8% > 25% | 判据缺陷 + 分母不稳，**不是处置无效的证据** |
| 2 | holdout 分数（G7） | 2/4 pass；`h-arrival` effect 偏 24.8%、`h-len` 偏 199.5% | 单 seed + 容差贴噪声，**不能声称"处置在 holdout 上无效"** |
| 3 | 两组故障 P95 接近 | 池化 562.1 vs 661.9，Δ=16.3% > 预注册 10%；pilot 4.6 rps 为 4.5% | 跨 seed 噪声大于容差；bootstrap 重复实验对齐概率仅 **24.9%** |

### 0.3 本次修的一个缺陷

`eval/s4_mttd.py` 在当前库上**直接崩溃**（`h-normal-s901` 的 `fault_onset_s=None` 被 `float()`），
且 `fault_runs()` 会扫描全部 42 份真值（把 `a-*`、`c-*`、`h-*` 都算进 9 组分母）。
修复：显式 `FORMAL_RUNS`（9 组）+ 跳过无 onset 的正常组。
修复后复算：检出 **9/9**、误报 **1/18（5.6%）**、MTTD **6/21/36 s**，与报告一致。

---

## 1. 验收复验（命令与实测）

| 命令 | 结果 | 说明 |
|---|---|---|
| `make test` | **288/288 PASS**（12 个脚本：21+33+18+25+30+23+22+24+24+10+44+14） | 纯 CPU；含 schema、writer、loadgen、注入、诊断、归因、账本、judge |
| `make accept RUN_ID=a-conc-s103` | **10/10 PASS** | 一条命令起停、manifest hash、同 seed 序列 hash、`client_lag` p99 0.044 ms、五段齐全、窗口对账 |
| 另抽验 `f-arrival-s101` / `f-len-s102` / `f-conc-s103` / `h-len-s901` | **各 10/10 PASS** | 三类故障与 holdout 的 G1 不是只在一个 run 上成立 |
| `make replay`（f-arrival-s101 / f-len-s102 / f-conc-s103） | **3/3 REPLAY OK** | 三类故障各一条命令重建序列 |
| `make inject FAULT=f-len SEED=104` | dry-run 正常 | 5 个整窗：pre 2 / straddle 1 / post 2；未写盘 |
| `make diag RUN_ID=f-len-s101` | dry-run 正常 | 6 条告警 → 2 个事件，受影响请求 4+2 条 |
| `make eval` | **2/4 pass，返回 1** | `h-conc`、`h-normal` 过；`h-arrival`、`h-len` fail（预期失败，不是脚本坏） |
| `eval/s4_mttd.py`（修复后） | 9/9 检出；1/18 误报；6/21/36 s | 见 §0.3 |
| `eval/s5_score.py` | **16/18 = 88.9%**；onset 前 0/1 | 与报告一致 |
| `git diff --stat freeze..HEAD -- src conf` | **空** | 冻结后实验代码与阈值未动；S9 新增只在 `scripts/`、`docs/`、`eval/` 与 `Makefile` |

> `make eval` 返回非 0 是设计：存在 fail 就返回 1。不要把退出码当"验收脚本坏了"。

---

## 2. 任务书逐条对照

状态：✅ 达成　⚠️ 部分达成（已补记录/分析）　❌ 未达成

### 编程任务

| # | 要求 | 证据 | 状态 |
|---|---|---|---|
| 1 | 长/短输入、到达率、长度分布、并发上限可调；保存配置/序列/种子；一条命令重放 | 短 202 tok、长 1,010–1,212 tok；1.2–14 rps；short/mixed/long；`/admin/limit`；manifest + `plan_sha256`；`make replay` 3/3 校验序列 hash，`make run MANIFEST=…` 一条命令重放整条（含相位/配置变更） | ✅ |
| 2 | 一次请求耗时；request_id 关联实例/模型/配置版本；五段时刻 | `requests` 五段原始 ns；`s9_single_request_trace.csv`；`s9_request_context.csv`（实例=host:port/pid、模型 revision、配置版本、生效并发） | ⚠️ 已补 |
| 3 | 按时间窗分长短统计 TTFT/等待/输出速率/成功率 | `s9_window_class_stats.csv`：573 行窗口×类，含 n、成功/拒绝/超时/仍排队、成功率、TTFT p50/p95、排队 p95、prefill p95、输出 tok/s | ⚠️ 已补 |
| 4 | 固定阈值告警 + 预设规则排查 | `conf/slo_v3.yaml` 3 条；9/9 检出；1/18 误报 | ✅ |
| 5 | 把负载变化考虑在内的检测/归因 | `src/p1/diag/attrib.py` + `rank.py`；协变量 rps/长占比/批大小/批 token/配置变更；16/18 | ✅ |
| 6 | 队列积压/响应慢/超时告警按事件合并 | 原实现只合并**同一规则**相邻窗；`s9_composite_events.py` 补跨规则层：19 个规则级事件头 → 10 个复合事件；三类同窗合并 selftest PASS | ⚠️ 已补 |
| 7 | 列出受影响请求、按可能性排序原因、支撑记录 | 原 evidence 1,366 个 request_id 全部 join；复合层 728 个去重请求 join 失败 0；`ranked_json` 逐项给分 | ✅ |
| 8 | 智能体指令、拟案、人工审核、执行、观察窗、可撤销 | `instruct/propose/gate/execute`；125 行账本；`approved` 是执行硬前置；undo 指针 | ✅ |
| 9 | 可选恢复旧配置/隔离长请求/调整容量 | 三类动作都实际用过：`restore_config` 19 提案、`isolate_long` 8、`resize_capacity` 4 | ✅ |
| 10 | 验证处置效果 | 处置后绝对 P95 稳定在 227.8–232.4，但 G6 判据两条 FAIL；见 §5 | ❌ |

### 核心代码

| # | 要求 | 证据 | 状态 |
|---|---|---|---|
| 11 | 模型前实现队列与组批；基线按到达顺序；改进按长度/Token 预算；最长等待 | `src/p1/service/batcher.py`；`fcfs` / `budget`；`batch_target=8`、`token_budget=2048`、`max_wait_ms=50` | ✅ |
| 12 | 保存每批 request_id、有效 token、填充长度、调度原因 | request_id 经 `requests.batch_id` join；`sum_prompt_tokens`=有效 token；vLLM paged attention 无静态 padding（0）；**原因未落库**，`s9_batch_schedule.csv` 按已记录字段反推并标注 `reconstructed` | ⚠️ |
| 13 | 选中批次真正送 GPU | G2 批边界与引擎 step 一致 182/182；同批提交极差 0.000 ms | ✅ |

### 实验设计

| # | 要求 | 证据 | 状态 |
|---|---|---|---|
| 14 | 2 种负载组成 × 2 策略 = 4 条件；每条件低/中/高 3 档 | 12 组 `m-short/mixed × fcfs/budget × 1.2/2.67/3.0`；另 3.4 补测 | ✅ |
| 15 | 同一时间表持续发；说明串行压测会低估排队 | 开环泊松 + `client_lag` p99 0.044 ms；`s9_closed_loop.csv` 量化：mixed 3.0 rps 单客户端上限 0.311 rps，仅为目标 9.65 分之一 | ⚠️ 已补 |
| 16 | 短 128 / 长 1,024 起步；固定输出；记录实际 token | 短 202（比建议长 58%，报告已声明偏差）、长 1,010–1,212；输出固定 64（15 条 warmup 探针用 8，单列不入统计）；实测 19,475 条 success 都是 64 token | ⚠️ 偏差已声明 |
| 17 | 到达率—P95 曲线（长短分开）；完成/秒、输出 token/秒、峰值显存 | 图 2、图 6；新增图 7（峰值显存）、`s9_throughput.csv` | ⚠️ 已补 |
| 18 | 预先规定短请求时延目标；按时完成数/秒；列出拒绝/超时/仍排队 | SLO 250 ms；3.0 rps：短 247/248=99.6%（2.906/秒）vs 混合 58/251=23.1%（0.682/秒）；`s9_failed_requests.csv` 871 条 | ⚠️ 已补 |
| 19 | 挑分开点，批记录与 GPU 时间线对齐；填充比例或实际 token+等待 | 3.0 rps mixed 点；`s3_gpu_align.json`、`artifacts/gpu_timeline/`；无 padding，改看实际 token/等待 | ✅ |
| 20 | 解释差异在等候/预填充/逐 token | 排队与 prefill 主导；3.0 mixed fcfs prefill p95 670 vs budget 425；窗口表逐窗可见 | ✅ |

### 对照实验

| # | 要求 | 证据 | 状态 |
|---|---|---|---|
| 21 | 并发不变加到达率；正常序列降并发；两组 P95 接近 | c-burst（2.67→4.6 rps）与 c-conc（15→8） | ✅ 设计成立 |
| 22 | 预注册允许差值；报实测差值与每窗 n | 容差 10%；池化 16.3% FAIL；`s9_alignment_windows.csv` 逐窗 n=27–76 | ❌ 未对齐 |
| 23 | 插入与延迟无关的配置更新；检查误判 | `token_budget` 在 fcfs 决策路径上不可达；6/6 执行、0 次误判 | ✅ |
| 24 | 用到达率/队列/生效配置解释；恢复流量或并发 | 报告 §4.6；`config_changes` 可追；撤销段成立性按类别分列 | ✅ |

### 样本、指标、案例、提交

| # | 要求 | 证据 | 状态 |
|---|---|---|---|
| 25 | 正常 + 三类故障；每类 ≥3 seed/参数；留一组最终测试 | 9 组 `f-*`（101/102/103）；正常流量有 12 组负载参数；holdout 901 四组 | ✅ |
| 26 | 根因标签单独保存 | `eval/ground_truth/` 42 份；`src/p1/diag`、`agent` 不出现标签字段 | ✅ |
| 27 | 简单规则 vs 改进方法；MTTD/误报/根因正确数 | `s9_method_compare.csv`：基线 3/18（16.7%）、敏感性变体 6/18（33.3%）、改进 16/18（88.9%）；检测同为 9/9、1/18、6/21/36 s | ⚠️ 已补 |
| 28 | 同一批请求比较处置前后 P95/成功率/完成数；拒绝如何计 | 报告 §5；12 组主实验 100% success，成功率/完成数无区分力；`a-len-p` 有 90 拒绝 + 70 仍排队，`s9_outcomes.csv` 按提交数计分母 | ⚠️ |
| 29 | 一次误诊或拿掉关键观测，说明再查什么 | `f-conc-s102` w4：`primary_cause` 空，`config_lowered_recent` 只看 15 s；再查"当前生效配置值"即可分开 | ✅ |
| 30 | 故障/操作/恢复记入实例档案 | `docs/reports/S8-incident-table.md`、`s8_incidents.csv`、`s8_actions.csv` | ✅ |
| 31 | 源码/依赖/数据许可/生成方法；README 命令 | README；无外部数据集，合成 prompt 池；Qwen3-8B Apache-2.0 | ✅ |
| 32 | 系统目标、依赖、算法/接口 | 报告 §1–§2；`/info`、`/generate`、`/admin/*`、batcher/judge 接口 | ✅ |
| 33 | 同一测试集基线 vs 改进；原始计数与汇总 | 12 组同 seed 同序列；报告 §3.2 原始表 | ✅ |
| 34 | 一次判断错误/记录不足的实验 | `f-conc-s102` w4；报告 §4.5 | ✅ |
| 35 | 逐事件表 + 完整调查记录 | 181 行事件、125 行账本；3 个调查记录 | ✅ |
| 36 | 开发/最终测试划分；三程序字段可见性 | 73 开发 / 4 测试；附录 B/C | ✅ |
| 37 | 小组分工 | 报告 §8.1（个人作业） | ✅ |

---

## 3. 本次补充产物

全部由 `make s9` 一键重生成，只读 `p1.db` / `results/` / `artifacts/`，不写库、不改 `conf/`。

| 文件 | 行数 | 对应要求 |
|---|---|---|
| `docs/tables/s9_window_class_stats.csv` | 573 | 逐 15 s 窗 × 长短类：n、成功率、TTFT p50/p95、排队、prefill、输出 tok/s |
| `docs/tables/s9_outcomes.csv` | 76 | 每 run 的 success/rejected/timeout/still_queued/client_overflow |
| `docs/tables/s9_failed_requests.csv` | 871 | 逐条拒绝/超时/仍排队请求（含是否到过服务端） |
| `docs/tables/s9_single_request_trace.csv` | 1 | 一次请求的五段时刻 + 派生量 + 实例/模型/配置版本 |
| `docs/tables/s9_request_context.csv` | 309 | request_id → 实例、模型 revision、配置版本、生效并发 |
| `docs/tables/s9_batch_schedule.csv` | 393 | 逐批 request_id 列表、有效 token、填充 token、调度原因（反推） |
| `docs/tables/s9_batch_reason_summary.csv` | 4 | 按 run × 原因计数 |
| `docs/tables/s9_memory_peak.csv` | 51 | 每 run 峰值显存（200 ms 采样） |
| `docs/tables/s9_throughput.csv` | 75 | 完成/秒、按时完成/秒、输出 token/秒、峰值显存 |
| `docs/tables/s9_closed_loop.csv` | 12 | 开环到达率 vs 单客户端串行可达上限 |
| `docs/tables/s9_composite_events.csv` | 10 | 跨规则复合事件：规则、受影响请求数、原因排序 |
| `docs/tables/s9_composite_event_requests.csv` | 728 | 复合事件 → 去重 request_id（join 失败 0） |
| `docs/tables/s9_composite_event_causes.csv` | 40 | 复合事件 → 候选原因分数 |
| `docs/tables/s9_method_compare.csv` | 18 | 规则基线 vs 协变量归因逐事件 |
| `docs/tables/s9_alignment.csv` | 5 | 逐 seed、pilot、池化对齐与 bootstrap |
| `docs/tables/s9_alignment_windows.csv` | 18 | 两臂 × seed × 窗的 n 与 p95 |
| `docs/figs/fig7_memory.png` | — | 12 组主实验 + 2 组补测的峰值显存 |
| `eval/s9_method_compare.py` | — | 基线对比（唯一新增读真值的程序，位于 `eval/`） |
| `scripts/s9_acceptance.py`、`s9_composite_events.py`、`s9_alignment.py`、`s9_fig_memory.py` | — | 上述表的生成器 |

---

## 4. 关键补充结果

### 4.1 逐窗分类：差异发生在等候，不在逐 token（`m-mixed-fcfs-r3-s101`）

| 窗（s） | 类 | n | TTFT p95 | 排队 p95 | prefill p95 | 输出 tok/s p50 |
|---|---|---|---|---|---|---|
| 5–20 | short | 21 | 2,277.9 | 1,686.1 | 602.4 | 28.5 |
| 5–20 | long | 23 | 2,027.6 | 1,434.2 | 601.3 | 22.2 |
| 20–35 | short | 26 | 386.6 | 172.4 | 235.9 | 30.6 |
| 35–50 | short | 24 | 2,001.7 | 1,775.0 | 357.3 | 24.4 |
| 50–65 | short | 29 | 2,425.9 | 1,810.5 | 1,172.9 | 23.2 |
| 50–65 | long | 29 | 2,476.7 | 1,770.4 | 1,172.9 | 24.2 |
| 65–80 | short | 19 | 1,306.9 | 1,078.1 | 336.0 | 25.7 |

读法：TTFT 的窗内抬升与**排队 p95** 同向（1,775 / 1,810 ms），输出速率稳定在 23–31 tok/s。
逐 token 阶段没有变慢；差在"什么时候开始处理"和"批内 prefill 多大"。这正是报告 §3.3 的机制，
现在有了逐窗、分类、可复算的表。

### 4.2 一次请求的五段与版本关联（`a-conc-s103-00053`）

| 项 | 值 |
|---|---|
| 服务实例 | `127.0.0.1:8000/pid=746`（`service.log` 的 MainProcess pid） |
| 模型 / revision | `Qwen3-8B` / `b968826d9c46dd6066d109eabc6255188de91218` |
| 配置版本 / 生效并发 | `cfg:4049c03a09cf` / `max_num_seqs=15` |
| 到达 → 入队 | 374,217,254,488 → 374,217,610,773 ns（入队开销 0.36 ms） |
| 入队 → 开始处理 | 99.338 ms（**排队**） |
| 开始处理 → 首 token | 79.423 ms（**prefill**） |
| 首 token → 结束 | 35.3 tok/s，64 token，e2e 1,964.0 ms |
| TTFT | **179.117 ms** = 0.36 + 99.34 + 79.42 |

`a-conc-s103` 的 309 条请求全部能按到达时刻 join 到当时生效的配置版本：
初始 15 槽 59 条、故障段 8 槽 85 条、恢复 15 槽 78 条、撤销后 8 槽 87 条。
"实例/模型/配置版本"这条要求原本在 schema 里没有单列，现在用**日志 + summary + config_changes
时间线**补成了可复核的关联，而不是补一个假字段。

### 4.3 批次调度原因与有效 token

两臂在 G3 判定点（3.0 rps / mixed）共 393 批（全量 request→batch 映射本来就在
`requests.batch_id`，13,356 批；这里只列判定点两臂，便于逐批看原因）：

| 臂 | 批数 | 等满条数 | 等满预算 | 等满时间 | 最大批 token | 填充 token |
|---|---|---|---|---|---|---|
| fcfs | 189 | 1 | 0 | 188 | 5,464（8 条） | 0 |
| budget | 204 | 0 | 1 | 203 | 2,020（5 条） | 0 |

- 大多数批是 **max_wait 到期**发车，不是攒满 8 条——与报告"批均值 1.23–1.41"一致；
- fcfs 有一个 8 条 / 5,464 token 的批，直接越过 2,048 预算；budget 把最大批压到 2,020；
- 填充为 0：vLLM paged attention 没有静态 padding，任务书允许改看"实际处理 token + 等待"。

**限制**：冻结版 `batches.notes` 全为 NULL，原因没有在运行时落库。本表是从
`n_seqs / max_wait_ms / sum_prompt_tokens` 反推的（`reason_source=reconstructed`），
可复核但不是引擎自报值。要真正"保存调度原因"，需在 `batcher.py` 闭批处写 `notes`，
那是新代码版本 = 新实验组，本次不动冻结代码。

### 4.4 闭环压测会低估多少排队

单客户端"等上一个返回再发下一个"时，可持续到达率上限 = 1 / 平均端到端时延。

| 条件（3.0 rps） | 平均 e2e | 单客户端上限 | 目标 / 上限 | 平均排队 |
|---|---|---|---|---|
| short / fcfs | 1.752 s | 0.571 rps | 5.26× | 84.3 ms |
| short / budget | 1.752 s | 0.571 rps | 5.26× | 84.5 ms |
| mixed / fcfs | 3.218 s | 0.311 rps | **9.65×** | **441.3 ms** |
| mixed / budget | 3.250 s | 0.308 rps | **9.75×** | 437.4 ms |

也就是说：用串行客户端根本压不到 3.0 rps；它会自动退化成 ~0.31 rps，排队几乎不建立，
测出来的 TTFT 接近"单请求服务时间"，把 441 ms 的排队整段漏掉。这是任务书要求说明的"低估"，
现在有了数字，而不是一句"不要串行"。

### 4.5 跨规则事件合并：19 → 10

冻结版的 `event_key = run_id|rule_name`，只合并同一规则的相邻窗。按任务书"三类告警按事件合并"
补一层跨规则复合事件后：

- 正式 9 组：**19 个规则级事件头 → 10 个复合事件**（9 个真事件 + `f-len-s102` 的 1 个 onset 前误报窗）；
- 受影响请求去重后 **728 条**，全部 join 回 `requests`（失败 0）；
- 8/9 个真复合事件给出非空首选根因；`f-conc-s102` 仍为空（证据不足，诚实保留）；
- 同窗三类告警（队列积压/响应慢/超时）合并 selftest **PASS**。

另：正式 9 组零失败，所以 `error_rate_high` 一次没响。但在真实失败 pilot `a-len-p-s101`
（90 拒绝 + 70 仍排队）上只读 dry-run，`error_rate_high` 在 w3–w6 实测 **1.000**，
8 条告警合并成 3 个事件——第三类告警的实现是活的，只是正式数据没有失败场景。
该 dry-run **未写入证据库**；要把它变成正式数据，需要新跑一组"会产生超时/拒绝"的故障。

### 4.6 规则基线 vs 协变量归因

同一 18 个 onset 后事件、同一检测段：

| 方法 | 判对 | 正确率 | 空根因 |
|---|---|---|---|
| 规则直映射（队列积压→流量、首字尾延迟→批尾、失败→容量） | 3/18 | 16.7% | — |
| 规则直映射敏感性变体（首字延迟也归流量） | 6/18 | 33.3% | — |
| 协变量归因（改进） | **16/18** | **88.9%** | 2 |

检测段两者相同：9/9 检出、1/18 误报、MTTD 6/21/36 s。差别只在"症状一样、原因不同"时能不能分开：
`f-len` 与 `f-conc` 的队列积压看起来都像"流量大"，只有看长请求占比、批大小、生效配置才能分开。
这就是改进方法的价值，也是它 88.9% 而不是 100% 的原因（`f-conc-s102` 的 15 s 回看窗过期）。

### 4.7 峰值显存

- 12 组主实验：**21,310–22,106 MiB**，极差 **796 MiB**；3.4 rps 补测最高 22,423 MiB；
- 51 个 run 有 200 ms 采样；峰值含桌面占用（WSL2 与 Windows 共享显存）；
- 图 7 已补：四条曲线贴在一起，说明 KV 池钉死后到达率/策略不改变峰值。
- 限制不变：能看趋势，不能归因到单请求/单批（报告 §7 缺口 10）。

![图 7 峰值显存](../figs/fig7_memory.png)

### 4.8 对照对齐为什么"没对上"

| 口径 | burst p95 | conc p95 | Δ |
|---|---|---|---|
| pilot 4.6 rps / seed101 | 640.3 | 612.4 | **4.5%**（对齐） |
| 正式 seed 101 | 374.5 | 612.4 | 48.2% |
| 正式 seed 102 | 280.4 | 221.2 | 23.6% |
| 正式 seed 103 | 648.5 | 818.4 | 23.2% |
| 3 seed 池化 | **562.1**（n=565） | **661.9**（n=343） | **16.3%** |

对两臂请求池做 2,000 次 bootstrap：同一实验重复一次，|Δ|/mean ≤ 10% 的概率只有 **24.9%**。
即：容差落在噪声里，3 个 seed 不足以稳定对齐；pilot 的 4.5% 是单 seed 的运气，不能外推。
这是"未达成"的定量解释，不是"没调强度"。

---

## 5. 未达成项：性质、能说什么、怎么补

### 5.1 G6：处置效果判据不通过

**实测**：conc 两条处置后 227.8 / 232.4（相对差 2.0%，可复现）；arrival 231 左右；
但故障段分母跨 run 差 2.3 倍，处置降幅 −55.3% vs −80.2%（差 24.9 pp > 20）；
arrival 撤销回归 29.8%/36.8% > 25%。

**能说**：处置后绝对 P95 稳定在 227.8–232.4；撤销动作在账本上完整执行。
**不能说**："处置无效"——失败的是判据的分母与撤销口径，不是动作。
**怎么补**：换新 seed 重新 freeze；先测"同配置同 seed 跑两次"的噪声底，再定容差；
每类 ≥2 组；撤销改为绝对阈值（回到基线 ±15%）而不是"相对故障段"。

### 5.2 G7：holdout 2/4

**实测**：`h-conc` pass（230 vs 225，偏 2.2%）；`h-normal` pass（7 窗零告警）；
`h-arrival` fail（effect 偏 24.8%）；`h-len` fail（偏 199.5%）。
**能说**：两组挂在 effect；四组 fault_valid 与 undo 都成立。
**不能说**："处置在 holdout 上无效"——N=1，分不清"动作不够"与"方差"。
**怎么补**：每类 ≥2–3 个新 seed；先测噪声底；`h-len` 的隔离只压 prefill、压不掉排队，
要么改判据（按类别设不同 effect 目标），要么承认"隔离不足以恢复 len 类交互延迟"。

### 5.3 对照 P95 未对齐

**实测**：16.3% > 10%；bootstrap 对齐概率 24.9%。
**能说**：10% 容差小于本系统的跨 seed 噪声；pilot 4.5% 不可外推。
**不能说**："两组故障强度一样"或"对齐失败说明归因不可靠"——归因 11/11 判对（c-* 组）。
**怎么补**：预注册新容差（按噪声底，例如 ±25%）或每臂 ≥10 seed；不许看结果挑 seed。

### 5.4 超时/失败告警在正式数据里未被激活

正式 9 组 0 失败、0 超时，所以三类告警只观察到两类。`a-len-p` dry-run 证明 `error_rate` 能响，
但不是正式证据。**怎么补**：增加一个"客户端超时 2 s"或"准入拒绝"的故障类，跑 3 seed，
把 `error_rate_high` 的 MTTD/误报纳入统计。

---

## 6. 与 S8 报告的三处不一致（只更正，不改历史）

1. **`报告.md` §7 缺口 5 写"所有 run 0 失败"——不成立。**
   全库实测：`rejected 180`、`still_queued 691`、`timeout 0`，分布在 7 个 run：
   `a-len-p`（90 拒绝 + 70 仍排队）、`a-len-p2`（90 拒绝）、`cal-12rps-budget-long`（142 仍排队）、
   4 个 `s3-pilot-*-cap`（94–130 仍排队）。
   正确的说法是：**12 组主实验 100% success、零拒绝零超时**；失败只出现在 pilot / 容量标定组。
   这不影响 §3.2 的表，但影响"成功率没有区分力"的适用范围。
2. **"处置避免了丢弃"仍无法证明**：正式处置组 0 丢弃；pilot 的 180 拒绝来自 `isolate_long`
   实现缺陷（Internal Server Error），不是容量拒绝。报告 §7 缺口 5 的方向是对的，但举例要改。
3. **`eval/s4_mttd.py` 不是"出数正常"**：S4 报告写作时真值目录只有 `f-*`；S7 加入 `h-normal`
   后脚本崩溃。已修（§0.3），修复后数字与报告一致。

---

## 7. 复现与数据边界

```bash
# 环境自检（不占 GPU）
make test                                  # 288/288
make accept RUN_ID=a-conc-s103             # 10/10
make replay MANIFEST=conf/runs/f-len-s102.yaml

# 评测（返回 1 = holdout FAIL，属预期）
make eval

# 本次验收补充（只读，约 10 s）
make s9

# 单跑
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s4_mttd.py
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s5_score.py
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s9_method_compare.py
```

**数据边界**：

- 本次**没有新增实验数据**，所有补充表都是对冻结库的二次分析；holdout 4 组没有被用于调参。
- `eval/s9_method_compare.py` 是唯一新增的读真值程序，放在 `eval/` 下；`scripts/s9_*` 不读真值。
- `s9_composite_events.py` 不改 `incidents`/`diagnoses`，只在 CSV 里给复合视图；
  dry-run 的 `a-len-p` 告警没有写库。
- 补充表里所有 `request_id` / `batch_id` 都能 join 回原始行；复合事件 728 条 join 失败 0。

**验收结论**：交付完整、可复现、可追溯；**目标部分达成**。建议按 §5 的三条做下一轮新 seed 实验，
在此之前不要在报告里写"处置有效"或"全部达成"。
