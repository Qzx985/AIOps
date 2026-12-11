# GPU 推理服务的批处理调度、性能诊断与恢复 — 总报告

- 日期：2026-12-11　冻结点 `freeze` = `795faf2`　判据 `conf/s6_v2.yaml`　阈值 `conf/slo_v3.yaml`
- 复现：`make test`（288/288）｜`make accept RUN_ID=a-conc-s103`（10/10）｜`make eval`（返回 1 = holdout 分数 FAIL，属事实不属故障）
- 数据来源：`artifacts/obs/p1.db`（原始，只追加）＋`results/<run_id>/summary.json`（76 组冻结快照）＋附录 A–E

---

## 0. 结论

### 0.1 一句话

**链路全程跑通：21,430 条请求、13,356 个批次、181 个事件、30 条诊断、125 行处置账本，全部可追回原始行。  
两个终局门禁没有通过：G6 因判据缺陷与实现形态错误而不通过，G7 流程成立但 holdout 分数 2/4 FAIL。**

### 0.2 两处未通过

```
G6  ❌ 不通过            判据缺陷（一条）+ 实现形态错误（一条）
G7  流程 ✅ / 分数 FAIL  2/4；arrival 偏 24.8%、len 偏 199.5%；conc 与 normal 过
tag  只到 g5 + freeze   无 g6、无 g7
```

### 0.3 已通过的六个门禁

| 门禁       | 关键实测                                                                        |
| -------- | --------------------------------------------------------------------------- |
| G0 计时    | 段耗时 vs GPU 事件最大偏差 **3.54 ms** < 5 ms；tokenize 单列 0.198–0.618 ms             |
| G1 闭环    | `make accept` 10/10；同 seed 序列 hash 一致；`client_lag` p99 **0.044 ms**（n=309）  |
| G2 组批    | 批边界与引擎 step 一致 **182/182**；同批提交极差恒 **0.000 ms**                             |
| G3 主实验   | 3.0 rps 混合短档 p95 TTFT：fcfs **2,204** vs budget **1,768**，差 **+24.7%**，区间不重叠 |
| G4 故障与规则 | 检出 **9/9**；MTTD **6 / 21 / 36 s**；误报 **1/18**（5.6%）                         |
| G5 归因与混叠 | 首选根因正确率 **16/18 = 88.9%**；混叠对齐 **16.3%** 未达 10% 容差（如实报）                     |

### 0.4 数据的三层结构

| 层        | 位置                                                                                                                             | 性质              |
| -------- | ------------------------------------------------------------------------------------------------------------------------------ | --------------- |
| 原始记录     | `artifacts/obs/p1.db`，7 表 append-only（requests 21,430 / batches 13,356 / incidents 181 / diagnoses 30 / actions 125 / runs 77） | 唯一事实来源，任何数字可追到行 |
| 单 run 快照 | `results/<run_id>/`：`summary.json` + `known_gaps.json` + `manifest.sha256`，**76 组**（`runs` 77 行，`a-conc-s102` 中断无快照）           | 冻结产物，不改写        |
| 解释层      | `docs/reports/`（阶段报告、裁决书）+ `docs/adr/0001–0008`                                                                                | 只解释，不产生新数字      |

根因标签（`eval/ground_truth/`，42 份）不在这三层里：只被评测程序读，诊断与智能体读不到（附录 B）。

---

## 1. 服务目标与判据口径

### 1.1 目标

短请求 P95 TTFT **≤ 250 ms**、可用性 **≥ 0.995**。两条口径必须同时成立：**250 ms 是"整段 run 的 p95"**，  
不是"15 s 窗的 p95"；**分母是提交数**，`rejected / timeout / still_queued` 分列、不并入 success。

### 1.2 判据改过四次，每次都在看新数据之前

| 版本            | 改了什么                                                 | 依据                                                        |
| ------------- | ---------------------------------------------------- | --------------------------------------------------------- |
| `slo.yaml` v1 | 250 ms + 三条告警                                        | S0 标定 3.5 rps 整段 p95 201.9 × 1.2                          |
| `slo_v2.yaml` | 撤掉 `engine.queue_wait>50`；三类改中途切换；窗 15 s 非重叠         | S2 把组批权移到服务层后，引擎侧排队恒 1.0–1.5 ms                           |
| `slo_v3.yaml` | TTFT 阈值 250→**350**；`f-arrival.to` 4.0→**6.0**       | 整段 p95 判 15 s 窗是口径错，4/4 pilot 故障前窗误报；4.0 rps 没越过 short 容量 |
| `s6_v2.yaml`  | 锚从故障段换成基线；容差 15%；撤销只看 w6；`applies_to: new_runs_only` | 故障段跨 run 差 2.2–5.2 倍，比值不可复现                               |

`new_runs_only` 是 G6 不能因"判据修好了"改判的制度原因：v2 救不了 v1 判过的 run。

### 1.3 五个时刻与两个 lag

`arrived / enqueued / processing_start / first_token / finished` 五个原始纳秒，  
由此得 `ttft`、`queue_wait`、`prefill`、`decode_span`。定义唯一处是 `src/p1/metrics/timing.py`，  
服务端只落原始量、不建派生列。

**`client_lag` 与 `arrival_lag` 必须并列报**：`m-mixed-fcfs-r3-s101` 的 p99 分别是 **0.018 ms** 与 **9.273 ms**，  
差额是每请求新建 TCP 连接与 accept 的开销。只报前者会把开环精度说好 500 倍。

### 1.4 稳态窗口

开环泊松从空系统起跑时，前 `max_num_seqs / λ` 秒并发爬到上限，这段冷启动不是稳态。  
丢弃时长在 manifest 的 `workload.discard_start_s` **预注册**（mid 档 15/3.0 = 5 s），随哈希进库；  
被丢的请求不删，`summary.window.dropped` 单独报。窗口长度只由 `cap/λ` 推出：`n-s101` 上由 0 s 改 3 s  
p99 是 667.7 ms，改 5 s 是 225.1 ms（丢掉的都是快的），改 8 s 不再改善。

---

## 2. 组件、依赖与接口

### 2.1 依赖关系

请求路径：`loadgen → FastAPI/SSE → 组批器（准入队列 + barrier 提交）→ vLLM AsyncLLM → EngineCore(GPU)`。  
证据路径：`diag/rules → incidents → attrib/rank → diagnoses → agent/{instruct,propose,gate,execute} → actions`。

依赖方向是单向的，没有回调：

| 组件        | 依赖谁           | 依赖什么                                                                                                     |
| --------- | ------------- | -------------------------------------------------------------------------------------------------------- |
| `loadgen` | 只依赖 HTTP      | 不需要库、不需要引擎；可对任意兼容服务发车                                                                                    |
| 服务 / 组批器  | vLLM AsyncLLM | `add_batch` 与 `pause_generation(mode=keep)` / `resume_generation`；引擎是唯一 GPU 占用者                          |
| `observe` | 无（被动）         | 由服务写、诊断读；`schema.sql` 7 表 `runs / requests / batches / config_changes / incidents / diagnoses / actions` |
| `diag`    | 只依赖库          | 不起服务、不占 GPU；`rules` 出 incident，`attrib` 出 diagnoses                                                      |
| `agent`   | 只依赖库 + 服务管理口  | 读 `diagnoses` 拟案，`execute` 走 `/admin/*` 热改                                                               |
| `eval`    | 只依赖库 + 真值     | 唯一能读 `eval/ground_truth/` 的一方                                                                            |

`actions` 一行 = 一次状态迁移，只追加。所有派生量（ttft、queue_wait、prefill）都不入库，读时由原始纳秒算。

![图 1 组件与依赖](../figs/fig1_system.png)

*图 1　实线为请求路径，虚线为证据路径。`eval/ground_truth/` 只被评测程序读，诊断与智能体读不到。*

### 2.2 算法与工具接口

| 接口                                                                                           | 输入                                                   | 输出 / 副作用                                                                                |
| -------------------------------------------------------------------------------------------- | ---------------------------------------------------- | --------------------------------------------------------------------------------------- |
| `GET /healthz`                                                                               | —                                                    | 存活与就绪状态                                                                                 |
| `GET /info`                                                                                  | —                                                    | 引擎**生效**配置（`max_num_seqs`、KV 池、`model_revision`）；`summary.batch_target` 的权威来源           |
| `POST /generate`                                                                             | `{prompt, max_tokens=64, temperature=0, request_id}` | SSE：若干 `delta` + 一条 `done`，`done` 带五个原始纳秒、`output_tokens`、`batch_id`、`engine_metrics_s` |
| `POST /admin/limit`                                                                          | `{max_num_seqs}`                                     | 改组批器上限，回 `{old, new, applied_ns}`；**默认关闭**，需服务以 `--admin-limit` 启动                      |
| `POST /admin/isolate`                                                                        | `{on, long_max_num_seqs?}`                           | 开关长请求隔离；改的是调度路径不是容量，与 limit 共用一个总开关                                                     |
| `batcher.set_max_num_seqs(v, batch_target=)`                                                 | 并发上限                                                 | 两条硬约束：`v ≥ 1`、`v ≥ batch_target`；违反即 `ValueError`                                       |
| `batcher.set_isolate_long(on, long_max)`                                                     | 布尔 + 可选上限                                            | 单循环内按类交替取队列（**不引入第二个提交者**，barrier 原子性由结构保证）                                             |
| `judge.judge_run(spec, base_p95, fault_p95, after_p95, breach_after, undo_p95, breach_undo)` | 阈值 + 四段 p95 + 越线窗数                                   | `{verdict, fail_mode, fault_valid, effect, undo}`；纯函数，无 I/O，先证故障再谈效果最后撤销                |
| `agent.gate`                                                                                 | 账本当前状态                                               | 非 `approved` 直接拒跑；`primary_cause` 为 NULL 不生成提案                                          |
| `make run / replay / accept / eval / inject / diag / report`                                 | manifest 或 run_id                                    | 见 `README.md`；`inject`/`diag` 默认 dry-run，`WRITE=1` 才落盘落库                                |

### 2.3 三份程序的数据可见性

| 程序                                        | 能读                                                                         | 不能读                                                                          |
| ----------------------------------------- | -------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| 故障注入 `scripts/inject_fault.py`            | 类别 → "相位/配置变更" 的翻译表                                                        | —（它是唯一能同时看到两边的程序，也是唯一写标签的）                                                   |
| 诊断 `src/p1/diag/*` + 智能体 `src/p1/agent/*` | `requests`、`batches`、`config_changes`、`incidents`、`diagnoses`、`runs` 的 6 列 | manifest 的 `phases`（`start_s` 就是 onset）、`eval/ground_truth/`、`run_id` 前缀用于分支 |
| 评测 `eval/*.py`                            | 全库 + 真值                                                                    | —（只读：三个打分器都没有 `--write`）                                                     |

`config_changes` 表对诊断可见（真实运维里改配置本来就看得见），而"这次改动属于哪类故障"只写在  
`eval/ground_truth/`——把"发生了什么"与"这是哪类故障"分开存。强制手段与残余泄漏见附录 B。

---

## 3. 调度：转折点与两版组批

### 3.1 容量与档位

真实容量 **5.5–5.9 rps**（不是 S0 估的 9.4）。定档 1.2 / 2.67 / 3.0，另补测 3.4 作定性。  
输入长度：短档 **202 tok**、长档 **1,010–1,212 tok**；任务书建议"短 128 / 长 1,024 起步"，  
长档贴合，短档比建议值长 58%——这是偏差，不是照做。

### 3.2 十二组主实验：同一测试集，只换调度策略

**同一个测试集的含义**：每组都用同一份 manifest 模板、同一 seed（101）、同一 90 s 时长，  
**唯一变量是 `policy`**（`fcfs` / `budget`）。请求序列由 seed 决定，因此两版策略面对的是**逐条相同**的到达序列，  
可以直接对比。三类到达率各跑一遍，共 2 负载 × 2 策略 × 3 档 = 12 组；另补测 3.4 rps 两臂。

| 负载    | 到达率  | 策略     | 提交  | 成功  | 短请求 n | 短 P95     | 短 prefill P95 | 批大小均值 | 批内 token P95 |
| ----- | ---- | ------ | --- | --- | ----- | --------- | ------------- | ----- | ------------ |
| mixed | 1.2  | fcfs   | 107 | 107 | 48    | 375       | 202           | 1.06  | 1,212        |
| mixed | 1.2  | budget | 107 | 107 | 48    | 404       | 269           | 1.06  | 1,212        |
| mixed | 2.67 | fcfs   | 242 | 242 | 120   | 1,682     | 359           | 1.29  | 2,126        |
| mixed | 2.67 | budget | 242 | 242 | 120   | 1,658     | 382           | 1.23  | 1,414        |
| mixed | 3.0  | fcfs   | 266 | 266 | 132   | **2,204** | **670**       | 1.41  | 2,386        |
| mixed | 3.0  | budget | 266 | 266 | 132   | **1,768** | **425**       | 1.30  | 1,414        |
| mixed | 3.4  | fcfs   | 301 | 301 | 153   | 6,052     | 1,287         | 1.80  | 4,092        |
| mixed | 3.4  | budget | 301 | 301 | 153   | 2,055     | 431           | 1.48  | 1,616        |
| short | 1.2  | fcfs   | 105 | 105 | 82    | 263       | 121           | 1.07  | 404          |
| short | 1.2  | budget | 105 | 105 | 82    | 257       | 121           | 1.07  | 404          |
| short | 2.67 | fcfs   | 236 | 236 | 213   | 213       | 122           | 1.13  | 404          |
| short | 2.67 | budget | 236 | 236 | 213   | 228       | 134           | 1.13  | 404          |
| short | 3.0  | fcfs   | 271 | 271 | 248   | 215       | 123           | 1.17  | 404          |
| short | 3.0  | budget | 271 | 271 | 248   | 216       | 123           | 1.16  | 404          |

读法三条：①**短档两策略几乎重合**（213–263 ms），改进方法只在长短混装时才起作用；  
②**12 组全部 100% success、零拒绝零超时**，所以成功率和每秒完成数这两列没有区分力（缺口 5）；  
③3.4 rps 两臂是补测、预注册排除，只作定性。

![图 2 到达率—P95 TTFT](../figs/fig2_turning_point.png)

*图 2　短档三点全在 210–265 ms（封顶），混合档在 3.0 rps 分开。混合档 1.2 rps 已 375 ms——长请求的 prefill 挡短请求，与到达率无关。*

### 3.3 批与 prefill

vLLM 用 paged attention，**批内没有填充**，因此按任务书"若引擎已消除填充"分支，改看实际处理 token 与等待时间。  
fcfs 按条数装批（`batch_target=8`）、不看 token，2.67 rps 起批内 token 就连着越过 2,048 的预算；  
budget 版压回 1,414–1,616。

![图 3 批内 token 与 prefill](../figs/fig3_batch_prefill.png)

*图 3　左图三根越线的柱子，就是右图多出来的 prefill。*

G3 判定点 3.0 rps / mixed / short：fcfs **2,204** vs budget **1,768**（+24.7%，区间不重叠）。  
机制：fcfs 偶发大批 → prefill p95 **670 vs 425 ms** → 尾部差一倍。

### 3.4 吞吐与按时完成

吞吐不是瓶颈：每秒输出 token 数贴着"到达率 × 64"（3.0 rps → 192 tok/s）。  
差别在"按时"：同为 3.0 rps，短档 **247/248 = 99.6%**（2.91 条/秒）满足 TTFT ≤ 250 ms，  
混合档只有 **58/251 = 23.1%**（0.68 条/秒），3.4 rps 的混合档掉到 **11.6%**。

![图 6 按时完成数与输出 token 数](../figs/fig6_throughput.png)

*图 6　右图四组重合，说明差别不在"干得多快"，在"有多少按时"。*

### 3.5 这一节的边界

12 组都没饱和（吞吐等于到达率）；`batch_target` 基本没咬住（批 1.06–1.41）；  
pilot 与正式跑的 p95 差 57%，说明 run 间方差大。

---

## 4. 诊断与归因

### 4.1 阈值被证伪两次

v1 的三条阈值建立在"服务直通、排队发生在引擎内"的前提上。S2 把组批权移到服务层后前提没了：  
14 个 run 的 `engine.queue_wait` p95 恒 **1.0–1.5 ms**（含 3.4 rps 过载档），那条 50 ms 规则成了死规则。

v2 犯的是另一个错：拿整段 run 的 p95 阈值（250 ms）去判 15 s 窗的 p95。整段 n≈210 时 p95 是第 11 大值，  
窗内 n≈40 时是第 2 大值，方差差一个量级——结果 **4/4 个 pilot 的故障前窗误报**（266–274 ms）。  
v3 把阈值抬到 350（正常整窗最大 274，+28%），`f-arrival.to` 改 6.0。**这次修正是让检测变难**：  
最弱故障窗与阈值的余量从 +69% 缩到 +21%。

### 4.2 正式九组的实测

检出 **9/9**；MTTD 按 seed 散开成 **6 / 21 / 36 s**（pilot 三类都恰好 6 s，是单 seed 的假象）；  
`detector_lag` 恒 0（窗口关闭即评估，衡量实现不衡量系统）。

**误报不是 0**：`service.queue_wait>200` 实测 **1/18 = 5.6%**——`f-len-s102` 的 w0，观测 202.3 ms，  
落在 onset 前 24 s。`short.ttft>350` 是 0/18，但窗内最大 **346.1**，余量只剩 **+1%**。


### 4.3 逐事件结果表（9 组正式故障，19 个事件）

9 组共 **45 条告警 → 19 个事件头行**（26 条 `merged_into`）。`f-len-s102` 的三段里，w0 的误报独立成事件，  
没被并进真事件——合并只认窗口相邻。证据里 **1,366 个 `request_id` 全部 join 回 `requests`**；  
窗口倒挂、检测早于窗末、合并指向异常，三项均为 0。

| run              | 窗末 s | 规则         | 观测 / 阈值     | 首选根因                   | 真值类       | 判                |
| ---------------- | ---- | ---------- | ----------- | ---------------------- | --------- | ---------------- |
| `f-arrival-s101` | 51   | queue_wait | 1,398 / 200 | arrival_surge          | f-arrival | ✓                |
| `f-arrival-s101` | 51   | short.ttft | 1,674 / 350 | arrival_surge          | f-arrival | ✓                |
| `f-arrival-s102` | 66   | queue_wait | 1,336 / 200 | arrival_surge          | f-arrival | ✓                |
| `f-arrival-s102` | 66   | short.ttft | 1,700 / 350 | arrival_surge          | f-arrival | ✓                |
| `f-arrival-s103` | 51   | queue_wait | 2,254 / 200 | arrival_surge          | f-arrival | ✓                |
| `f-arrival-s103` | 51   | short.ttft | 2,505 / 350 | arrival_surge          | f-arrival | ✓                |
| `f-conc-s101`    | 51   | queue_wait | 315 / 200   | concurrency_limit_drop | f-conc    | ✓                |
| `f-conc-s101`    | 51   | short.ttft | 397 / 350   | concurrency_limit_drop | f-conc    | ✓                |
| `f-conc-s102`    | 81   | queue_wait | 434 / 200   | —                      | f-conc    | ✗ 根因空            |
| `f-conc-s102`    | 81   | short.ttft | 516 / 350   | —                      | f-conc    | ✗ 根因空            |
| `f-conc-s103`    | 51   | queue_wait | 1,375 / 200 | concurrency_limit_drop | f-conc    | ✓                |
| `f-conc-s103`    | 51   | short.ttft | 1,628 / 350 | concurrency_limit_drop | f-conc    | ✓                |
| `f-len-s101`     | 51   | queue_wait | 441 / 200   | input_length_shift     | f-len     | ✓                |
| `f-len-s101`     | 51   | short.ttft | 529 / 350   | input_length_shift     | f-len     | ✓                |
| `f-len-s102`     | 21   | queue_wait | 202 / 200   | —                      | f-len     | 误报（onset 前 24 s） |
| `f-len-s102`     | 51   | short.ttft | 416 / 350   | input_length_shift     | f-len     | ✓                |
| `f-len-s102`     | 66   | queue_wait | 1,200 / 200 | input_length_shift     | f-len     | ✓                |
| `f-len-s103`     | 51   | queue_wait | 379 / 200   | input_length_shift     | f-len     | ✓                |
| `f-len-s103`     | 66   | short.ttft | 386 / 350   | input_length_shift     | f-len     | ✓                |

合计：**判对 16 / 18**（分母 = onset 后的行）；2 行根因为空（`f-conc-s102`），1 行是 onset 前的误报  
（计入误报 1/18，不进正确率分母）。全库 181 行事件、30 条诊断与 125 行账本见附录 A。

### 4.4 归因准确率

首选根因落在真值类上的比例 **16/18 = 88.9%**（分母 = onset 后的 18 个事件头行；onset 前 1 个误报窗  
给空根因，单独记 `pre_onset = 0/1`，不并入正确率）。

两个错都来自 `f-conc-s102` 的 w4：首报落在第 4 窗（81 s），而 `config_lowered_recent` 只回看 15 s——  
45 s 那次下调距 w4 已 21 s，主证据过期，最高分只剩 **0.20**（三个原因并列），判"证据不足"。  
这是规则的结构性弱点（把"配置下调"当事件而非状态），不是实现缺陷；回看窗写在 `conf/s5.yaml` 里，未事后修改。

### 4.5 一个事件的完整调查记录：判断错误的那一次

选 `f-conc-s102` 的 w4——事件是真的，根因是空的。这就是"现有记录不足以判定原因"的那个实验。

**① 原始输入**

- manifest：`conf/runs/f-conc-s102.yaml`，sha256 `1265c6a1…`，git `fc4cc822`，git_dirty=0
- 负载：short、2.67 rps、90 s、`max_wait_ms=50`、`batch_target=8`；判据 v2
- 真值（只在 `eval/ground_truth/f-conc-s102.json`）：`fault_class=f-conc`、`fault_onset_s=45.0`
- 诊断实际能看到的：`runs` 的 6 列（`policy=fcfs / seed=102 / prompt_mix=short / arrival_rate_rps=2.67`  
  等）与请求、批次、配置变更三张表——**看不到 `phases`，也看不到上面那行真值**

**② 工具查询**（只读 SQL，完整语句与返回见附录 E 案例 1）

```sql
select count(*) n, sum(status='success') ok, sum(status='timeout') tmo
  from requests where run_id='f-conc-s102';                    -- n=231, ok=231, tmo=0
select incident_id, rule_name, window_end_ns, observed_value, threshold
  from incidents where run_id='f-conc-s102' order by window_end_ns;
```

返回：只有 w004（窗末 81 s）两条——`queue_wait 434.0 / 200`、`ttft 516.1 / 350`；231 条请求零失败。

**③ 支持判断的记录**

| 证据                 | 内容                                                                           | 能说明什么                        |
| ------------------ | ---------------------------------------------------------------------------- | ---------------------------- |
| 两条规则同窗越线           | 434.0 ms / 516.1 ms，受影响 8 + 4 条请求                                            | 尾部确实坏了，**事件判对**              |
| `config_changes`   | 45 s 有 `max_num_seqs 15→8`                                                   | 系统里确实发生过降上限                  |
| ranked 前三          | `arrival_surge` / `concurrency_limit_drop` / `batch_tail_effect` 并列 **0.20** | 三项都只有弱证据，分不开                 |
| `config_flat=True` | 窗口内配置没变化                                                                     | **错的来源**：判"配置没动"，可 21 s 前刚动过 |

**④ 执行的操作**

无。`f-conc-s102` 不在处置组，账本里没有它的行——S6 的处置全部跑在 `a-*` 上。

**⑤ 最终状态**

事件成立，归因给不出首选根因（`primary_cause` 为空），计入 §4.4 那两个错。

**再查哪一项就能分开**：把 `config_lowered_recent` 从"15 s 内是否下调"改成**读取当前生效配置值**。  
`queue_wait` 434 ms 发生在 8 槽下、而基线是 15 槽，一比即可让 `concurrency_limit_drop` 直接胜出。  
这个改动会重写判据，因此只作为 v3 的输入，不在本轮实施。

### 4.6 混叠对照：没对上，原因是噪声大于容差

`c-burst` 池化 **562.1** vs `c-conc` **661.9**，绝对相对差 **16.3%** > 预注册的 10%。  
不是调得不够：同一份 manifest（除 run_id/notes 外逐字相同）同 seed 跑两次，池化 **640.3 vs 374.5**，  
差 **52.4%**（1.71 倍）——噪声比容差大 5 倍，按 `conf/s5.yaml::tuning.fail_mode` 如实报 `not_aligned`。

混叠没对齐，归因没被动摇：`c-*` 的 **11 个事件 11/11 判对**，靠的是 rps 比与生效配置值，不是 P95 绝对大小。  
无关变更（`token_budget` 对 fcfs 结构上是 no-op）6/6 执行、**0 次误判**：  
`attributed_config_keys` 全集只有 `max_num_seqs`，而 `observed_config_keys` 里确实出现过 `token_budget`。

---

## 5. 处置与撤销：G6 为什么不通过

### 5.1 链路与账本

指令 → 提案（agent）→ 审批（human）→ 执行 → 观察窗 → 撤销。账本 **125 行**，  
30 条 `approved` 全部是 `human:Qzx985`（24 条属 S6，由 agent 代记；6 条属 S7，本人敲）。  
`approve` 是执行的硬前置：账本最新状态不是 `approved`，run 直接拒跑。

### 5.2 四段实测

conc 两条：229/509→228、224/1171→232；arrival 两条：216–222/488–754→231。  
**处置后绝对 P95 落在 227.8–232.4（极差 2.0%）**，稳定得近乎可疑。

### 5.3 判据一 FAIL：不是处置不稳，是分母不稳

故障段跨 run 差 **2.3 倍**（509.5 vs 1171.4），同一 run 相邻窗差 **47%–89%**。  
拿这样的量当分母，比值必然不可复现——实测降幅 −55.3% 与 −80.2%，差 24.9 个百分点 > 预注册的 20。

### 5.4 判据二 FAIL：失败的是判据，不是撤销

arrival 类撤销相对故障段回归 29.8% / 36.8% > 25%，但同一批数据在事件层面**四条 run 全部成立**：  
`w1 报警 → w3/w4 静默 → w5/w6 重新报警`。增长率越低的故障（3.5→3.2）回归反而更大，  
说明这个比值量的是故障增长率。且 v1 的第二条"撤销后不再新发 incident"与 D-37（撤销 = 回到故障态）自相矛盾。

### 5.5 实现形态错误

`isolate_long` 分流确实生效（混装批 16→8），但效果为负。三次 pilot 两次是实现缺陷（队列睡死、  
`ReqRecord` 无 `prompt_class`），修完第三次干净，然而 **同配置只换 seed 两次跑差 2.1 倍**  
（1026 / 2217 / 2141）→ 按跑前写死的规则，两条单 run 结论当场作废。

![图 4 同类别处置段 P95 的散布](../figs/fig4_variance.png)

*图 4　同一动作、同一类别，处置段 P95 从 675.9 到 2,216.9（3.3 倍）。绿带是 v2 的 ±15% 容差，比噪声窄得多。*

### 5.6 结论

**G6 ❌，不打 `g6`。** tag 会被读成"这一关通过了"，而实际两条判据都没过。

---

## 6. 冻结与留出：G7 流程成立、分数 FAIL

### 6.1 冻结

判据、代码、holdout 名单三件一起冻在 `795faf2`。硬不变式是 `git diff --stat freeze..HEAD -- src conf` **为空**，  
即跑 holdout 用的就是冻结那份代码；整体 diff 只多出文档、`results/`、报告脚本与 `Makefile`，都不在实验链路上。

### 6.2 四组结果

**开发 / 最终测试的划分**：77 组里 **73 组是开发数据**（`runs.git_commit` 是 `freeze` 的祖先），  
**4 组是最终测试**（跑在 freeze 之后）。库内 seed 只有 101×60 / 102×7 / 103×6 / **901×4**，  
901 首次使用就是这四组；101 从 S1 用到 S6，103 是 S6 四条正结果之一，都不能当最终测试。  
逐组清单与判定方式见附录 C。

| run              | 基线    | 故障    | 处置    | 撤销     | 结论       | 挂在哪                  |
| ---------------- | ----- | ----- | ----- | ------ | -------- | -------------------- |
| `h-conc-s901`    | 225.0 | 703.0 | 230.0 | 986.3  | **pass** | —                    |
| `h-arrival-s901` | 223.6 | 883.3 | 279.1 | 638.4  | **fail** | effect 偏 24.8% > 15% |
| `h-len-s901`     | 225.7 | 663.6 | 675.9 | 3388.7 | **fail** | effect 偏 199.5%      |
| `h-normal-s901`  | —     | —     | —     | —      | **pass** | 7 个稳态窗零告警            |

![图 5 holdout 四组](../figs/fig5_holdout.png)

*图 5　分母 4，过 2。四组的 fault_valid 与 undo 全部成立，挂的两组只挂 effect。*

### 6.3 h-len 挂得"不公平"

675.9 是历次 len 跑里最低的一次（对照 2141 / 2217 / 1026）。"处置段回到基线 ±15%"对 len 类可能天生不可达：  
隔离压得掉 prefill，压不掉排队，而排队是这个类别的主项。

### 6.4 h-arrival 挂得"说不清"

同一动作、同一负载，前两次落在 230.6 / 231.2，这次 279.1，差 21%。N=1 分不清"动作这次不够"还是"方差"。  
S6 当时用 4 组把 after 的跨 run 极差估成 2.0%，据此把容差从 10% 抬到 15%——这个估计被这次数据打破。

### 6.5 为什么不重跑

看到结果改判据等于这一关作废。两条解释里，只有"阈值贴着噪声"能撑起 v3，而它恰恰证据不足（N=1）。  
现在改判据，方法上就是"结果不好就改标准"。

---

## 7. 已知缺口

| #  | 缺口                                                     | 性质               | 能说 / 不能说                                     |
| -- | ------------------------------------------------------ | ---------------- | -------------------------------------------- |
| 1  | G6 不通过：可复现 24.9 pp > 20；arrival 撤销 29.8 / 36.8% > 25%  | 缺方法 + 缺数据        | 能说"分母不稳、判据自相矛盾"；不能说"处置无效"                    |
| 2  | G7 分数 2/4 FAIL                                         | 缺数据（单 seed）+ 缺方法 | 能说"两组挂 effect"；不能说"处置在 holdout 上无效"          |
| 3  | 两条 S6 结论作废（隔离反噬 / 等槽截断无效）                              | 缺数据（方差 2.1 倍）    | 能说"被方差推翻"；不能说"隔离有害"                          |
| 4  | `a-len` 无可用正式结论                                        | 缺方法              | 能说"隔离可复现修好 prefill（249/255/258）"；不能说"排队也修好了" |
| 5  | `error_rate` 维度是空的：所有 run 0 失败                         | 缺场景              | "处置避免了丢弃"永远无法证明                              |
| 6  | 可复现性只在 conc 类成立（after 相对差 2.0%）                        | 缺数据              | 不能推广到 arrival / len                          |
| 7  | 34 个历史 run 的 `summary.service.batch_target` 记成 1（实跑 8） | 数据瑕疵（代码已修，历史不改写） | 读旧 summary 需按 `/info` 校正                     |
| 8  | 批准环节的"人"被弱化：24 条由 agent 代记                             | 流程缺口             | 真实部署必须由人敲 `s6_act approve`                   |
| 9  | `run_id` 前缀泄漏类别（`f-arrival-*`）                         | 缺方法（命名规则受约束）     | 只被盲化削弱，未消除                                   |
| 10 | 峰值显存只有 `nvidia-smi` 200 ms 旁路采样                        | 缺方法              | 能看趋势，不能归因到单请求                                |

**v3 的前置条件**：换新 seed 重新 freeze；先测同配置同 seed 两次跑的噪声底再定容差；  
每类 ≥ 2 组，否则 N=1 的局面会重演。

---

## 8. 附录索引与本人工作

| 附录 | 文件                                                                                  | 内容                                       |
| -- | ----------------------------------------------------------------------------------- | ---------------------------------------- |
| A  | `docs/reports/S8-incident-table.md`、`docs/tables/s8_incidents.csv`、`s8_actions.csv` | 逐事件结果表（181 行事件 / 30 条诊断）+ 处置账本 125 行     |
| B  | `docs/reports/S8-field-access.md`                                                   | 注入 / 诊断 / 评测三程序各能读哪些字段，含残余泄漏             |
| C  | `docs/reports/S8-dataset-split.md`                                                  | 开发 73 组 vs 最终测试 4 组的划分依据                 |
| D  | `docs/figs/fig1`–`fig6.png`                                                         | 图表终稿 6 张（本文已全部嵌入）                        |
| E  | `docs/reports/S8-investigation-log.md`                                              | 完整调查记录（原始输入 / 查询 / 证据 / 操作 / 最终状态，3 个案例） |
| F  | `README.md`                                                                         | 环境、启动、注入、回放、评测、清理                        |

**8.1 本人工作**：与AI讨论敲定整个项目的任务方向与开发流程，负责各个阶段的验收工作。
