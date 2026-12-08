# AGENT.md — 必须遵守的规则

> 题目一：GPU 推理服务的批处理调度、性能诊断与恢复。本文件只记约束，不记计划。
> 冲突时以本文件为准；改它必须先改文件再 commit，且不许在跑完数据后回改与本轮结论相关的条款。

## A. 环境红线

1. RTX 3090 / 24 GB / **cc 8.6（Ampere，无 FP8 Tensor Core）**，统一 `--dtype bfloat16`（Ampere 原生支持，数值范围比 fp16 安全）。
   - `--kv-cache-dtype fp8`：**硬件不支持**，禁用。
   - `--quantization fp8`（权重）：Ampere 上只能走 Marlin 反量化路径，**省显存不省算力，且会改变 prefill 计算路径、移动本实验要测的转折点**，本项目禁用。
2. WSL2 与 Windows **共享显存**，桌面已占约 2.4 GB。显存相关参数（`gpu_memory_utilization`、`max_num_seqs`、token 预算）一律实测反推，不许抄默认值。
3. 环境固定：WSL2 + Python 3.12 + vLLM + **Qwen3-8B**。换模型或引擎版本即新的实验组，不许与旧 run 混比。
4. batch 上限由 KV 容量反推，不许拍魔数。Qwen3-8B 实测 **144.0 KiB/token**（2×36 层×8 kv_heads×128 head_dim×2 B）。
   - **KV 池容量取决于缓存开关**：默认配置（prefix caching + chunked prefill 全开）实测 26,624 token；本项目最终配置（两个都关）实测 **32,256 token**（504 blocks × 64）。报数字时必须带上配置前提。
   - 约束式：`批内条数 × 批内平均 token ≤ 32,256`；均匀 2048 时上限 15 条。
   - 换上下文长度、换 util、换缓存开关都必须重新实测，不许按比例外推。

## B. 实验纪律

5. **一 run 一 manifest。** `conf/runs/<run_id>.yaml` 定死 workload、seed、policy、arrival_rate、模型 revision、引擎版本。改任何参数 = 新的 run_id。
6. **单调时钟。** 时刻一律 `time.perf_counter_ns()`，落库统一 ns。wall clock 只给人看；跨进程的时钟偏移单列一列，不许混进耗时差值。
7. **五段计时必须真实落库**：`arrived / enqueued / processing_start / first_token / finish`。所有指标只能从库里重算，不许只活在内存日志里。
8. **指标定义只存在一处**（`src/p1/metrics/`）。报告、图表、notebook 一律引用，不许另写一套：
   `queue_wait = processing_start − enqueued`，`prefill = first_token − processing_start`，`ttft = first_token − arrived`，`decode_rate = (output_tokens−1)/(finish−first_token)`。
9. **成功率分母 = 提交数。** `rejected / timeout / still_queued` 分列统计，不许并入 success，也不许从分母里剔除。
10. **预注册。** SLO 目标、告警阈值、两组对照「允许的差值」跑数据前写进 `conf/slo.yaml` 并 commit；之后只允许新增版本（`slo_v2.yaml`），不许原地改历史。
11. `make run` 开头强制 `git diff --quiet conf/ || exit 1`——`conf/` 不干净就不许跑。
12. **标签隔离。** 根因、注入时刻、类别、holdout 标记只存在 `eval/ground_truth/`，只有 `eval/` 下程序能读。`src/p1/diag/`、`src/p1/agent/` 里不许出现真值字段名（`root_cause` / `label` / `is_holdout`）。
13. **拿不到的量写进 `known_gaps`**，不估算、不补 0、不假装。引擎内排队与生成阶段分不开就直说分不开。
14. **抓不到的等于没发生。** 不许用 sleep 轮询代替事件，不许事后补记时间点。
15. **变更即事务。** 处置动作必带 `action_id / 目标版本 / 观察窗 / undo 指针`，必须人工 approve 才执行；账本只追加，不删不改。
16. **组批权在服务层**（barrier 组批，整批同时提交）。批次边界必须可验证：用 `request_id` 对齐引擎侧实际执行记录，不能只信自己写的日志。
17. **填充按实测口径。** vLLM 无静态 padding → 报「实际处理 token 数 + 批内离散度 + 等待时间」；"若静态 padding 会浪费多少"只能作估算值单列，不许与实测同列。

## C. 红线（踩到即实验作废）

- 用客户端串行发送（等上一个返回再发下一个）跑到达率实验。
- 高到达率窗口不隔离 tokenize 耗时，把 CPU 瓶颈当成 GPU 排队。
- 跑完数据再改阈值、SLO、"允许的差值"。
- 估算值写进实测列。
- 换模型 / 引擎 / dtype 后与之前的 run 混在一起比较。
- 报告里出现追不回 `request_id` / `batch_id` 的数字。
- 诊断程序读根因标签。
- 处置动作未经人工 approve 直接执行。

## D. Git

- 仓库根 = `D:\AIOps`，`main` 只收过门禁的代码。
- **分支即阶段**：每个阶段在自己的分支上开发（`s0`、`s1`…），门禁通过时
  `git merge --ff-only <阶段分支>` 合入 `main`，再打对应 tag（`g0`…`g8`）。
  未过门禁的提交**不许直接落在 main 上**——main 必须始终等同于"最后一个已过门禁的状态"。
  只有纯文档补充（ADR、阶段报告）可以随门禁一起合入。
- tag：`g0`…`g8` 门禁、`freeze` 冻结、`run/<run_id>` 指向该 run 的 manifest 提交（预注册的物证）。
  tag 指向**门禁提交本身**；之后补的文档提交在它之后，tag 不移动。
- `artifacts/`、`*.db`、nsys 报告全部忽略；`results/<run_id>/` 只提交 `summary.json`、`known_gaps.json`、`manifest.sha256`。
- commit 前缀 `feat:` / `fix:` / `exp:` / `docs:` / `chore:`，`exp:` 必须带 `run_id` 与 `seed`。
- 不改写已推送的实验记录（禁 `--amend` 已推送提交、禁 `push --force`）。
