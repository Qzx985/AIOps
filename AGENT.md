# AGENT.md — 项目约定

> 本文件是本仓库的**唯一权威约定**。任何与本文件冲突的临时想法、聊天结论、代码注释，一律以本文件为准。
> 修改本文件的唯一方式：先改文件、再 commit，说明改了什么、为什么。**不许在跑完数据之后改与本轮结论相关的条款。**

---

## 1. 项目

**课程大作业 · 题目一：GPU 推理服务的批处理调度、性能诊断与恢复**

现象：问答服务高峰期首字慢（TTFT 高）、后续输出速度正常 → 说明时间花在**排队或预填充**，不是逐 token 解码。
要做的事：搭一个可流式输出的推理服务，重放请求，查明时间花在哪一段，并验证处置办法的效果。

**工期：11 天（S0–S8，见 §8）。单人作业。** 只做"最小完整闭环"，不做扩展实验。

**工作姿态**（本项目按此执行，不是标语）：
- 不猜。有日志就看日志，没日志就先加观测。
- 先量化再优化；先复现再解释。
- 报告里每个数字都要能追回到一行记录（`request_id` / `batch_id` / `run_id`）。追不回去的数字不许写进报告。
- 上一版方案错了就明说，不留着。

---

## 2. 环境事实（已实测，改动需重新实测并更新本节）

| 项 | 值 |
|---|---|
| GPU | NVIDIA GeForce RTX 3090，24 576 MiB，单卡 |
| Compute capability | 8.6（Ampere） |
| 驱动 | 621.24 |
| 运行环境 | WSL2 + Python 3.12 独立 venv |
| 推理引擎 | vLLM |
| 模型 | Qwen3-8B（**全程固定，不许中途更换**） |

**由硬件直接推出的三条硬约束：**

1. **没有 FP8。** FP8 需要 cc ≥ 8.9。禁用 fp8 权重、禁用 fp8 KV cache。统一 `--dtype bfloat16`。
2. **WSL2 与 Windows 共享显存。** 桌面侧已占用约 2.4 GB，WSL 里实际可用约 21.5 GB。`--gpu-memory-utilization` 从 **0.85** 起实测，不许直接抄别人的 0.9。
3. **KV 池是组批的物理上限。** Qwen3-8B（32 层 / 8 KV head / head_dim 128）每 token KV ≈ 128 KiB。0.85 利用率下可用 KV 约 2.5–3 GB ≈ 2.2 万 token。因此「1024 输入 + 128 输出」的混合负载下 batch 上限约 18–22 条。**`max_num_seqs` 和 token 预算必须由实测容量反推，不许拍魔数。**

---

## 3. 架构决定

**组批权在我们手上：barrier 组批。**

```
负载器 ──HTTP/SSE──▶ FastAPI 入口 ──▶ 准入队列 ──▶ 组批器 ──(整批同时提交)──▶ AsyncLLMEngine ──▶ GPU
                                          │
                                          └─▶ batch ledger（request_ids / token / 预算 / 调度原因）
```

- 组批器在**服务层**，决定这一批包含谁、按什么顺序；凑齐后**整批同时提交**给引擎。
- 引擎 `--max-num-seqs` 设为 batch 上限，使提交期间引擎队列里只有这一批 → vLLM 的 continuous batching 退化为"我们定义的一批"，**批次边界仍由我们掌握**，同时保留 vLLM 的显存管理与流式输出。
- **已知代价：尾效应。** 一批里最长的请求拖住整批。这个代价要写进报告，不许藏。

**不做什么：**
- 不自己写 paged attention / 不用 transformers 手搓 batch decode（除非 vLLM 路线在 S0 被证伪，届时记 ADR 再切）。
- 不替换 vLLM 内部 `scheduler_cls`（难记录、难复现）。
- 不做扩展实验（题目允许但工期不允许）。

**padding 的口径：** vLLM 不做静态 padding，按题目给的退路——报「实际处理 token 数 + 批内 token 离散度（max/mean）+ 等待时间」；另给「若静态 padding 会浪费多少 token」作为**明确标注为估算值**的辅助量。**估算值不许与实测值混在同一列。**

---

## 4. 开发规定（可执行条款）

### R1 单一事实来源，禁止手改参数
每组实验由 `conf/runs/<run_id>.yaml` 一份 manifest 定义：workload、seed、policy、arrival_rate、模型名与 revision、引擎版本、服务实例 ID、`config_hash`。
一条命令重放：`make run RUN=<run_id>`。
手改参数后再跑一遍，**不能还叫同一个 run_id**。

### R2 单调时钟
所有时刻用 `time.perf_counter_ns()`，单一时间域，落库统一 ns。
wall clock 只用于展示和人读。
跨进程（负载器 / 服务）记录的时钟基准偏移必须单列一列，不许混进耗时差值。

### R3 五段计时 + 批次账本
`arrived_at / enqueued_at / processing_start / first_token_at / finish_at` 必须全部落库。
每个 batch 落 `request_ids / valid_tokens / padded_equiv_tokens / token_budget / max_wait_ms / 调度原因`。
**任何指标都必须能从这两类记录重算出来**，不许只活在内存日志里。

### R4 指标定义唯一（见 §5）
写在 `src/p1/metrics/`，只此一份。报告和图表只引用，不重算、不许在 notebook 里另写一套。

### R5 SLO 与阈值预注册
短请求 P95 TTFT 目标、两组对照「允许的差值」、告警阈值，全部写进 `conf/slo.yaml` 并 **commit 之后**才允许跑数据。
之后只允许新增版本（`slo_v2.yaml`），**不许原地修改历史版本**。
执行保障：`make run` 开头检查 `git diff --quiet conf/ || exit 1`。

### R6 标签隔离
三类故障的根因标签、注入时刻、类别、holdout 标记，只存在 `eval/ground_truth/`，**只有 `eval/` 下的程序能读**。
`src/p1/diag/` 与 `src/p1/agent/` 的代码里**不许出现任何真值字段名**（`root_cause` / `label` / `is_holdout` 等）。
诊断只能查：`requests` / `batches` / `config_changes` / `incidents`（`incidents` 只含故障的**外部可观测**信息，不含原因）。

### R7 观测不足必须显式化
拿不到的量写进 `results/<run_id>/known_gaps.json`，**不估算、不假装、不补 0**。
题目本身给了退路：若后端不能拆分"引擎内排队"与"实际生成"，就报可测的服务时间并说明缺哪项证据——这正是报告里"记录不足"案例的素材。

### R8 变更即事务
任何处置动作 = 一次 config transition，必须有 `action_id / 目标版本 / 观察窗长度 / undo 指针`。
所有动作经**人工 approve** 才执行；账本只追加，不删不改。

### R9 抓不到的就是没发生
禁用 `sleep` 轮询代替事件；禁用"大概等了 200ms"这种补记。
时间点只能由代码在真实事件处打，不许事后推算。

---

## 5. 指标定义

```python
client_lag   = arrived_at        - planned_at          # 压测自身误差，单独报，不计入 TTFT
queue_wait   = processing_start  - enqueued_at         # 等卡 + 等批
prefill      = first_token_at    - processing_start    # 预填充
decode_span  = finish_at         - first_token_at
ttft         = first_token_at    - arrived_at          # = client_lag 之后 + queue_wait + prefill
e2e          = finish_at         - arrived_at
decode_rate  = (output_tokens - 1) / decode_span       # tok/s
on_time      = ttft <= slo.ttft_p95_target[cls]        # 逐请求判定
```

**统计口径（不许变）：**
- 分 `short`（128 token 级）与 `long`（1024 token 级）两类分别统计，不混算。
- `P95` 用线性插值分位数；报告必须同时给 `n`（该窗口请求数）。
- **成功率分母 = 提交数**。`rejected` / `timeout` / `still_queued` 分别计数，**不许并进 success**，也不许悄悄从分母里剔掉。
- 每类故障的 `MTTD = 首次告警时刻 - 注入时刻`；误报数只在**正常窗口**统计。

---

## 6. 数据模型（SQLite，`src/p1/observe/schema.sql`）

| 表 | 关键字段 |
|---|---|
| `runs` | run_id, started_at_ns, seed, policy, workload_mix, arrival_rate, config_hash, config_version, model_name, model_rev, engine_version, service_instance_id, gpu_mem_total_mib |
| `requests` | request_id, run_id, cls, planned_at_ns, arrived_at_ns, enqueued_at_ns, processing_start_ns, first_token_at_ns, finish_at_ns, prompt_tokens, output_tokens, batch_id, status, http_status |
| `batches` | batch_id, run_id, policy, opened_at_ns, submitted_at_ns, gpu_start_at_ns, gpu_end_at_ns, n_requests, valid_tokens, padded_equiv_tokens, token_budget, max_wait_ms, reason |
| `config_changes` | change_id, run_id, applied_at_ns, field, old_value, new_value, config_version, is_injected_noise |
| `incidents` | incident_id, run_id, kind, first_seen_at_ns, last_seen_at_ns, severity（**不含根因**） |
| `diagnoses` | diagnosis_id, incident_id, created_at_ns, method, top1_cause, ranking_json, evidence_json, affected_request_ids |
| `actions` | action_id, incident_id, instruction, proposal_json, approved_by, approved_at_ns, executed_at_ns, config_from, config_to, observe_window_s, undone_at_ns, status |

**隔离区**（`eval/ground_truth/<run_id>.json`，不进 SQLite 主库）：`root_cause` / `injected_at_ns` / `kind` / `is_holdout`。

`evidence_json` 必须能指到具体行：`request_id` 或 `batch_id`，加上当时的指标值。指不到行的"证据"不成立。

---

## 7. 目录与命令

```
D:\AIOps\
├── AGENT.md
├── Makefile
├── pyproject.toml / requirements.lock
├── conf/
│   ├── slo.yaml                 # 预注册，只增不改
│   ├── service/default.yaml     # 服务配置版本
│   └── runs/<run_id>.yaml       # 一组实验一份 manifest
├── src/p1/
│   ├── service/                 # FastAPI, 准入队列, 组批器, 引擎适配
│   ├── observe/                 # 计时器, cuda events, sqlite writer, schema.sql
│   ├── loadgen/                 # open-loop 负载器
│   ├── diag/                    # 规则 / 协变量归因 / 事件合并 / 证据
│   ├── agent/                   # 处置提案、审核、执行、撤销
│   └── metrics/                 # §5 的唯一实现
├── eval/                        # ground_truth, 打分, holdout —— 唯一能读标签的地方
├── scripts/                     # inject_fault.py, replay.py, report_figs.py
├── artifacts/                   # gitignore：*.db, nsys 报告, 中间图
├── results/<run_id>/            # summary.json, known_gaps.json, manifest.sha256
└── docs/                        # ADR, 报告
```

| 命令 | 用途 |
|---|---|
| `make env` | 建 venv、装依赖、打印环境自检结果 |
| `make serve` | 起推理服务（固定参数，不许临时改） |
| `make run RUN=<id>` | 按 manifest 跑一次完整实验 |
| `make replay RUN=<id>` | 用同一 seed 重放，校验序列 hash |
| `make accept` | 验收脚本：一条命令跑通正常流量 |
| `make inject KIND=<k> RUN=<id>` | 注入一类故障 |
| `make diag RUN=<id>` | 跑诊断，写 diagnoses |
| `make eval RUN=<id>` | 读 ground truth 打分（唯一可读标签的入口） |
| `make report RUN=<id>` | 出图与汇总表 |
| `make clean` | 清 artifacts（不动 conf/ results/） |

---

## 8. 阶段与门禁

| 阶段 | 内容 | 门禁（不达标不许往下走） |
|---|---|---|
| S0 D1 | WSL2 + py3.12 + vLLM + 模型 + 流式单请求 + 五段计时 + CUDA event | **G0**：各段耗时与 GPU 事件对齐，偏差 < 5 ms；显存与 KV 容量实测值写入 manifest；tokenize 耗时单独出数 |
| S1 D2 | schema + 落库 + open-loop 负载器 + 验收脚本 | **G1**：同 seed 重放两次序列 hash 一致；`client_lag` P99 < 5 ms；一次 run 一条命令 |
| S2 D3 | FCFS 基线 / token 预算 + max_wait 装箱；barrier 提交 + ledger | **G2**：同窗口两版跑通；**我们记的批次边界与引擎侧实际执行一致**（用 request_id 对齐验证） |
| S3 D4 | 2 负载 × 2 策略 × 3 到达率 = 12 run，曲线与转折点 | **G3**：至少一个条件两策略 P95 TTFT 差 > 20% 且 CI 不重叠；拒绝/超时/排队分项有数 |
| S4 D5 | 三类故障注入 + 阈值规则 + 事件合并 | **G4**：每类可重放，告警指到 request_id，MTTD 与误报可出数 |
| S5 D6–D7 | 协变量归因 + 两组 P95 匹配 + 无关配置变更混淆测试 | **G5**：首选根因正确率可报；**必须有一个真实误诊或记录不足的案例** |
| S6 D8 | 指令 → 提案 → 人工审核 → 执行 → 观察窗 → 撤销 | **G6**：同批请求前后 P95 对比可复现；撤销后指标可回 |
| S7 D9 | `git tag freeze`，holdout seed 最终评测 | **G7**：holdout 分数在冻结之后产生（git 时间戳为证） |
| S8 D10–11 | README、逐事件结果表、调查记录、分工说明 | **G8**：别人能按 README 一条命令跑起来 |

**超期砍单顺序**（从先砍到后砍）：
① 各 run 窗口 90 s → 60 s；② 混叠实验迭代 3 → 2 次；③ 智能体改为「规则拟动作 + LLM 写理由」。
**绝不砍**：holdout 组、误诊案例、逐事件结果表——这三项是评分点，砍了前面全白做。

---

## 9. Git 约定

- **仓库根 = `D:\AIOps`。** `artifacts/` 全部 ignore；`results/<run_id>/` 只提交 `summary.json`、`known_gaps.json`、`manifest.sha256`。
- `main` 只收过门禁的代码。单人作业可以不开分支，但**tag 必须打**：
  - `g0`…`g8` — 门禁
  - `freeze` — 冻结（S7）
  - `run/<run_id>` — 指向该 run 的 manifest 提交，**这就是预注册的物证**
- **`conf/` 必须先 commit 才允许跑数据。** `make run` 开头执行 `git diff --quiet conf/ || exit 1`。
- commit 前缀：`feat:` / `fix:` / `exp:` / `docs:` / `chore:`。
  `exp:` 提交必须带 `run_id` 与 `seed`。
- 不许用 `git commit --amend` 改已推送的实验记录，也不许 `push --force`。

---

## 10. 禁止事项（踩到即视为实验作废）

1. 诊断程序读根因标签，或诊断代码里出现真值字段名。
2. 跑完数据后修改 SLO、阈值、"允许的差值"。
3. 把估算值（如静态 padding 浪费量）写进实测列。
4. 中途更换模型 / 引擎版本 / dtype，并与之前的 run 混在一起比较。
5. 用客户端串行发送（等上一个返回再发下一个）跑到达率实验——这会系统性低估排队。
6. 高到达率窗口里不隔离 tokenize 耗时，直接把 CPU 瓶颈当成 GPU 排队。
7. 把 `rejected` / `timeout` 从成功率分母里剔掉。
8. 复制粘贴一份 metrics 逻辑到 notebook 里"就这一次"。
9. 处置动作不经人工 approve 直接执行。
10. 报告里出现追不回 `request_id` / `batch_id` 的数字。

---

## 11. 术语

| 词 | 含义 |
|---|---|
| 短请求 / `short` | 128 token 级输入，交互型 |
| 长请求 / `long` | 1024 token 级输入，批处理型 |
| 转折点 | 到达率继续升高时，吞吐不再涨而 P95 TTFT 陡升的那个点 |
| 混叠 | 突发流量与并发上限降低产生几乎相同的 TTFT 表现，但根因不同 |
| holdout | 每类故障留一组未参与调参的 seed，只在冻结后跑一次 |
| 观察窗 | 处置动作执行后用于判定效果的统计时段 |
