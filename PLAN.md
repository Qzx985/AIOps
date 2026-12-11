# PLAN.md — 题目一实施计划与进度

> 这份文件管**计划与进度**；`AGENT.md` 管**规则**。两者冲突时规则优先。
> 用法：新开一个会话做开发，让它先读这两个文件，再看 §9 进度日志最后一行，就知道该接哪里。
> 已完成阶段的报告见 `docs/reports/S0-stage-report.md`、`S1-stage-report.md`、`S2-stage-report.md`、`S3-stage-report.md`。
> S2 的详细交接单 `docs/handoff/S2-handoff.md` 保留作流程物证（其 §5 的 gather 方案已被证伪，见 S2 报告 §4.1）。
> **S4 开工看 `docs/handoff/S4-handoff.md`**（S3 交接单 `S3-handoff.md` 同样保留作物证）。

**当前状态**：`main = 8dcdd4f` ｜ 最近更新 2026-12-10 ｜ **G6 ❌ 不通过 / G7 ✅ 流程达成但分数 FAIL**；tag 只到 `g5` + `freeze`（**无 g6、无 g7**） ｜ 验收 `make test` **288** / `make eval` 可跑（14 项负例自检）｜ holdout 4 组已跑（seed 901）：h-conc 与 h-normal **过**，h-arrival 挂 effect（24.8%）、h-len 挂 effect（199.5%，但是四次 len 里最好的）→ 见 `docs/reports/S7-holdout-report.md` ｜ **下一步 = S8 交付**

---

## 1. 目标与范围

搭一个可流式输出的 GPU 推理服务，用可重放的负载压它，查明"首字慢"的时间花在哪一段，并用可撤销的处置动作验证效果。

**做**（对应任务书编程任务 1–4 + GPU 必做实验 (1)(2)(3)）：
1. 负载生成器：长短两类输入、可调到达率/长度分布/并发上限，一条命令重放。
2. 五段计时：请求 ID 关联服务实例/模型版本/配置版本，按时间窗分长短统计。
3. 诊断：阈值规则 → 负载条件化归因 → 告警按事件合并 → 受影响请求 + 排序原因 + 证据。
4. 处置：一条指令 → 提案 → 人工审核 → 执行 → 观察窗 → 撤销。
5. 批处理调度器两版（FCFS / token 预算 + max_wait），找延迟–吞吐转折点。
6. 混叠对照：突发流量 vs 并发上限降低，P95 对齐，插无关配置变更。

**不做**：扩展实验（题目允许但 11 天不允许）；替换 vLLM 内部 scheduler；自写 paged attention；多卡。

---

## 2. 已锁定决策（不可随手改，改了要新 run 组）

| # | 决策 | 取值 | 理由 |
|---|---|---|---|
| D1 | 硬件 | RTX 3090 24 GB / cc 8.6 / 单卡 | 实测 |
| D2 | 环境 | WSL2 + Python 3.12 venv + vLLM | 用户选定 |
| D3 | 模型 | **Qwen3-8B**，全程固定 | 24 GB 上 KV 余量与 prefill 速度的甜点；9B 显存余量少一半致 batch 被锁死，4B prefill 太快致曲线分离点右移 |
| D4 | dtype | bf16 | Ampere 原生支持；fp16 长序列易溢出 |
| D5 | 量化 | 不用 | 显存非瓶颈，且会移动要测的转折点 |
| D6 | 架构 | **barrier 组批**：服务层组批器决定 batch 成员，整批同时提交，引擎 `--max-num-seqs` = batch 上限 | 批次边界必须由我们掌握，否则"填充/等待"无法归因 |
| D7 | 已知代价 | 尾效应（批内最长请求拖住整批） | 报告要如实写，不藏 |
| D8 | 并发上限语义 | `max_num_seqs` = 每批条数上限 | 组批器与引擎共用同一上限，避免两套阈值打架 |
| D9 | 工期 | 11 天，单人 | 用户预期 1–2 周 |

---

## 3. 待实测填空（S0 必须产出，填回来后再写 `conf/`）

| 参数 | 来源 | 值 |
|---|---|---|
| WSL 内可用显存总量 | `nvidia-smi` | `24576 MiB 总 / 21714 MiB 空闲`（桌面占 ~2.6 GB，2026-12-08 实测） |
| 模型权重 revision | `hf download --revision` | `b968826d9c46dd6066d109eabc6255188de91218`（Qwen/Qwen3-8B，本地 `~/models/Qwen3-8B`） |
| 权重实际体积 | 文件对账 | `16,381,516,776 B = 15.26 GiB`（5 分片，逐片 size 与 HF 元数据一致） |
| `gpu_memory_utilization` | 实测，从 0.85 起 | **0.85**：请求 20.4 GiB，实占（权重 15.32 + 激活峰值 1.27 + CUDAGraph 0.13 + KV 3.81）；启动后设备剩 ~1.2 GiB 给桌面 |
| KV 池可容纳 token 数 | vLLM 启动日志 `GPU KV cache size` | **20,992 tokens**（328 blocks × 64，**最终 conf：util 0.85 + token 预算 16384 + 缓存开关全关**）。同一 util 下它随 token 预算与桌面占用漂移：预算 2048→32,256、8192→28,672、16384→20,992；且同一预算两次跑还会差 16%（27,136 vs 32,256）。**报数必须带这三个前提** |
| `max_model_len` | 由最长输入+输出反推 | **2048**（已跑通；模型原生支持 40960，但我们不需要） |
| `max_num_seqs`（=batch 上限） | 由 KV 容量反推 | **15**（条数上限）。实际每批条数还要过 token 闸：`batch = min(15, KV_tokens/批内平均token, 16384/批内平均token)` → 200 tok 时 15 条、1000 tok 时 15 条、2048 tok 时 8 条 |
| token 预算上限 | 同上 | **16,384**（`max_num_batched_tokens`）。取这个值不是为了更大吞吐，是为了让约束来自 KV 与条数上限而不是调度预算：4096 时 15×1000 只能进 4 条（配置假象），16384 时能进 15 条（物理约束） |
| 峰值显存（加载 + 单条生成） | `nvidia-smi` | 加载后 **23,121 MiB**，生成后 **23,414 MiB**（总 24,576）；`torch.cuda` 计数不可用见注 |
| 短请求 SLO（P95 TTFT） | S0 实测基线后定 | **250 ms**（mid 档 3.5 rps 实测 201.9 × 1.2 取整；已写入 `conf/slo.yaml` v1，预注册） |
| tokenize 单条耗时 | 单独打点 | **0.198 / 0.618 / 0.225 ms**（11 / 201 / 16 token，约 1 µs/token）；服务内自己 tokenize 再把 ids 交引擎，CPU 时间不入 prefill |
| 三档到达率（low/mid/high） | S0 预实验标定，要求 high 档已出现排队 | **0.5 / 3.5 / 4.0 rps**（200 tok 输入 + 64 tok 输出）。容量拐点在 **3.5~3.75 rps** 之间：3.5 时引擎排队 0.01 ms，3.75 首次出现排队（77.7 ms，但 TTFT 仍 201 ms），4.0 过载（425.8 ms，TTFT 563 ms） |

> KV/token 实测口径（2026-12-08，读模型 `config.json` 算得，非估算）：`2 × 36 层 × 8 kv_heads × 128 head_dim × 2 B = 147456 B = 144.0 KiB/token`（bf16）。
> 比 `AGENT.md` A.4 的粗估"≈128 KiB"高 12.5% —— 反推 `max_num_seqs` 与 token 预算时必须按 144 KiB 算，不能沿用 128 的结论。
>
> 显存计数口径（2026-12-08 实测）：vLLM V1 的引擎跑在独立 `EngineCore` 进程里，主进程的 `torch.cuda.memory_allocated/reserved` 恒为 0 —— **峰值显存只能取 `nvidia-smi`**，不许拿 torch 计数写报告。
>
> 两个必须先关掉的上游默认值（否则 S3 的 prefill 段会被污染）：
> `enable_prefix_caching=True`（默认开）——重复前缀会跳过 prefill；`enable_chunked_prefill=True`（默认开）——prefill 会被切块并和 decode 混批，破坏"整批同时 prefill"的前提。两者都要在 S1 的 `conf/service/default.yaml` 里显式关掉并写明理由。
>
> KV 容量可复现性：vLLM 0.34 的 extensible KV cache 按"预热+CUDA graph 之后实测的空闲显存"定容，桌面占用波动会让 KV 大小在 run 之间漂移（本例 3.81 GiB / 26,624 token）。
> 若 S3 发现组批上限在 run 之间不稳，改用显式 `--kv-cache-memory` 钉死（vLLM 建议值 3,789,221,069 B），使 batch 上限成为常量而不是观测量。
>
> **`max_num_batched_tokens` 是第二道闸（2026-12-08 查出，见 ADR 0001 D-11）**：vLLM 默认 2048，且 `enable_chunked_prefill=False` 时取 `max(max_model_len, 2048)`。
> 单步最多调度 2048 token，所以"15 条 × 200 token = 3000"这一批会被拆到两个 step prefill，D6 的整批同时 prefill 与 G2 的边界验证都会失效。
> 因此 `max_num_batched_tokens` 必须显式设定，并与 KV 池争显存——这就是下面 token 预算那一行要测的东西，且**必须在 S2 之前测完**。
>
> 规则要求：这些数字一旦写入 `conf/` 并 commit，就只能新增版本，不许原地改。

---

## 4. 阶段与门禁

| 阶段 | 天 | 产出物 | 门禁 |
|---|---|---|---|
| S0 环境与计时 | D1 | 可流式服务、五段计时、CUDA event 对齐记录、§3 全部数字 | **G0 ✅ 2026-12-08**：各段与 GPU 事件偏差最大 3.54 ms < 5 ms；tokenize 单列 0.198–0.618 ms |
| S1 正常闭环 | D2 | `schema.sql`、观测写入、open-loop 负载器、`make accept` | **G1 判据全过 2026-12-09**（`make accept` 10/10）：同 seed hash `46ce2dd7…` 一致；`client_lag` P99 **1.171 ms**（n=212 @3.5 rps）；`make run/replay/accept` 一条命令起停 |
| S2 组批两版 | D3 | FCFS 与 token 预算组批器、barrier 提交、batch ledger | **G2** 我们记的批次边界与引擎侧执行一致（用 request_id 对齐验证） |
| S3 主实验 | D4 | 12 组 run、转折点曲线、吞吐/显存 | **G3** 至少一条件两策略 P95 TTFT 差 > 20% 且 CI 不重叠；拒绝/超时/排队分项有数 |
| S4 故障与规则 | D5 | 三类故障注入、阈值规则、事件合并表 | **G4** 每类可重放；告警能指到 request_id；MTTD 与误报可出数 |
| S5 归因与混叠 | D6–D7 | 协变量归因、P95 匹配实验、无关变更混淆测试、误诊案例 | **G5** 首选根因正确率可报；**必须有一个真实误诊或记录不足案例** |
| S6 处置撤销 | D8 | 指令→提案→审核→执行→观察窗→撤销、action ledger | **G6 ❌ 2026-12-10 不通过**（判据一 FAIL：降幅差 24.9pp > 20，因为分母不稳；判据二 FAIL：arrival 撤销 29.8/36.8% > 25%，因为判据与 D-37 矛盾）→ **不打 g6**，见 `docs/reports/S6-gate-verdict.md`；同批请求前后 P95 对比可复现；撤销后指标可回 |
| S7 冻结留出 | D9 | `git tag freeze`(795faf2)、holdout 4 组、`make eval` | **G7 ✅ 流程达成（2026-12-10）**——预注册原话只要求「holdout 分数在冻结之后产生」，已满足；**但 holdout 分数 FAIL**（h-arrival effect 偏 24.8%、h-len 偏 199.5%；h-conc 与 h-normal 过）→ **仍不打 g7**，理由与 g6 相同：tag 会被读成「通过了」。详见 `docs/reports/S7-holdout-report.md` |
| S8 报告与仓库 | D10–D11 | README、逐事件表、调查记录、图表、分工 | **G8** 别人按 README 一条命令能跑 |

**超期砍单顺序**：① run 窗口 90 s → 60 s；② 混叠迭代 3 → 2 次；③ 智能体改为「规则拟动作 + LLM 写理由」。
**绝不砍**：holdout 组、误诊案例、逐事件结果表。

---

## 5. 任务清单

### S0 环境与计时
- [x] WSL 内 `nvidia-smi`，记录可用显存
- [x] `uv venv --python 3.12` + 装 vLLM
- [x] `torch.cuda.is_available()` 通过
- [x] 单条 prompt 生成通过，记录峰值显存与 KV cache size（短 11 tok / 长 384 tok 两条均出 64 token；KV 26,624、峰值 23,414 MiB、后端 FLASH_ATTN）
- [x] FastAPI + SSE 流式接口跑通（`/healthz` `/info` `/generate`；request_id 原样回传；delta 拼回文本与 output_tokens 一致）
- [x] 五段计时打点（`perf_counter_ns`）（`src/p1/metrics/timing.py` 为唯一定义处，服务端落 JSONL）
- [x] CUDA event / NVTX 打点，与五段计时对齐验证（偏差 < 5 ms）（nsys 2026.1.3 + Profiler API 卡窗口：`prefill_only` −3.42 ms、`decode64` −3.54 ms，均 < 5 ms）
- [x] tokenize 耗时单独打点（服务内自己 tokenize 再把 ids 交引擎，CPU 时间完整归我方；实测 11/201/16 token → 0.198 / 0.618 / 0.225 ms，独立成列不入 prefill）
- [x] 预实验标定三档到达率（0.5 / 3.5 / 4.0 rps；拐点 3.5~3.75，4.0 过载 TTFT 563 ms）
- [x] 回填 §3，写 `conf/service/default.yaml` 与 `conf/slo.yaml` 并 commit（slo v1 预注册，含 SLO / 告警阈值 / 对照容差）

### S1 正常闭环
- [x] `src/p1/observe/schema.sql`（7 张表）
- [x] SQLite writer + `runs` 落库
- [x] open-loop 负载器（泊松到达、长短两类、固定 seed、预 tokenize）
- [x] `make run` + manifest 校验（`git diff --quiet conf/`）
- [x] 稳态窗口规则（`discard_start_s` 预注册 + 可从库复算）
- [x] `make replay` 序列 hash 校验
- [x] `make accept` 验收脚本
- [x] `client_lag` 分布检查

### S2 组批两版
- [x] 准入队列（自由槽位派发 + `max_wait` 定时器 + token 预算装箱）
- [x] barrier 提交到 vLLM（pause_fast：gather 已证伪，见 §9 12-09 行）
- [x] batch ledger 落库（batches 205 行 + requests.batch_id 全 join）
- [x] 批次边界对齐验证脚本（`scripts/s2_check_boundary.py`，trace 版与库版双路）
- [x] FCFS 组批器（自由槽位派发 + `max_wait` 定时器；`policy_config.max_wait_ms` 预注册）
- [x] token 预算组批器（装箱 + 老化防饿死；**实测在本架构下预算不成为约束**，见 §9）

### S3 主实验
- [x] 定档：三档选点规则、`batch_target`、`token_budget`、CI 口径、run 时长（ADR 0004 + `conf/g3.yaml`，跑数据前 commit）
- [x] 攒批目标 `batch_target`（`batcher.py`；等够 N 个空槽才发车，N=1 保持 S2 行为；自检 +6 项）
- [x] token 预算从引擎闸门解耦（`policy_config.token_budget`，引擎仍 16,384 当安全上限；自检 +4 项）
- [x] pilot 10 组：容量探针（修掉"等槽数=target"的缺陷）、mid/high、二分定 high=3.0（§9 12-09 S3 行）
- [x] 12 份 manifest（1.2 / 2.67 / 3.0，`scripts/s3_make_manifests.py` 生成）+ 2 份补测档（3.4，不进 G3）
- [x] 跑完 12 组（+2 补测），逐组 `make accept` 10/10、边界校验 PASS（14/14）
- [x] 到达率–P95 TTFT 曲线（长短分开）：`results/s3_curves.html`
- [x] 吞吐 / 每秒输出 token / 峰值显存图（`nvidia-smi --loop-ms=200` 旁路采样，不进指标口径）
- [x] 转折点定位：拐点在 **3.0–3.4** 之间（3.4 是补测档、非平稳，只作定性）
- [x] 批次记录与 GPU 时间线对齐：`scripts/s3_gpu_step_align.py` → `results/s3_gpu_align.json`
      （离线单进程 + NVTX：批窗口 99.2% 被 GPU kernel 覆盖、起跑滞后 1.1–1.4 ms、1–5 批引擎与 GPU 时长差 ≤1.0 ms。
      服务路径的 EngineCore 子进程采不到，链条靠 S2 的 step↔ledger 补齐，见报告 known_gaps）
- [x] 批内 token 离散度与等待时间表：`results/s3_table.csv`

### S4 故障与规则
- [x] 拍板交接单 §5 四件事 → `conf/slo_v2.yaml`（预注册阈值/窗口/注入/基线）+ `docs/adr/0005`
- [x] `scripts/inject_fault.py` 三类故障（先做 `--dry-run` 重建；`s4_verify_inject.py` 25 项自检）
- [x] 正常 + 三类 × 3 seed 跑完（9 组，全部 100% success；accept 9/9、边界 9/9、replay 3/3）
- [x] 阈值规则诊断（`src/p1/diag/rules.py`，读 `conf/slo_v3.yaml`；`s4_verify_diag.py` 29 项）
- [x] 告警按事件合并表（45 条 → 19 个事件；1,366 个 request_id 全部可 join）
- [x] MTTD / 正常窗口误报统计（`eval/s4_mttd.py`；MTTD 6/21/36 s，误报 ttft 0/18、queue 1/18）

### S5 归因与混叠
- [x] 拍板交接单 §5 四件事 → `conf/s5.yaml`（预注册词表/打分/混叠/无关变更/评估）+ `docs/adr/0006`（D-30~D-34）
- [x] 协变量归因（到达率、队列长、生效配置值）——`src/p1/diag/attrib.py`，23 项自检
- [x] 首选根因排序 + `evidence_json` 指到 request_id/batch_id ——`src/p1/diag/rank.py`，19 个事件已落库
- [x] 混叠组 1（突发流量，并发不变）——`c-burst-s{101,102,103}`（2.67→4.6 rps @45 s）
- [x] 混叠组 2（正常序列，并发下降）——`c-conc-s{101,102,103}`（max_num_seqs 15→8 @45 s）
- [ ] 调到两组 P95 差 ≤ 预注册差值 —— **没对上**：最接近 16.3%（容差 10%）。同配置同 seed 两次跑差 52.4%，噪声大于容差；按 `fail_mode` 如实报（S5 报告 §4.4）
- [x] 插一次无关 config 变更，检查是否误判 —— `token_budget` 两臂各 3 seed，`attributed_config_keys` 从未出现它
- [x] 误诊 / 记录不足案例整理 —— 3 个「证据不足」（`f-conc-s102` w4 为主案例，`f-len-s102` w0 次之）；无误诊

### S6 处置撤销
- [x] 拍板交接单 §5 四件事 → `conf/s6.yaml`（预注册时段/判据/三类动作/账本语义/评估）+ `docs/adr/0007`（D-35~D-39）
- [x] 指令解析 + 提案生成（含影响面、预期收益、回滚方案）——`instruct.py`/`propose.py`，19 项自检；真实库扫 14 可提案 / 25 拒绝
- [x] 人工 approve 闸门 ——`gate.require_approved` 做成**开跑前**硬前置：未批准的 action 让 `make run` 直接拒跑（真实路径已验证）
- [~] 三类动作：恢复旧配置 ✓（a-conc 两组）/ 调容量 ✓（a-arrival pilot 两组）/ 长请求隔离**已实现但效果为负**（a-len-p3：混装批次 16→8，after 反而 +169%）
- [x] 观察窗统计（处置前后对比）——四段整窗池化；`a-conc-s103` 故障 1171 → 处置 232（−80%）→ 撤销 1213
- [x] undo 执行与验证 ——`a-conc-s103` 撤销回归 3.5%（容差 25%），且撤销后告警重新出现
- [x] action ledger ——链完整：proposed→approved→executed→observed→undone
- [x] **判据 v2**（G6 未过后）：`conf/s6_v2.yaml` + `agent/judge.py` + `_observe_v2`——锚从 fault 换成 baseline（D-40），撤销改「回到故障态 + 告警重现」（D-41），可复现改「两 seed 各过 + after 绝对差 ≤10%」；`s6_verify_judge` 36 项
- [x] **等槽阻塞修复**（D-42）：`_collect` 在「空槽>0 且另一侧有活」时截断本批、余下退回 pending 队首；`s2_verify_batcher` 新增「一侧等槽时另一侧仍能发车」10 项；隔离关闭时行为逐字不变（accept 10/10 + 边界 PASS 复核）
- [x] **只读复判工具**：`scripts/s6_rejudge.py`（永不提供 `--write`，因为复判不能写账本）
- [x] **补落库诊断**：`a-arrival-p17/p32`、`a-len-p3/p4` 从没跑过 `s4_diagnose`（空表 ≠ 没告警），补跑 `--write`；事件判据改数**越线窗**（数事件头会把「一直在越线」读成「静默」）
- [ ] **a-len 正式组**（`a-len-s101/s102`）——等槽修好之后才跑，且需先裁 G6；跑之前先测同 run 相邻窗的噪声底
- [ ] **G6 裁决书**：按 v1 判据冻结为「不通过」三条理由，v2 只对新数据生效（不给历史翻案）

> S6 第 4 步小结（12-10）：三次跑暴露三个时序问题，都修了，账本与数据的分界线逐次收紧——
> ①撤销把 apply 标成 undone 后写不进 observed（s101 账本永久缺一行，留作物证）；
> ②81 s 时 requests 还没落库，按库算 after 段拿到 0 条（s102 aborted，零数据）；
> ③改用内存算会漏掉在飞的最慢请求、把 after 段算好——方向恰好支持「处置有效」，不能拿它当结论。
> 最终口径：81 s 真撤销（config_changes 当场落），run 结束、请求落库后才按 observed→undone→observed 顺序补账本。
> 第 5–6 步结果：conc 类动作全部达成；arrival 只做到两条 pilot（撤销判据结构性失效）；
> isolate_long 未实现（详见 `docs/reports/S6-stage-report.md` §5/§7）。

> S6 第 7 步小结（12-10，判据 v2）：用户拍板三件事——①先出 `s6_v2` 修判据、G6 按 v1 冻结为「不通过」；
> ②`isolate_long` 走「等槽截断」而不是槽位分区；③可复现性改用「相对基线」。
> 落地：`conf/s6_v2.yaml`（D-40~D-42，v1 一字未改）+ `agent/judge.py`（判据纯函数）+ `_observe_v2` +
> `scripts/s6_verify_judge.py`（36 项）+ `scripts/s6_rejudge.py`（**只读**复判，永不提供 `--write`）+ ADR 0008。
> **判据的锚从 fault 换成 baseline**：after 相对基线 −0.6%~+6.8%（四 run），撤销 2.86×~5.41× 全部同向；
> 而 v1 的 fault 分母跨 run 差 2.4 倍，所以 v1 那两条判据的不稳是分母的锅，不是处置的锅。
> 等槽阻塞按 (a) 修：`空槽>0 且另一侧有活 → 截断本批、余下退回 pending 队首`，隔离关闭时行为逐字不变
> （`make accept` 10/10、`s2_check_boundary` PASS 已复核）。组批器自检 83→**93**。
> **两个实现级发现**（比判据更值钱）：①事件判据必须数**越线窗**、不能数**事件头**——S4 的事件合并会把
> 相邻窗并进同一条链，`a-len-p3` 处置段实测 2201/1349 ms 却"事件头 0"，那正好是「处置有效」的方向；
> ②`a-arrival-*`/`a-len-*` 五个 run **从没跑过 diagnose**，incidents 是空表 → v1 的第二条撤销判据
> 在它们上面不是"没成立"而是"没法判"，本轮补跑 `--write` 并把它写成 v2 的前置条件（缺数据记 `not_measured`）。
> 验收：`make test` **261**（+36）、组批器 **93**、边界 PASS、`make accept a-conc-s103` 10/10。
> **未做**：a-len 正式组仍未跑（要 GPU，且应先裁 G6）；同 run 相邻窗的噪声底仍未实测。

### S7 冻结与留出
- [x] 方案 `docs/handoff/S7-holdout-plan.md`（§9 三件已拍：a-len 留作探索 / 6 条逐条敲 / make eval 后再冻）
- [x] `git tag freeze`（2026-12-10，`795faf2`）——判据（`s6_v2.yaml`）/ 代码（含 `make eval`）/ holdout 名单**三件一起冻**；冻完只能改解释、不能改判据
- [x] holdout seed **901**（PLAN 原定，从未跑过）。**禁止用 101~104**：它们已参与 S6 的判断，尤其 `a-conc-s103` 是四条正结果之一
- [x] 每类 1 组 + 正常 1 组（conc / arrival / len / normal，共 4 组）；`a-len` 只作探索，不参与 G7 判定（方差 2.1×，N=1 判不了）
- [x] **判据不测排队 p95**：用 after 绝对 P95（±15%）、prefill（≤300）、混装批次数、事件级越线窗——依据 `S6-v2-stage-report.md` §8
- [x] **实现 `make eval`**（2026-12-10，`eval/s7_score.py`）：读 ground truth + 库，按 v2 判三条 + 事件；`--selftest` **14 项**（含 7 个负例：effect/undo/not_measured/no_fault/误报/eval_windows/非 holdout guard）；`make test` 288
- [x] 分数**只在 freeze 之后**写（已写）；`g7` **未打**；不通过的原因已写进 `S7-holdout-report.md`，**未改判据重判**

### S8 报告与仓库
- [ ] README（环境、启动、注入、回放、评测、清理命令）
- [ ] 逐事件结果表
- [ ] 完整调查记录（原始输入 / 查询 / 证据 / 操作 / 最终状态）
- [ ] 图表终稿
- [ ] 开发数据 vs 最终测试数据的划分说明
- [ ] 各程序可读字段说明（注入 / 诊断 / 评测）
- [ ] 依赖与数据许可

---

## 6. 实验矩阵与 run_id 命名

**命名规则**：`<组>-<变量>-s<seed>`，例：`m-short-fcfs-r1-s101`

| 组 | run_id 模板 | 数量 | 说明 |
|---|---|---|---|
| 主实验 | `m-{short\|mixed}-{fcfs\|budget}-r{1\|2\|3}-s101` | 12 | 2 负载 × 2 策略 × 3 到达率 |
| 正常流量 | `n-s{101,102,103}` + `n-s901`(holdout) | 4 | |
| 流量增加 | `f-arrival-s{101,102,103}` + `f-arrival-s901` | 4 | |
| 输入变长 | `f-len-s{101,102,103}` + `f-len-s901` | 4 | |
| 并发上限降低 | `f-conc-s{101,102,103}` + `f-conc-s901` | 4 | |
| 混叠对照 | `c-burst-s{101,102,103}` / `c-conc-s{101,102,103}` | 6 | 两臂同 seed；burst 定档后 commit 再跑（ADR 0006 D-33） |
| 处置验证 | `a-{conc\|arrival\|len}-s{101,102}` | 6 | 一个 run 内含四段（基线/故障/处置/撤销），两 seed 验可复现（ADR 0007 D-35；原 `-before/after` 两组设计已废） |
| pilot（不占正式 id） | `s3-pilot-*` | 3+ | 只在 pilot 阶段用；正式 12 组不占这些 id |

合计约 35 个 run，每 run 60–90 s，**机时 < 1 小时**。瓶颈是代码，不是算力。

**主实验矩阵的三个旋钮（ADR 0004，逐 run 预注册）**：

| 键 | fcfs 臂 | budget 臂 | 说明 |
|---|---|---|---|
| `policy_config.batch_target` | 8 | 8 | 等够 8 个空槽才发车；漏写会静默退回 1（= S2 行为，两版重合） |
| `policy_config.token_budget` | 不写（不看它） | 2048 | 引擎仍 16,384 当安全上限；2,048 是"不改引擎配置下最紧的预算" |
| `policy_config.max_wait_ms` | 50 | 50 | 沿用 S2 预注册值，两臂一致 |
| `workload.duration_s` | 90 | 90 | 60 s 在 2 rps 档只剩约 120 条，P95 抖 |
| `workload.discard_start_s` | `ceil(15/λ)` | `ceil(15/λ)` | 2→8、5→3、7→3；规则不变，λ 变了值跟着变 |

三档到达率的**正式值**在 pilot 实测两版容量后按 `conf/g3.yaml::design.rates_rule` 写入，
不许看结果挑点（low = 0.4×min(两版容量)、mid = 0.8×容量_budget、high = 1.15×容量_fcfs）。

**S4 故障 run 的基座（ADR 0005 D-24，逐 run 预注册）**：

| 键 | 值 | 说明 |
|---|---|---|
| `workload.prompt_mix` | short | 三类故障共用基座，只坏在不同维度；mixed 在 1.2 rps 就已 375 ms，250 ms 阈值对它无从谈起 |
| `workload.arrival_rate_rps` | 2.67 | 唯一"有 SLO 余量（213–228 ms）且已在 S3 跑过 3 次"的正常点 |
| `policy` | fcfs | `batch_target=8`、`max_wait_ms=50` 与 S3 一致 |
| `workload.duration_s` | 90 | 前 45 s 正常、后 45 s 故障（**中途切换**，D-24） |
| `workload.discard_start_s` | 6 | `ceil(15/2.67)`，规则不变 |
| `fault_onset_s` | 45 | 预注册；它是根因标签，只进 `eval/ground_truth/`（B.12） |

三类的 `to` 值由 pilot 定档，规则与实测依据写在 `conf/slo_v3.yaml::injection.classes`（跑正式数据前已 commit）：
`f-arrival` 2.67 → **6.0 rps**（4.0 被 pilot 证伪：未越过 short 负载容量，故障段与正常分不开）、
`f-len` short → **mixed**（长请求占 50%，沿用 S3 mixed 档比例）、
`f-conc` 服务侧并发上限 15 → **8**（降一半；代价是 8 == `batch_target`，退化为锁步串行批，报告须如实描述）。
run_id 仍按本表 `f-{arrival|len|conc}-s{101,102,103}`；pilot 用 `s4-pilot-*`，不占正式 id。

**S5 混叠组的基座（ADR 0006 D-33/D-34，逐 run 预注册）**：

| 键 | c-burst | c-conc | 说明 |
|---|---|---|---|
| `workload.prompt_mix` | short | short | 与 S4 的 f-* 同一基座，跨阶段可比 |
| `workload.arrival_rate_rps` | 2.67 → **4.6（pilot 定档）** | 2.67（不变） | X 扫描区间 [4.2, 6.0)；4.0 已被 S4 证伪。定档依据见 S5 报告 §4.4 |
| `config_changes` | 只插 `token_budget` 16384→1536 @60s | `max_num_seqs` 15→8 @45s + `token_budget` @60s | 无关变更两臂都插（D-34）；60 s 落在 w3，onset 在 w2 |
| `policy` | fcfs | fcfs | `batch_target=8`、`max_wait_ms=50` |
| `workload.duration_s` / `discard_start_s` | 90 / 6 | 90 / 6 | 与 S4 一致 |
| `fault_onset_s` | 45 | 45 | 只进 `eval/ground_truth/`（B.12） |
| seed | 101/102/103 | 101/102/103 | 逐 seed 差单列，判定用池化 |

对齐口径：`short.ttft.p95`，**故障段整窗 w2–w4 × 3 seed 池化**，|Δ|/mean ≤ 10%
（`conf/s5.yaml::ablation`）。pilot 用 `s5-pilot-c-*`，不占正式 id。

---

## 7. 数据模型与指标

**表**：`runs` / `requests` / `batches` / `config_changes` / `incidents` / `diagnoses` / `actions`
（`incidents` 只含外部可观测信息，不含根因；根因在 `eval/ground_truth/<run_id>.json`）

```python
client_lag   = sent_at          - planned_at        # 发车延迟（实现口径；G1-2 判它，ADR 0003 D-16）
arrival_lag  = arrived_at       - planned_at        # 真到达延迟（本节原式；含建连+accept，必须并列报）
queue_wait   = processing_start - enqueued_at
prefill      = first_token_at   - processing_start
decode_span  = finish_at        - first_token_at
ttft         = first_token_at   - arrived_at
decode_rate  = (output_tokens - 1) / decode_span
```

统计口径：长短分列；P95 附 n；成功率分母 = 提交数，`rejected/timeout/still_queued` 分列。

**置信区间口径（S3 起，ADR 0004 D-20，参数在 `conf/g3.yaml`）**：矩阵是单 seed，
每个条件只有一个 run，**跨 run 的抽样方差不存在**。所以 G3 的"CI 不重叠"只能来自
**单 run 内请求之间的 block bootstrap**：块长 = 一个批周期（`batches.submit_ns` 相邻间隔
中位数 × 到达率），重采样 1,000 次，percentile 法取 95% 区间；不用 iid（同批请求共享
`processing_start` 与批内尾效应，iid 会把区间做窄）。**只在稳态窗口算**；
λ > 容量的点 TTFT 非平稳（队列线性增长），P95 随观测时长漂移，**不参与 G3 判定**，
只报"发散"。

> `client_lag` 与 `arrival_lag` 必须**并列报**（ADR 0003 D-17）：前者测"我们准时发车了吗"，
> 后者测"请求准时到服务端了吗"。实测差距一个数量级——s2-smoke6 的 p99 分别是
> 0.035 ms 与 11.37 ms（差额 = 每请求新建 TCP 连接 + accept）。只报前者会把开环精度说好 10 倍。
> 历史 run（n-s101、smoke1–4）的 `client_lag` 含协程调度延迟，**跨口径不可比**。

**稳态窗口（v2，2026-12-09 定）**：开环泊松从空系统起跑时，前 `max_num_seqs / λ` 秒并发会一路爬到上限，
这段"冷启动堆积"不是稳态。n-s101 实测：t≈3.2 s 的 5 条请求 ttft 487–700 ms，对应 `engine.queue_wait`
362–559 ms（而服务侧 `queue_wait` 只有 0.05 ms）。所以：

- 每个 run 在 manifest 的 `workload.discard_start_s` 里**预注册**丢弃时长，随 manifest 哈希进库；
- 延迟统计只取 `[load_t0_ns + discard_start_s, ∞)`，mid 档 `15/3.5 = 4.3 s` → 取 **5 s**；
- 被丢弃的请求**不删**，仍在 `requests` 表，`summary.window.dropped` 单独报数报分布；
- **计数类指标**（提交数、成功率、失败分列）仍用全部请求，不受窗口影响。

不许按结果调 N：n-s101 上 `discard=3 s` 会让 p99 从 633 变成 **668 ms（更差）**，因为丢掉的 17 条都是快的。
N 只由 `cap/λ` 推出，且必须写在跑之前。

**MTTD 口径（S4 起，ADR 0005 D-26）**：两个数并列报，只报一个都是片面的。

```python
detector_lag    = detected_at_ns - window_end_ns     # 规则引擎在窗口关闭后多久跑完
onset_to_detect = detected_at_ns - fault_onset_ns    # 真实 MTTD：故障发生到告警
```

`detector_lag` 由 `incidents` 的 `CHECK (detected_at_ns >= window_end_ns)` 强制非负，
预期 ≈0 —— 它衡量实现，不是系统，接近 0 不算成绩。
`fault_onset_ns` 是注入信息＝根因标签，按 B.12 只存在 `eval/ground_truth/<run_id>.json`，
`incidents` 表不加这个字段，`onset_to_detect` 由 `eval/` 下程序 join 现算。
每类只有 3 个 seed，报 min/median/max 散点，不报置信区间。

---

## 8. 目录与命令

```
D:\AIOps\
├── AGENT.md  PLAN.md  Makefile  pyproject.toml
├── conf/{slo.yaml, service/default.yaml, runs/<run_id>.yaml}
├── src/p1/{service, observe, loadgen, diag, agent, metrics}
├── eval/           # ground_truth, 打分, holdout
├── scripts/        # inject_fault, replay, report_figs
├── artifacts/      # 忽略
├── results/<run_id>/
└── docs/           # ADR、阶段报告（reports/S0-stage-report.md …）
```

`make env / serve / run / replay / accept / eval / clean` —— 已实现；
`make inject / diag / report` 仍属 S4/S5/S8，尚未实现（`eval` 已于 2026-12-10 落地，见 `eval/s7_score.py`）。

---

## 9. 进度日志（追加，不改历史）

| 日期 | 阶段 | 做到哪 | 门禁 | tag | 下一步 |
|---|---|---|---|---|---|
| 12-07 | 准备 | 任务书解读、决策锁定、`AGENT.md` 与本文档建立 | — | — | S0：WSL 装环境，回填 §3 |
| 12-08 | S0 | 清单 1–3 落地：cc8.6/24 GB 确认；Python 3.12.16 venv（ext4）+ vLLM 0.34.0 + torch 2.14.0+cu130；`torch.cuda` 与 bf16 自检通过；vLLM 平台自检 `NvmlCudaPlatform`、cap 8.6。环境决策见 `docs/adr/0001` | G0 未过（待五段计时 + CUDA event 对齐） | — | S0 第 4 步：单条 prompt 生成，记 KV cache size / 峰值显存 |
| 12-08 | S0 | Qwen3-8B 权重落地 `~/models/Qwen3-8B`（rev `b968826`，15.26 GiB，5 分片逐片 size 对账 + safetensors 头解析 + index 映射 + tokenizer 实转全 PASS）。Xet 通道失败一次，`HF_HUB_DISABLE_XET=1` 续传成功（见 ADR 0001 D-5） | G0 未过 | — | S0 第 4 步上半：vLLM 加载模型跑单条生成 |
| 12-08 | S0 | 清单 4 完成：单条生成跑通（短 11 tok、长 384 tok，各出 64 token，greedy）。加载 40.1 s（含 torch.compile 11.7 s）；KV 26,624 token / 3.81 GiB；峰值 23,414 MiB；后端 **FLASH_ATTN**（证实 FlashInfer 缺失无影响）。补装 gcc 15.2：`torch.compile` 缺 C 编译器导致首次失败（ADR 0001 D-6）。`AGENT.md` A.4 按实测改为 144 KiB/token + 约束式 | G0 未过（待五段计时 + CUDA event 对齐） | — | S0 第 5 步：FastAPI + SSE 流式接口 |
| 12-08 | S0 | 清单 5–6、8 完成：`/healthz` `/info` `/generate`(SSE) 跑通，三条用例 PASS；五段打点落 JSONL，第二路取 vLLM `RequestStateStats`；双路对齐 prefill Δ≈1.6 ms、ttft Δ≈0.8 ms、逐点差 <1 ms；tokenize 单列 0.198–0.618 ms。**关掉缓存开关后 KV 池 26,624→32,256**，`max_num_seqs` 改 15。踩坑：engine `arrival_time` 是 wall clock，与其他 monotonic 时间戳混算得 -1.79e12 ms（ADR 0001 D-8） | G0 未过（差分项：GPU 事件侧） | — | S0 第 7 步：GPU 事件对齐（nsys 或退化为 cuda.Event 上界 + known_gaps） |
| 12-08 | S0 | token 预算扫描（2048/4096/8192/16384）：2048 下 15×200 被拆成 1+10+4，4096 起同 step 可进 14（落单的 1 是客户端逐条提交）。定 `max_num_batched_tokens=16384`：让约束回到 KV 20,992 与 seqs 15，而非调度预算假象。长输入 1114 tok 各档均 OK（prefill 255 ms）。**KV 池同预算两次差 16%（27,136 vs 32,256）→ S3 前必须用 `--kv-cache-memory` 钉死**。服务在新配置下复验 PASS | G0 未过 | — | S0 第 7 步：GPU 事件对齐 |
| 12-08 | S0 | 清单 7 完成：装 nsys 2026.1.3（NVIDIA wsl 仓库，Ubuntu 源只有认不了 CUDA 13 的 2023.4）；Profiler API 卡窗口 + `--cuda-graph-trace=node`；GPU span 62.65 / 1580.44 ms，与我方差 **−3.42 / −3.54 ms**，与引擎差 −1.32 / −1.16 ms，两次独立运行一致 → **G0 的 <5 ms 口径达成**（ADR D-12） | **G0 差两项**：三档到达率标定、`conf/slo.yaml` | — | S0 第 9 步：最小 open-loop 发送器 + 三档到达率标定 |
| 12-08 | S0 | 清单 9 完成：最小 open-loop 负载器（泊松、固定 seed 101、prompt 池预 tokenize、不等前一条返回）；七档 20 s 窗口跑出容量拐点 **3.5~3.75 rps**：3.5 引擎排队 0.01 ms、3.75 首现 77.7 ms、4.0 过载 425.8 ms（TTFT 563 ms）。定档 low=0.5 / mid=3.5 / high=4.0，SLO 建议 250 ms | G0 差 slo.yaml | — | S0 第 10 步：slo.yaml + 收尾 |
| 12-08 | S0 | 清单 10 完成：`conf/slo.yaml` v1 预注册（SLO 250 ms、告警三条、混叠对照容差 10%），§3 全部填满无 TODO，S0 10/10。**G0 通过**：段耗时 vs GPU 事件最大 3.54 ms < 5 ms、tokenize 单列 0.198–0.618 ms | **G0 通过** | `g0` | S1：schema + 观测落库 + 正式负载器 + make accept |
| 12-09 | S1 | 清单 1 完成：`src/p1/observe/schema.sql` 7 张表（STRICT、外键、状态枚举、账本触发器），`scripts/s1_verify_schema.py` 20/20 PASS。口径：只存原始量不建派生列（B.8）、actions 一行=一次状态迁移（B.15） | G1 未过（S1 2/7） | — | S1 第 2 步：SQLite writer + runs 落库 |
| 12-09 | S1 | 清单 2 完成：`observe/db.py`（版本闸/WAL/事务）+ `observe/writer.py`（provenance/行构造/契约校验），`scripts/s1_verify_writer.py` 33/33 PASS。**SSE `done` 事件补五个原始 ns + `engine_metrics_s`**（原先只有派生 ms，B.7 的"五段真实落库"无从谈起）。schema v1 两处修订：planned_ns 与 arrived_ns 放开为可空，status 增 `client_overflow`（负载器丢弃≠服务端拒收，且不进分母） | G1 未过（S1 2/7） | — | S1 第 3 步：正式 open-loop 负载器 |
| 12-09 | S1 | 清单 3 完成：`loadgen/open.py`（计划先行 → 照单发车；泊松间隔；长短两档 prompt 池按 token 数建，预 tokenize 后不再 encode；自旋 1 ms 到点）+ `scripts/s1_verify_loadgen.py` 18/18 PASS。同 seed 序列 hash `adfe0961…` 可复现、换 seed 变；30 s @3.5 rps 对假服务跑 103 条全 success，`client_lag` p50 0.048 / p99 1.335 ms（G1 的 5 ms 线有余量）；纯 sleep 对照 p99 1.789 ms。记录已能整批入库并在库里重算 lag/ttft | G1 未过（S1 3/7） | — | S1 第 4 步：`make run` + manifest 校验 |
| 12-09 | S1 | 清单 4 完成：`make run` 端到端跑通 **n-s101**（212 条全 success，ttft p50 119.9 / p95 211.5 / p99 632.9 ms，lag p99 1.17 ms，SLO 250 PASS，git_dirty=0，213 行落库含 1 条 warmup）。**发现两个真问题**：①关停顺序——`killpg(SIGTERM)` 直接打死 EngineCore，主进程 output_handler 抛 `EngineDeadError`；改为先给主进程 SIGINT 走 lifespan，验证 26.2 s 启动 / 3.3 s 干净停止 / 0 ERROR。②3 s 冷启动堆积：5 条请求 ttft 487–700 ms，对应 `engine.queue_wait` 362–559 ms，而服务侧 queue_wait 仅 0.05 ms——再次证明"是否排队只能看 engine.queue_wait" | G1 未过（S1 4/7） | — | 定稳态窗口规则 |
| 12-09 | S1 | 定**稳态窗口规则**：`workload.discard_start_s` 进 manifest 预注册、随哈希落库；延迟统计取 `[load_t0+discard, ∞)`，计数类指标不受影响；丢弃段不删数据、单独报。schema 升 **v2**（runs 增 `discard_start_s` / `load_t0_ns`）+ v1→v2 加法迁移（真实库已迁）。`scripts/window_stats.py` 对账 n-s101：discard 0/3/5/8 s → p95 211.5/**214.3**/186.3/188.1、p99 632.9/667.7/**225.1**/225.1、>250ms 6/6/**1**/1；丢弃 25 条（p50 145.6）。**3 s 反而更差**，说明 N 只由 cap/λ 推、不按结果调。`make test` 72 项全过 | G1 未过（S1 4/7） | — | S1 第 5 步：`make replay` 序列 hash 校验 |
| 12-09 | S1 | 清单 5–7 完成：`make replay` 比对 `46ce2dd7…` **REPLAY OK**；`scripts/s1_lag_probe.py` 0.5 rps × 60 s 测四种自旋（n=34）：纯 sleep p99 7.33 / spin1 4.02 / spin5 2.34 / **spin10 0.074 ms** → 归因为 `asyncio.sleep` 最多晚醒 ~7 ms，自旋窗口小于过冲量时完全无效，默认改 10 ms（ADR 0002 D-15）。`scripts/s1_accept.py` + `make accept` 固化 G1 十条判据 → **10/10 PASS**。另加 `--resummary`：从库重算历史 summary（n-s101 重算后数字一字未变，仅新增 window 块） | **G1 通过** | `g1` | **S2 从 `docs/handoff/S2-handoff.md` 开始**（组批两版 + G2 边界对齐；开工前先跑 `make test/replay/accept`） |
| 12-09 | S2 | **探针先证伪了交接单 §5 的 gather 方案**：15 条 gather 提交 12 次只有 1 次落进同一 step，其余拆成 [8,7] [9,6] [12,3] [14,1]，晚到 2–4 条 prefill 晚 12–14 ms；根因是 `EngineCore._process_input_queue` 收到第一条就退出阻塞等待、只排空那一刻队列里的消息就 step。改用 `pause_generation(mode=keep)` 冻调度 → add 整批 → resume，极差恒 0.000 ms（7/8 批）；绕开公开封装里固定 20 ms 的 sleep，开销 21.0→1.1–1.6 ms/批。**顺带查出 KV 池同配置两次跑 20,992 vs 5,120 token（4 倍）**，长批被拆 4 波、极差 6.8 s，故新增 `conf/service/pinned-kv.yaml` 钉到 3,095,396,352 B（328 blocks = 20,992） | G2 未过（第 1 步进行中） | — | 定派发模型 |
| 12-09 | S2 | 第 1 步 + 第 4 步完成：准入队列 + barrier 提交（自检 29/29），smoke1（严格串行）G2 39/39 但 TTFT p95 **1841 ms**；改自由槽位后 smoke2 G2 **207/207**、极差全 0.000 ms、TTFT p95 **167 ms**（SLO PASS）。smoke3 验 ledger 落库：205 批、212 条全 join、孤儿批 0、`s2_check_boundary --run-id` 205/205 PASS。**两个待解决**：①批大小均值 1.03（fill_ratio 0.069）——3.5 rps 在最终配置下远未饱和，没有 max_wait 就没有可凑的批；②D-13 的 0.5/3.5/4.0 是 S0 旧配置标定，需在最终配置下重标 | G2 未过（待重标到达率 + max_wait） | — | 重标容量 → max_wait → budget |
| 12-09 | S2 | 第 5 项完成：FCFS 组批器接上 max_wait（自检 37/37）。smoke4（W=50 ms）对照 smoke3（W=0）：批数 205→181、均值 1.03→1.17、fill 0.069→0.078、`max_wait_ms` p50 0.08→50.5（定时器签名）；代价是 `queue_wait` p50 42.9→91.1、TTFT p95 184.8→**238.8 ms**（SLO 只剩 11 ms 余量），prefill 未变（77.6→79.3，屏障仍干净）。G2 库里判 181/181 PASS、极差全 0.000 ms。warmup 改填一批后 5 s 窗口仍成立（p95 278.6→238.8、p99 820.8→285.1，8 s 不再改善）。**查出两个真问题**：①`make accept` 的 `latest_finished` 按 `started_ns` 排序，而那是 perf_counter_ns（per-VM 单调钟），WSL VM 重启会归零——库里出现 smoke2=467 s / smoke3=71.7 s 的倒挂，导致它一直在验旧 run；改按 rowid 排序后才发现smoke4 的 `client_lag` P99 **5.347 ms** 越过 G1-2 的 5 ms 线（3/212 条，max 9.796）。②那 3 条的落点在四个 fcfs run 里逐条重合（t=7.96/34.59 s…）、max 恒 ≈9.79 ms≈自旋窗口，passthrough 为 0——推断是 sleep 过冲超过 10 ms 自旋窗（D-15 记录过的失效模式），**未单独立项验证** | G2 未过（差 token 预算版 + 到达率重标） | — | 重标容量 → budget 装箱 |
| 12-09 | S2 | 第 3 项完成 + 到达率重标（自检 50/50）。**重标结果**：在飞并发峰值 15、均值 13.7 时按「首提交→末完成」窗口算吞吐——cal-6=5.4 rps、cal-14=5.88 rps、smoke3=3.45 rps（到达受限），**真实容量 ≈ 5.5–5.9 rps**，不是此前估的 9.4；D-13 的 high=4.0 rps 仍在容量以内，三档需整体上移到 2/5/7 量级。**token 预算在本架构里不成为约束**：短档批内 token 最大 1,414、长档 11,524，预算 16,384 从未触及，跳过/老化/强制单发全为 0——因为批大小受「同时释放的槽数」限制（观测最大 10 条，达不到 max_num_seqs=15），不是受 token 预算限制。12 rps 下两版几乎重合：fcfs p95 18,568 ms / budget 19,068 ms，边界 111/111 与 96/96 PASS、极差全 0.000 ms。**另查出**：`batch_id` 随 SSE done 事件回传，still_queued 的请求收不到 done，库里的批就成了「无请求指向的空批」——边界脚本已能区分「判不了」与「不一致」 | G2 未过（两版不可区分） | — | 定 S3 的到达率与 max_wait 组合 |
| 12-09 | S2 | **G2 通过**。收尾时 `make accept` 卡在 G1-2（client_lag P99 5.347 ms>5）。第一次归因为 sleep 过冲、把自旋 10→20 ms，实测反而 15.887 ms，假设证伪。真因：`sent_ns` 记在 `_one()` 协程内部，测到的是「任务被事件循环调起」的延迟，不是发车延迟；自旋越久积压越多，所以加宽窗口帮倒忙。把记点移到 `create_task` 之前（自旋退回 10 ms）后 P99 **0.035 ms**。同时补出 `arrival_lag`（PLAN §7 原式 arrived−planned）：p99 **11.37 ms**，差额是每请求新建 TCP 连接+accept——只报 0.035 会把开环精度说好 10 倍，故两者并列报（ADR 0003）。验收 run `s2-smoke6-fcfs-w50-s101`：accept **10/10**、边界 182/182、极差全 0.000 ms、make test 72/72、组批器自检 50/50 | **G2 通过** | `g2` | S3：定到达率三档与 max_wait 档位 |
| 12-09 | S3 | **定档 + 杠杆落地（未跑 GPU）**。接手先复验：make test 72/72、组批器 50/50、accept 10/10。**查出交接单 §6 方案 B 有两处错**：①`app.py` 里 `token_budget` 直接取引擎 `max_num_batched_tokens`，所以"降预算"实际是改引擎配置（=新实验组）；②降引擎闸门会同时约束 fcfs——8 条长请求 8,800 token 被拆成两个 step，G2 边界当场失效。改为**服务层解耦**（`policy_config.token_budget`，引擎仍 16,384 当安全上限，断言 ≤ 上限）。另加 `batch_target`（等够 N 个空槽才发车，N=1 保持 S2 语义）。四件事定档：三档先 2/5/7 跑 pilot 再按实测容量重标、A+B 组合（target=8 + budget=2048）、单 run 内 block bootstrap、90 s + `ceil(15/λ)`。自检 **61/61**（新增 11 项）、make test 72/72 | G3 未过（pilot 未跑） | — | pilot 3 组：确认两版分开 + 实测两版容量 |
| 12-09 | S3 | **pilot 10 组 + 12 组主实验 + G3 通过**。①**容量探针抓出我的实现缺陷**：v1 是"先等 8 个空槽再装箱"，budget 装 2.43 条也等 8 个槽，每轮白等 5.6 个 → 两版容量都塌到 2.92 rps、延迟相同（差 5%）。改成"等本批实际用到的槽数"后 budget 并发 8.4→12.9、容量 2.92→**3.50**，fcfs 对照臂几乎不变（2.92→2.97）。②**定档**：mid=min(0.8×cap_budget, 0.9×cap_fcfs)=2.67（两条规则在容量只差 18% 时打架，取 min 并记录）；high 改为"fcfs 仍平稳的最大到达率"，二分得 **3.0**（3.2 的 rho 0.323、3.4 的 0.324 越线被排除）。③**12 组跑完**（1.2/2.67/3.0，mixed|short × fcfs|budget，seed 101，90 s），14 次 accept 10/10 + 边界 PASS，全部 100% success 零丢弃。④**G3 PASS**：3.0 rps / mixed / short，fcfs p95 **2,204** [1,937,2,324] vs budget **1,768** [1,462,1,896]，差 **+24.7%**、CI 不重叠、两版 rho 0.091/0.120 平稳。机制：fcfs 偶发大批（批内 token p95 2,424 > 预算 2,048）→ prefill p95 670 ms vs budget 425 ms → 尾部差一倍。⑤补测 3.4 两臂把曲线右端补上（fcfs 6,052 vs budget 2,055），但同配置同 seed 两次运行平稳性结论相反（0.324 vs 0.104），**预注册排除、只作定性**。⑥三条已知弱点：12 组都没饱和（吞吐=到达率）、`batch_target` 基本没咬住（批 1.06–1.41）、pilot 与正式跑 p95 差 57% 说明 run 间方差大 | **G3 通过** | `g3` | S3 阶段报告 → S4 故障注入 |
| 12-09 | S3 | **GPU 时间线对齐（交付物 5 的后半）**。服务路径采不到：`--cuda-trace-scope=system-wide` 在 WSL 非 root/paranoid=2 下直接 Fail；默认 `process-tree` 跟不进 vLLM spawn 出来的 EngineCore（报告里 53 条 RUNTIME、0 条 KERNEL）；`VLLM_ENABLE_V1_MULTIPROCESSING=0` 对 AsyncLLM 不生效；nsys 2026.1.3 无 `--attach-pid`。改用**离线单进程 + NVTX 区间**（`scripts/s3_gpu_step_align.py`）：6 批 × 3 条，每批窗口 99.2% 被 GPU kernel 覆盖、kernel 起跑滞后 1.1–1.4 ms、收尾滞后 0.8–1.2 ms、1–5 批引擎 step 与 GPU 窗口差 ≤1.0 ms（batch0 含首次 KV 分配，差 22.6 ms）。链条：服务 ledger==引擎 step（S2 的 1,203 批）+ 引擎 step==GPU 一次连续 prefill（本次），两段拼起来才叫"批次记录与 GPU 时间线对齐" | **G3 通过** | `g3` | S3 阶段报告 |
| 12-10 | S4 | **交接复验 + 四件事拍板（未写业务代码）**。复验：`make test` 72/72、组批器 63/63、`make accept RUN_ID=m-mixed-fcfs-r3-s101` G1 10/10（n=266，client_lag p99 0.019 ms）。从 `main`(`d7b02b3`) 切 `s4`。只读翻库拿到四条改判据的事实：①引擎侧 `queue_wait` p95 在 14 个 run 上恒 **1.0–1.5 ms**（含 3.4 rps 过载档）→ v1 那条 50 ms 规则确认是死规则；②交接单的 4 个"正常"候选里 `m-short-budget-r2` 在非重叠 15 s 窗有 **2/6 越线**（整段 228 掩盖了尾部），`m-short-*-r1` 整段 258–263 本就越线 → 真正常只有 3 组；③W=10/15/20/30 在干净 run 上误报**都是 0**，而 30 s 窗在 90 s run 只余 2–4 个 → 缩短窗口零代价；④schema 的 `detected_at - window_end` 只量检测器延迟，真实 MTTD 需要 `fault_onset`。拍板：v2 重写三条（engine 退役→服务侧 `queue_wait>200`）、三类**中途切换**（45 s 切换、共用 short@2.67 基座）、窗口 **15 s 非重叠**、误报基线 **3 组 18 窗**。另记一条已知风险：250 ms 阈值在基线上余量仅 **0–4 ms**（次高 246、最高恰 250 压线），误报预计真实发生，不因此改阈值 | G4 未过（链路未建） | — | `scripts/inject_fault.py`（先 `--dry-run` 验可重放） |
| 12-10 | S4 | **注入计划生成器（只做重建，未跑 GPU）**。`scripts/inject_fault.py`：三类故障按 `conf/slo_v2.yaml::injection` 生成 manifest，**故障不写成"故障"**——manifest 只声明 `workload.phases`（换载）与 `config_changes`（改并发上限），"这次变更属于哪类故障"只写 `eval/ground_truth/`（D-27，B.12 的可执行版）。三类 dry-run：`f-arrival` 300 条/指纹 `1ffa8650`、`f-len` 250 条/`71b9715b`、`f-conc` 236 条/`8aba4169`，**两次重建均一致**。三条硬性质：①onset 前 116 条与纯正常 run 前缀**逐条相同**（三类共用同一段正常对照，故障段差异可唯一归因）；②`f-conc` 整段序列与纯正常 run 相同（单因子：只改配置不改负载）；③manifest 序列化后不含故障类别，且带负向测试（故意塞泄漏必须被抓到）。`loadgen` 加相位支持后**单相位指纹逐位不变**（`adfe0961…`），`make replay m-mixed-fcfs-r3-s101` 仍 `887bd52…` REPLAY OK。新增 `scripts/s4_verify_inject.py` **25 项接进 `make test`（97 项）**。踩坑：manifest 的 notes 起初写了"f-conc 类"，等于把类别交给 `run.py` 读——已修并被新断言挡住；循环变量 `$f` 又被 Git Bash→wsl 中间层吃掉（陷阱 10 第三次） | G4 未过（链路未建） | — | `src/p1/diag/rules.py`（先用库里已有 run 跑通，不占 GPU） |
| 12-10 | S4 | **规则诊断 + 事件合并（链路在真实库上跑通，未占 GPU）**。`src/p1/diag/rules.py`（窗口→判据→incident）+ `writer.incident_row` 契约校验 + `db.insert_incidents`/`clear_incidents` + `scripts/s4_diagnose.py`。口径：窗口 15 s 非重叠、从稳态窗起点起算、**残窗不评也不进误报分母**、窗口归属看 `planned_ns`、`client_overflow` 不进 `error_rate` 分母（B.9）、`detected_at_ns = window_end_ns`（D-28：窗口关闭即评估；不写 `now_ns`，那是 per-VM 钟）。**误报基线 3 组 18 个整窗 → 0 告警**；对照：`m-mixed-fcfs-r3` 4 窗全越线（short 2278/406/2023/2519、服务侧排队 1567/319/1653/1868）合并成 **2 个事件/9 行**，`m-short-budget-r2` 的 256/264 两窗合并成 1 个事件（与拍板时排除它的理由一致）。落库后 **165 个 request_id 全部 join 回 `requests`**（C 红线）；窗口倒挂/检测早于窗末/合并指向异常均为 0。新增 `scripts/s4_verify_diag.py` **29 项接进 `make test`（126 项）**，其中含两条负向测试（伪造 request_id 必须被抓到；`--replace` 要能过自引用外键）。踩坑：`clear_incidents` 被 `merged_into` 自引用外键挡住，必须两步删。**新发现的口径限制**：mixed 档每窗只有 21–29 条 short，已有窗跌破 `min_samples=20` 判"判不了"（`m-mixed-fcfs-r3` 的 w04 n=19）→ `f-len` 的主信号应是服务侧排队而非 short p95（ADR §12） | G4 未过（三类故障未跑） | — | 三组 pilot（`s4-pilot-*`）验证三类能被检出 |
| 12-10 | S4 | **热改入口 + 4 组 pilot；v2 阈值被 pilot 证伪 → 出 v3**。`batcher.set_max_num_seqs`（两条硬约束：≥1、≥`batch_target`——后者是"永久阻塞且不报错"的命门）、`POST /admin/limit`（默认关闭，只给声明了 `config_changes` 的 run）、`run.py::apply_config_changes`（到点执行、**每条立即落 `config_changes` 表**、记实际生效时刻、失败即抛）。pilot 实测：`f-conc` 热改 15→8 生效（偏 +6.5 ms，标 `degraded_to_serial`）；4 组全部 100% success 零超时。**两个关键发现**：①`short.ttft > 250` 在 **4/4 个 pilot 的故障前窗误报**（266–274 ms）——v2 拿**整段 run** 的 p95 阈值去判 **15 s 窗**的 p95，口径错了（整段 n≈210 时 p95 是第 11 大值，窗内 n≈40 时是第 2 大值，方差差一个量级）；②`f-arrival@4.0` **根本没越过 short 负载容量**，故障段 266–296 与故障前 274 分不开。改出 `conf/slo_v3.yaml`：TTFT 阈值 250→**350**（正常整窗最大 274，+28%）、`f-arrival.to` 4.0→**6.0**（故障段 1760/5780/15549 ms）；`queue_wait>200` 与 SLO 250 **未改**。v3 下复判：**故障前窗 0/8 误报**，三类都在 w2 检出，`onset_to_detect` 均 6.00 s、`detector_lag` 0.00 s。误报率（`eval/s4_mttd.py`）：跨 run 15 窗 0/15、故障前段 8 窗 0/8；`error_rate` 全程未激活（本轮最慢请求仍 < 120 s 超时线）。新增 `eval/s4_mttd.py`（唯一读 ground truth 的地方）。`make test` 126 项、组批器 71 项全过。**代价已写进 ADR §13**：三类 MTTD 无区分度（窗口粒度即分辨率），且这次修正让检测**变难**（最弱故障窗与阈值余量 +69%→+21%），不是变简单 | G4 差正式 9 组 | — | 跑正式 `f-*-s{101,102,103}` 9 组 |
| 12-10 | S4 | **正式 9 组跑完，G4 六项判据全部出数**。`f-{arrival,len,conc}-s{101,102,103}`：请求数 400/348/390、250/233/236、236/216/253，**9 组全部 100% success、零 rejected/timeout/overflow**；热改执行延迟 +10.3/+7.0/+13.5 ms。检出 **9/9**；MTTD 散点按 seed 拉开成 **6 / 21 / 36 s**（pilot 阶段三类都等于 6 s，是单 seed 的假象），`detector_lag` 恒 0。告警 45 条 → **19 个事件**（26 条 merged_into；`f-len-s102` 出现三段，w0 误报独立成事件，说明合并只认窗口相邻、不会把误报吞进真事件）。证据里 **1,366 个 request_id 全部 join 回 requests**，窗口倒挂/检测早于窗末/合并异常均 0。**误报不是 0**：`service.queue_wait>200` 实测 **1/18**（5.6%，`f-len-s102` 的 w0 = 202.3，在 onset 前 24 s），`short.ttft>350` 0/18 但最大 346.1（**余量仅 +1%**）；跨 run 基线两条都 0/15。`error_rate>1%` **9 组一次没响**（最慢请求仍 < 120 s 超时线）。验收：`make accept` **9/9 全 10/10**、边界校验 **9/9 PASS**（含 f-conc 降上限后）、`make replay` **3/3 OK**、`make test` 126/126、组批器 71/71。**修了一个验收工具缺陷**：`s1_accept.py` 重建序列没带 `phases`，导致 6 组 phased run 的 G1-1 假失败（f-conc 单相位所以过）——差点被当成数据坏了白扔 6 组 run。阶段报告 `docs/reports/S4-stage-report.md` | **G4 通过** | `g4` | 合 main`2c1907f`、打 tag `g4`；S5 交接单已写 |
| 12-10 | S5 | **接手复验 + 四件事拍板 + 预注册（未写业务代码）**。从 `main`(`ae09fd8`) 切 `s5`。复验：`make test` **127/127**（交接单写 126，多出 1 项是 `ad6cebe` 给 `s4_verify_diag.py` 加的「engine 死规则不在当前版本里」，**交接单数字没同步，不是回归**）、组批器 **71/71**、`make accept RUN_ID=f-arrival-s101` **G1 10/10**。拍板：①混叠两臂**全部新跑**（现有 P95 差 3–6 倍；且 `set_max_num_seqs ≥ batch_target` 把 conc 臂卡死在 8，只能弱化 burst 臂）；②P95 对齐用**故障段整窗 w2–w4 × 3 seed 池化**（整段 p95 会被逐条相同的正常段稀释成假对齐）；③「无关变更」改 `token_budget`——fcfs 的 `_pack()` 首行就 return，**结构上可证明为 no-op**，比 max_num_seqs 15→14「幅度小」更硬；④误诊案例按 A→B→C 优先级从真实数据取，不编。配套：`conf/s5.yaml`（4 项词表 + 12 个 term 的加性打分 + 混叠/无关变更/盲化评估 + known_limits）、`docs/adr/0006`（D-30~D-34）。**两个自检发现**：`batch_token_up` 最初指向了一个没有基线的协变量（已改 `batch_token_p95_ratio`）；`error_rate` 协变量恒 0 只能登记为「无信息」，不许当成「已覆盖」 | G5 未过（链路未建） | — | 协变量抽取（纯读库）：`src/p1/diag/attrib.py` |
| 12-10 | S5 | **协变量 + 归因链路跑通（19 个事件落库，正确率出数）**。`attrib.py`（23 项自检）+ `rank.py`（22 项）+ `diagnosis_row`/`clear_diagnoses` + `s5_attribute.py` + `eval/s5_score.py`；`make test` **172 项**。九组正式 f-* 的 19 个事件全部落 `diagnoses`，**指针 join 0 缺失**（request 345 / batch 136）。**首选根因正确率 16/18 = 88.9%**（onset 后）；onset 前 1 个事件（`f-len-s102` w0 误报窗）给空根因，`pre_onset_attribution_rate` = 0/1。**两个错都出自同一机制**：`f-conc-s102` 的首报在 **w4**（MTTD 36 s），而 `config_lowered_recent` 只回看 15 s，45 s 的下调距 w4 已 21 s → 主证据丢失，最高分只剩 0.20 → 判"证据不足"。这是**规则的结构性弱点**（把"配置下调"当事件而非状态），不是实现 bug——定义在 `conf/s5.yaml` 里写死了回看窗，我**没有事后改它**（B.10），如实当 G5 的"记录不足"案例报。另两条发现：①`batch_token_p95_high`（2048）实测一次没触发（批内 token p95 126–1171），与 S4 的 engine 死规则同构；②`window_index_of` 传"窗末纳秒"容易把 w2 当 w3（自检里踩了一次，红的是测试预期不是代码）。**修了两处测试预期**：tie-break 断言写成"前两名 = 顺序表前两名"（错，长度类型分数本就不同），改为检查排序不变式 | G5 未过（差混叠） | — | 混叠 pilot 定档 c-burst 的 `to` |
| 12-10 | S5 | **混叠六组跑完 + 对齐失败 + 报告**。代码：`s5_align.py`（池化 + 逐窗）、`s5_make_manifests.py`、`eval/s5_score.py --set`。GPU：pilot 2 组（4.6/5.0）、正式 `c-conc-s{101,102,103}`（236/216/253 条，全 success）、`c-burst-s{101,102,103}`（333/290/336，全 success）。**对齐没对上**：burst 池化 **562.1** vs conc **661.9**，|Δ|/mean **16.3%**（容差 10%）；逐 seed 48.2/23.6/23.2%。**原因是噪声不是调不够**：同一份 manifest（除 run_id/notes 逐字相同）同 seed 跑两次，4.6 档池化 640.3 vs **374.5**（差 52.4%，比值 1.71×）；conc 跨 seed 极差 3.7×。按 `tuning.fail_mode` 如实报，**不用正式数据回头调 X**。**两臂形状不同**：burst 单调上升（287/334/588），conc 是"某窗尖峰+其余贴地"（273/1057/217），`c-conc-s102` 三窗 227/262/221 **零告警**——conc 臂的检出本身是 seed 依赖的。**归因不被混叠动摇**：c-* 11 个事件 **11/11 判对**，靠的是 rps 比与生效配置值，不是 P95 大小。**无关变更 6/6 执行、0 次误判**：`attributed_config_keys` 全集只有 `max_num_seqs`，而 `observed_config_keys` 里确实出现过 `token_budget`（看见了、记下了、排除了）。**修正一个自己的预测**：第 3 步说 `batch_token_p95_high` 可能"一次都不触发"，跑完 15 组发现它触发过 1 次（`f-len-s103` w2 批内 2,126），且未改变任何判定——正确说法是"几乎不起作用"。验收：`make accept` 6/6、边界 2/2、`make test` 172/172、组批器 75/75、指针 345/187 join 0 缺失。阶段报告 `docs/reports/S5-stage-report.md` | **G5 判据出数**（正确率 88.9% + 3 个记录不足案例；混叠按 fail_mode 报未对齐） | — | 合 main 前全绿复核 → S6 |
| 12-10 | S5 | **合 main + 打 tag `g5`**。`git merge --ff-only s5` → main `b6bffab`（62 文件 / +5,504 行），**tag `g5` 打在 b6bffab 本身**；本行是其后补的纯文档提交，tag 不移动。G5 的判定依据：①首选根因正确率可报（16/18，分母与排除项写在报告 §4.2）；②有真实「证据不足」案例（`f-conc-s102` w4 ×2、`f-len-s102` w0 ×1）。第 5 项「P95 差 ≤ 10%」**没达成，16.3%**，依交接单 §11 与 `conf/s5.yaml::tuning.fail_mode` 如实报，并给出机制（同配置同 seed 两次跑差 52.4%，噪声大于容差），**没有靠补跑到「对上」为止** | **G5 通过** | `g5` | S6：处置与撤销（先写 S6 交接单） |
| 12-10 | S6 | **交接单 + 四件事拍板 + 预注册（未写业务代码）**。从 `main`(`3c03be4`) 切 `s6`。拍板：①处置放**一个 run 的四段**（`duration_s=111` = 6+7×15，7 个整窗无残窗；段边界钉在窗口边界上）；理由不是省 run，是 S5 量到的 run 间方差 52.4% 会把"前后"埋掉；②「同批请求」转义为**同 run 同 `prompt_class` 的处置前后窗集**——`batch_id` 是原子单位，批内没有前后；③undo 容差 **25%** + 第二判据「撤销后不再新发事件」，且**撤销 = 回到处置前（故障态）**，不是回到正常；④三类动作全做，但 `isolate_long` 最后做且**先给 `engine.add_batch` 加提交锁**（两路并发会让两批混进同一 step，G2 当场失效）。**写预注册时发现一个物理约束**：`resize_capacity` 在基座 15 上无处可调（服务侧已顶到引擎 `--max-num-seqs=15`），所以 `a-arrival` 基座改 **10 槽**，并立三条 pilot 门槛（基座 p95<300、阶跃后>350、处置后<故障段 85%）。另定：**approve 是执行的硬前置**（账本最新状态必须 `approved`，否则 run 拒跑），`primary_cause` 为 NULL 一律不生成提案（S5 留的 3 条 NULL 就是测试素材） | G6 未过（账本 0 行） | — | `action_row` + `db.insert_actions` + 账本自检（纯 CPU） |
| 12-10 | S6 | **处置链跑通 + 判据出数 + 阶段报告（G6 待裁）**。`agent/{instruct,propose,gate,execute}` + `run.py::action_plan` 调度；三个自检 53 项，`make test` **225**。账本 **48 行**（proposed 12/approved 12/executed 11/observed 8/undone 5），**一条完整链** `a-conc-s103|apply`。四段实测：conc 两条 229/509→228 与 224/1171→232；arrival 两条 pilot 216~222/488~754→231。**处置后绝对 P95 落在 227.8–232.4（极差 2%）**，而降幅百分比不可复现（−55.3% vs −80.2%，24.9 pp > 预注册 20）。**三次跑踩了三次同一个边界**（①撤销把 apply 置终态后写不进 observed——s101 缺行留作物证；②81 s 时 requests 未落库——s102 aborted；③改用内存记录会漏掉在飞最慢请求、把 after 算好，方向恰好支持「处置有效」——否掉）。最终口径：81 s 真撤销、run 后按 observed→undone→observed 补账本。**arrival 撤销判据结构性失效**（29.8%/36.8%>25%：增长型故障的故障段不是稳态，3.5→3.2 反而更差）。**两处预注册缺陷**：undo.second「撤销后不再新发告警」与 D-37 自相矛盾（实测 w01 报→处置段静默→w05 又报）；arrival 基座沿用 2.67 rps 时 10 槽 w0 P95 已 638 ms（门槛 300）。**未交付**：`isolate_long` 与 a-len（改动会触碰 `_collect`/`_pending`/`_inflight` 三处共享状态，宁留缺口不硬改）。验收：`make accept` 5/5 全 10/10、`s2_check_boundary` 2/2。报告 `docs/reports/S6-stage-report.md` | **G6 部分达成**（可复现 FAIL、撤销 conc 成立/arrival 不成立） | — | 裁 G6 → S7 |
| 12-10 | S6 | **第 5–6 步：三类动作全部实现；isolate_long 分流生效但效果为负**。`batcher.set_isolate_long`：**单循环内按类交替取队列**（不引入第二个并发提交者 → barrier 原子性由结构保证，不需提交锁），`POST /admin/isolate`，`execute.apply` 走它；组批器自检 **83 项**。**三次 pilot 两次是实现缺陷**：①两侧队列都空时主循环睡死在长队列 → 140/300 成功、70 still_queued；②`ReqRecord` 没有 `prompt_class`（类别是客户端概念，服务端只有 token 数）→ 隔离窗口 90 条全 500；③修完第三次 300/300 干净，但 **after 2141 vs 故障 797（+169%）**，撤销回归 77.6%。**查批内混装**：f-len 16 → a-len-p3 **8**（减半未清零），说明分流真在起作用，但**没有带来延迟改善**——「尾效应=批内混装」这个因果假设在本数据上未被支持。arrival 类的撤销判据结构性失效（29.8%/36.8% > 25%）。结论：G6 建议不通过（可复现 FAIL + 效果为负 + 判据缺陷）。 | **G6 建议不通过** | — | 裁 G6 / 出 s6_v2 / 进 S7 |
| 12-10 | S6 | **合入 main，不打 tag**。`git merge --ff-only s6` → main `07ca138`（75 文件 / +6,172 行 / 25 个提交），**故意不打 `g6`**：门禁没过，tag 只给过关的阶段。三道未过理由（可复现 24.9pp>20、arrival 撤销 29.8/36.8>25、isolate_long 净负）+ 机制诊断都写进 `docs/reports/S6-stage-report.md`。新增 `docs/handoff/S7-handoff.md`：未解决清单（P0 判据修复 / P1 isolate_long 形态 / P2 数据缺口）、三件必须拍板、14 条陷阱（S6 新增「账本与数据的时间边界」「服务端没有 prompt_class」「等槽占住循环」）。一句话交接：**链路是通的，账本是干净的，判据是坏的，隔离是对的但实现方式错。**  | **G6 未过（已合入、无 tag）** | 无 | 新会话：先 `s6_v2` 修判据，再定 isolate_long 形态，然后 S7 |
| 12-10 | S6 | **判据 v2 + 等槽阻塞修复（分支 `s6v2`，未跑 GPU、未合 main）**。接手先复验 **225/83/10-10** 全过，并独立重算四段 p95 与报告逐位吻合（227.8/232.4/230.6/231.2，极差 2%），账本复核 **80 行**（PLAN 里原来写的 60 行是旧数，已改）。三件事拍板：先出 `s6_v2`、等槽走截断、可复现改相对基线。落地 `conf/s6_v2.yaml`（D-40~D-42，**v1 一字未改**）+ `agent/judge.py`（判据纯函数，阈值进→数字进→结论出，无 I/O）+ `_observe_v2` + `s6_verify_judge`（**36**）+ `s6_rejudge.py`（只读，永不 `--write`）+ ADR 0008。核心：**fault 退出分母**——after 相对基线 −0.6%~+6.8%、撤销 2.86×~5.41× 全部同向；而 fault/base 跨 run 2.22×~5.22×，v1 两条判据的不稳是分母的锅。等槽按 (a) 修：`空槽>0 且另一侧有活 → 截断 + 余下退回 pending 队首`，**隔离关闭时行为逐字不变**（accept 10/10、`s2_check_boundary` PASS）。**两个实现级发现**：①事件判据不能数事件头——S4 合并会把相邻窗并进同一条链，`a-len-p3` 处置段 2201/1349 ms 却"头数 0"，方向恰好支持「处置有效」，改数**越线窗**并固化成反例用例；②`a-arrival`/`a-len` 五个 run 从没跑过 diagnose（空表≠没告警），补跑 `--write`，并把「必须先诊断」写成 v2 前置（缺数据记 `not_measured`，不许坍缩成 FAIL）。v2 复判（只读，作附录）：4 组正结果全 pass，`a-len` 两组**卡在效果而非撤销**（处置段 2 个越线窗、after 偏离基线 848%）。验收 `make test` **261**、组批器 **93**、边界 PASS | **G6 仍待裁** | 无 | 裁 G6（三级：v1 FAIL 冻结 / v2 只对新数据 / a-len 待跑）；随后 S7 |
| 12-10 | S6 | **判据 v2 修订（首个新 run 之前）**：量了同 run **相邻窗抖动**（欠了 ADR 0007 §7.1 的缺口）——处置段 **2.2%~8.2%**、故障段 **47%~89%**（同一 run 两个相邻 15 s 窗就差一倍）、撤销段 23%~143%。据此做两处：①效果容差 **10%→15%**（= 噪声上限 ×1.8；10% 只高 1.2×，等于压在噪声上沿）；②**撤销只看 w6**——w5 是过渡窗，`a-conc-s101` 的 w5=228（1.00× 基线，看着完全健康）而 w6=675（2.95×），池化等于用"撤销还没发作"的窗证明"撤销生效"。段的定义不动（D-35），只收窄评估窗（`judgement.undo.eval_windows: [6]`，并写进 observed 行）。**事件仍按整段**（水平估计要稳态、二值证据不要）。检验：4 组正结果仍 pass、a-len 两组仍卡效果、**v1 数字逐位不变**（55.3/80.2/69.4/52.7、24.9/3.5/29.8/36.8）——结论一字未变，说明是修抗噪性不是拟合。自检另抓到一个真缺陷：`eval_windows: []` 原本静默退回整段，已改成"没配≠配了空"。验收 `make test` **269**、组批器 93、accept 10/10、边界 PASS | **G6 仍待裁** | 无 | 同上 |
| 12-10 | S6 | **a-len-p5 与 p6（方差把结论推翻）**：p5 判据①短排队 1958 FAIL（②prefill 258、③混装 0 PASS）；p6 同配置只换 seed 102 → 处置段 **1026.1**、短排队 **938**、prefill 249。**同配置两次跑差 2.1×**，按 p6 跑前写死的判读规则触发"方差>40%→单 run 结论作废"：S6「隔离反噬 445→1919」与「等槽截断无效 1958 vs 1918」**同时作废**；「隔离对 prefill 有效」反而加强（255/258/249，极差 3.5%，混装 0/0/0）。同轮修三个缺陷：截断痕迹未落库（改写 batches.notes）、`summary.batch_target` 记成文件默认值 1（实跑 8，34 个 run 全错，改取 /info）、run.py 先 observe 后 diagnose（新 run 的 observed 必为 not_measured，已挪到前面且只对处置组）。验收 274/93/10-10/边界 PASS | **G6 不通过（已签）** | 无 | S7 holdout 只测稳的量（prefill / 混装 / 事件级），不测排队 p95 |
| 12-10 | S6→S7 | **s6v2 合入 main（9e43b7f，第二次例外）+ 补阶段报告与 S7 方案**。裁决书 §6.1 记明：§D 要求 S7 从 `main` 切，所以 s6v2 必须合；仍**不打 g6**。顺带写出一条结构问题——**门禁对 tag 有约束力、对 `main` 没有**，两次破例都靠文档兜着。新增 `docs/reports/S6-v2-stage-report.md`（§5 结论降级表：三条单 run 结论作废/"隔离对 prefill 有效"加强）、`docs/handoff/S7-holdout-plan.md`（待审）。**发现 PLAN §5 原定 holdout seed 901 从未跑过，而我在方案里误写成 103/104——已改回 901**：103 是 S6 四条正结果之一，绝不能当 holdout。合入后在 main 上复验 274 / 10-10 | **G6 不通过（已签）** | 无 | 拍板方案 §9 三件 → `make eval` → freeze → holdout 4 组 |
| 12-10 | S7 | **holdout 预注册 + freeze（795faf2）**。生成 `h-{conc,arrival,len,normal}-s901`（4 份 manifest + 真值）：seed **901**（PLAN 原定、从未跑过；101~104 全部排除，103 是 S6 四条正结果之一）。生成器加 `--prefix {a,h}` 与 `--normal`（正常组 = 单相位、config_changes 空、action_plan 空、**真值里无 `remediation` 键**，eval 靠它分派）。放开 run.py 一条校验：原来拒绝「声明 v2 但无 action_plan」，而正常组正是这样——该字段语义是「按哪版判据判」，与有没有动作无关。三份处置组 notes 写死 holdout 预注册。6 条提案已落（agent），3 组闸门按设计拒跑，`h-normal` 无动作直接 PASS。四份都过 `check_env`。`make test` 288 | **G6 不通过（已签）** | `freeze` | 6 条 approve → 跑 4 组 → `make eval` |
| 12-10 | S7 | **holdout 跑完，G7 判 FAIL（2/4）**。冻结后跑（freeze=795faf2，freeze..HEAD 只有 PLAN.md 文档改动，已核验），6 条 approve 全 human:Qzx985，四组 0 失败请求。h-conc 过（703→230，偏 2.2%）、h-normal 过（7 窗零告警，**全项目第一次验证不误报**）；**h-arrival 挂 effect 24.8%>15%**（fault 883→after 279，而 S6 两条 pilot 是 230.6/231.2，差 21%）；**h-len 挂 effect 199.5%**（after 675.9，却是四次 len 里最低——S6 是 2141/2217/1026）。四组的 fault_valid 与 undo 全部成立。按预注册**不改判据、不重跑**：h-len 像'判据对类别不适配'，h-arrival 像'阈值贴噪声'，但 N=1 证据不足，现在改等于改到通过。另记一处日志歧义：observe 打印的是整体判定而非被观察段，账本字段无误，冻结期不改 | **G7 不通过** | `freeze` | 写 S7 报告（已写）→ S8 交付 |
| 12-10 | S7 | **门禁口径统一（S7 收尾）**：G7 按 `PLAN` 预注册原话判——原话只要求「holdout 分数在冻结之后产生」（流程条件，**已满足**）；我在 `S7-holdout-plan` §4 里另写的「1–3 全过」是**本方案加的、未进预注册**。事后加严与事后放宽都是移球门，所以按原话判**流程达成**，同时把「**holdout 分数 FAIL**」写成独立结论。`g7` **仍不打**，理由与 `g6` 同：tag 会被读成「通过了」。三处口径已一致（PLAN §4 / 报告 §0 / 方案 §4 加注） | **G7 流程达成 / 分数 FAIL** | `freeze` | S8 交付 |
| 12-11 | S7 | **收尾**：G7 口径三处统一（PLAN §4 / 报告 §0 / 方案 §4 加注）；补勾 §5 S7 五项；验收 `make test` **288** / accept **10/10** / 工作区干净。新增 `docs/handoff/S8-handoff.md`（零上下文可读：硬状态、必读六份、七项交付、八条已知缺口、六条红线、六个坑、开局三条命令）。**S7 结束** | **G6 ❌ / G7 流程达成 + 分数 FAIL** | `freeze` | S8（从 `main` 切 `s8` 分支，不动 freeze） |
| 12-11 | S8 | **接手 + 总报告骨架**。从 `main`(`bf01ef4`) 切 `s8`；开局三条全绿：`git status` 空、`make test` **288/288**（12 个自检脚本合计）、`make accept a-conc-s103` **10/10**；`freeze..HEAD` 16 文件全是 `docs/` 与 `results/`，**代码零改动**。写 `docs/reports/S8-final-report.md` 骨架：§0 已定稿（一句话结论 / 三行门禁 / G0–G8 一览 / 三层证据链 / 三条口径声明），§1–§8 为待填结构，各带要回答的问题、证据来源与篇幅预算（正文 ≈ 6,500 字 + 4 图 + 4 表）。另开 `docs/reports/S8-corrections.md`（不改历史、只更正）：**30 条批准 = 24(S6 代记) + 6(S7 本人)**，交接单「24 条真实敲下 / S6 20 条代记」自相矛盾——24 恰是 S6 那批，把条数读反了；`main` 记成 `a39c193` 属时间差，不是错。 | **G6 ❌ / G7 流程达成 + 分数 FAIL**（无变化） | `freeze` | §1 服务目标与判据口径 → 逐事件表导出（`scripts/s8_export.py`） |
| 12-11 | S8 | **图表终稿 6 张 + 逐事件表/调查记录导出**。图表不用 matplotlib（PyPI 不通、p1 venv 无 pip），改**纯 Pillow 2× 超采样**画 PNG：`scripts/s8_figs.py` 出 6 张到 `docs/figs/`（**不能放 `artifacts/`，那里被 .gitignore 忽略**）：架构、到达率—P95、批内 token+prefill、len 处置段方差、holdout 四段、按时完成数与输出 token。每张都逐张看渲染结果改过版式（图例出绘图区、裁掉的柱子、压在虚线/柱上的标注）。`scripts/s8_export.py` 出附录 A（181 行事件 + 125 行账本 + 按 run 汇总）与附录 E（3 个完整调查记录：证据不足/完整处置链/holdout FAIL），**全部从库现算，不手抄**。口径修正一处：判对分母是 **27/29**（只含 onset 后、有真值类、**跑过归因**的行），「未归因」140 行单列——事件检测跑了不等于归因跑了。报告补上任务书要求的三项：输入长度偏差（短 202 vs 建议 128）、无填充的替换口径（paged attention → 改看实际 token 与等待）、按时完成速率（同 3.0 rps：短档 99.6% vs 混合档 23.1%）。`make test` 未跑（src 零改动）。 | **G6 ❌ / G7 流程达成 + 分数 FAIL**（无变化） | `freeze` | §1 服务目标 → 划分说明 → README |
| 12-11 | S8 | **§1/§4/§7 成稿 + 附录 B/C + README + 三个假命令落地**。§1 判据四次修订（每条先定后跑、`s6_v2` 只对新 run 生效所以救不了 G6）；§4 写清阈值被证伪两次、误诊案例「再查哪一项就能分开」（`config_lowered_recent` 只回看 15 s → 改成读**当前生效配置值**）；§7 十条缺口每条标「缺数据/缺方法/缺场景」。附录 B 字段可见性（三程序三份数据 + 四条强制机制 + 未消除的 `run_id` 前缀泄漏）；附录 C 划分（**开发 73 / 最终测试 4**，按 `git_commit` 是否 `freeze` 祖先判定；库内 seed 只有 101×60/102×7/103×6/901×4）。`make inject/diag/report` 从 `exit 1` 换成薄封装（默认 dry-run，写盘要 `WRITE=1`），README 落地。G8 自检八条全过（test 288 / accept 10-10 / replay OK / eval 返 1 属预期 / report 幂等 / inject+diag dry-run 不落盘）。**新发现 C-4**：「`freeze..HEAD` 只有文档与 results」这个说法不成立也不该成立——硬不变式是 `git diff --stat freeze..HEAD -- src conf` **为空**（已验证），整体 diff 多出的只有 `scripts/`、`Makefile`，它们不进实验链路。 | **G6 ❌ / G7 流程达成 + 分数 FAIL**（无变化） | `freeze` | §8.1 分工（待本人填）→ 打 `g8` 需你点头 |
| 12-11 | S8 | **打 `g8` + 合 main + 推 GitHub**。`s8` --ff-only 合入 main（`bf01ef4` → `014dab2`），`g8` 打在 `014dab2` 上（annotated，tag message 写明「这个 tag 只说明 README 能跑，不表示门禁通过」，并把 G6 ❌ / G7 2/4 FAIL 写在正面）。推之前逐条复验：`make test` **288/288**、`make accept a-conc-s103` **10/10**、`make replay` REPLAY OK、`make eval` 返 1（预期）、`git diff --stat freeze..HEAD -- src conf` 为空。**推送踩了两个坑**：①WSL 里的 git 走 HTTPS 到 github.com 会**卡死**（TLS 握手成功、ALPN 协商 h2 之后就停），`GIT_CURL_VERBOSE` 抓到是 `http.version` 的问题，改 **HTTP/1.1** 立刻可用；②WSL 里没有任何凭据（无 credential.helper、无 `~/.git-credentials`、无 gh），改用 **Windows 侧 git**（有 Credential Manager）推。③即便 HTTP/1.1，大 pack 仍被 `curl 55 Connection was reset`，把 **`http.postBuffer` 降到 1 MiB** 强制 chunked 才过；tag 那个小包反而要走默认协议（HTTP/2）。远端已核：main/s8 同指 `014dab2`、`g8` 存在、**g6/g7 仍不存在**。 | **G8 通过**（tag `g8`） | `g8` | 交付完成；后续只写解释，不改判据 |




> 每次收工追加一行。跨会话接手时，只看本表最后一行 + §5 未勾选的项。

---

## 10. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| WSL2 首次跑通 vLLM | 可能吃掉 1 天 | 严格按 `nvidia-smi` → `torch.cuda` → `import vllm` → 单条生成 → 流式 → 打点的顺序，任一环不过就停下诊断 |
| CPU tokenizer 成瓶颈 | 高到达率档结论被污染 | 负载器预 tokenize + `--skip-tokenizer-init`，tokenize 耗时单列 |
| 负载器与服务抢 CPU/显存带宽 | `client_lag` 抖动 | 绑核；nsys 采样窗口与统计窗口分离 |
| KV 池不够撑目标 batch | 吞吐被锁死、曲线提前打顶 | S0 实测反推 `max_num_seqs` 与 token 预算，不拍魔数 |
| 尾效应掩盖策略差异 | 转折点看不清 | 记录批内 token 离散度；必要时用同长度批做补充对照 |
| 两周内写报告时间不足 | 交付质量下降 | 每个门禁顺手写当节文字，不留到最后 |
