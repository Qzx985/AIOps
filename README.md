# AIOps — GPU 推理服务的批处理调度、性能诊断与恢复

## 这个项目是干嘛的

短请求与长材料共用一张 GPU 时，会出现“提交后等很久才出第一个字，之后速度又正常”的现象。
本项目在单张 RTX 3090 上复现它、把延迟拆到五个时刻、诊断根因，并验证处置与撤销：

1. **调度**：写两版组批器（FCFS / token 预算），在同一测试集上比较短/长混装时的尾延迟与吞吐。
2. **观测**：请求拆成到达/入队/开始处理/首字/结束五个时刻，SQLite 七表只追加；派生量读时算。
3. **诊断**：阈值规则 + 协变量归因；队列积压、响应慢、超时三类告警按事件合并。
4. **处置**：智能体拟案 → 人工批准 → 执行 → 观察窗评测 → 可撤销，每步进账本。

S8 冻结口径跑通 **21,430 条请求 / 13,356 个批次 / 181 个事件 / 125 行账本**；
加上 S10 新 seed pilot 后库内共 **149 组 run / 42,184 条非 warmup 请求 / 30,736 个批次**。
**两个终局门禁未通过**：G6 判据缺陷，G7 holdout 2/4 FAIL；S10 新 seed 复评 G6 5/9、G7 5/11
（均 NOT_MEASURED）、对齐 32.9% FAIL，最终 **v5 未 freeze，不能写“三项补齐”**。
完整证据、原因与诚实表述见 [`报告.md`](报告.md)（源：`docs/reports/S11-final-report.md`），
逐项验收复核见 [`docs/reports/S11-acceptance.md`](docs/reports/S11-acceptance.md)。

## 提交材料对照

| 提交要求 | 仓库位置 |
|---|---|
| 程序源代码 | `src/p1/`（服务/调度/观测/诊断/智能体）、`scripts/`、`eval/` |
| 依赖 | [`requirements.txt`](requirements.txt)；`scripts/s0_bootstrap.sh` |
| 运行说明 | 本 README（环境、配置、启动/注入/回放/评测/清理） |
| 数据使用许可 / 生成方法 | §“数据、许可与生成方法”；[`LICENSE`](LICENSE) |
| 实验环境示例配置 | §“实验环境示例配置”；`conf/service/pinned-kv.yaml`、`conf/runs/f-conc-s102.yaml` |
| GPU 算法/调度器源码入口 | §“源码入口（GPU 算法与调度器）” |

## 运行环境与依赖

以下为本机实测环境；换机器按此对照：

| 项 | 值 |
|---|---|
| GPU | NVIDIA RTX 3090 24 GB（compute capability 8.6），驱动 621.24 |
| 系统 | WSL2 / Ubuntu 26.04（源码在 `/mnt/d/AIOps`；venv 放在 ext4 的 `~/.venvs/p1`，理由见 `docs/adr/0001`） |
| Python | 3.12.16（venv 在 `~/.venvs/p1`，不随仓库分发） |
| 推理引擎 | vLLM 0.34.0（wheel 自带 FlashAttention kernels）；torch 2.14.0+cu130；CUDA runtime 13.0 |
| 模型 | Qwen3-8B，bf16，revision `b968826d9c46dd6066d109eabc6255188de91218`；权重放在 `~/models/Qwen3-8B`，**不随仓库分发** |
| 编译工具 | C 编译器（`build-essential`/gcc 15.2.0），vLLM 的 `torch.compile`/inductor 需要 |
| 端口/磁盘 | 服务默认 `127.0.0.1:8000`；初始环境约 2–4 GB 依赖 + ~16 GB 模型权重 |

依赖清单见 [`requirements.txt`](requirements.txt)（实测版本）。装环境与验证：

```bash
make env          # 建 venv、装依赖、检查 torch.cuda 与 bf16（不下载模型）
# 精确按清单复现依赖：
uv pip install --python ~/.venvs/p1/bin/python -r requirements.txt
python ~/.venvs/p1/bin/python scripts/verify_model.py   # 校验本地模型目录与 revision
make test         # 296 项自检，应全 PASS
make accept RUN_ID=a-conc-s103   # G1 闭环验收，应 10/10
```

模型权重需自行按上述 revision 放到 `~/models/Qwen3-8B`（vLLM 兼容的 HF 目录即可）；
`conf/service/*.yaml` 的 `model` 字段可按机器修改，但改配置需新 manifest / 新 run 组（见 `AGENT.md` B.11）。

## 实验环境示例配置

服务配置示例：`conf/service/pinned-kv.yaml`（S2 起的固定口径，KV 池钉死、关闭前缀缓存与 chunked prefill）：

```yaml
model: /home/administrator/models/Qwen3-8B
model_revision: b968826d9c46dd6066d109eabc6255188de91218
dtype: bfloat16
gpu_memory_utilization: 0.85
max_model_len: 2048
max_num_batched_tokens: 16384      # 让约束来自 KV/并发，而非人为调度预算
max_num_seqs: 15
enable_prefix_caching: false
enable_chunked_prefill: false
disable_log_stats: false
seed: 0
trust_remote_code: false
host: 127.0.0.1
port: 8000
trace_dir: artifacts/traces
```

实验 manifest 示例：`conf/runs/f-conc-s102.yaml`（90 s、short@2.67 rps、FCFS、`batch_target=8`、
`max_wait_ms=50`，第 45 s 降低并发上限）。其它配置按主题分目录：`conf/slo_v3.yaml`（阈值）、
`conf/s6_v2.yaml` / `conf/s10_v2.yaml`（判据）、`conf/runs/*.yaml`（每个 run 的预注册物证）。

## 启动、注入故障、回放、评测与清理

### 1) 启动服务

```bash
make serve                                          # 前台起服务，默认读 conf/service/default.yaml
make serve CONFIG=conf/service/pinned-kv.yaml       # 指定实验配置（如 pinned-kv）
# 或一条命令完成 起服务→warmup→发车→落库→停服务：
make run MANIFEST=conf/runs/f-conc-s102.yaml
```

`make serve` 只起 FastAPI/SSE 服务（调试用）；实验请用 `make run`。`make run` 前有 `guard-conf`：
`conf/` 有未提交/未跟踪改动即拒跑（未入库的 manifest = 没有预注册物证）。

### 2) 注入故障

```bash
make inject FAULT=f-len SEED=104 WRITE=1   # 只生成 plan + 真值，默认 dry-run（不写 conf/）
git add conf/runs/f-len-s104.yaml && git commit -m "conf: f-len-s104"
make diag RUN_ID=f-len-s104 WRITE=1        # 按 15 s 窗跑规则，写 incidents
make accept RUN_ID=f-len-s104              # 验收入库（G1）
```

`inject` / `diag` 默认不落盘，写 conf 与写库都要显式 `WRITE=1`。故障类别只进
`eval/ground_truth/`，manifest 只写中性的相位/配置变更。

### 3) 回放

```bash
make replay MANIFEST=conf/runs/f-len-s102.yaml   # 只重建请求序列并比对 hash，不占 GPU
```

同 seed 的请求序列由 `build_plan` 确定性生成；回放校验 `manifest.sha256` 与序列 hash。

### 4) 评测

```bash
make eval        # S7 holdout 四组 901：2/4 FAIL，退出码 1 是实测结论，不是脚本坏了
make s10         # S10 v4 复评：G6 5/9、G7 5/11 均 NOT_MEASURED，对齐 32.9% FAIL
make s9          # S9 验收补充（只读 DB，生成 docs/tables/s9_*.csv 与 fig7）
```

### 5) 清理

```bash
make clean       # 清 __pycache__、SQLite -wal/-shm 缓存；不动观测库 artifacts/obs/p1.db 与 results/
```

`make clean` 只清可再生缓存，**不删观测库与冻结快照**（它们是提交证据）。如需重跑某组，
先确认有该 run 的 manifest，再生成新的 run_id；不要手工改库（只追加）。

## 命令速查

| 命令 | 干什么 | 占 GPU |
|---|---|---|
| `make env` | 装环境（建 venv、装依赖、CUDA/bf16 门禁；不拉模型） | 否 |
| `make test` | 12 个自检脚本，296 项 | 否 |
| `make accept [RUN_ID=x]` | G1 十条验收（序列 hash、五段齐全、窗口对账等） | 否 |
| `make replay MANIFEST=…` | 重建请求序列并比对 hash | 否 |
| `make inject FAULT=… SEED=… [WRITE=1]` | 生成故障注入计划与真值，默认 dry-run | 否 |
| `make diag [RUN_ID=x] [WRITE=1]` | 15 s 窗阈值规则，默认只看不写 | 否 |
| `make eval` | S7 holdout（固定 901 四组）；返回 1 = FAIL | 否 |
| `make s10` | S10 v4 评分与对齐（只读原始 requests） | 否 |
| `make s9` | S9 验收补充表与显存图（只读） | 否 |
| `make report` | 只同步 S11 报告到根目录 `报告.md`（不重画 S8 图/不重导 S8 表） | 否 |
| `make serve [CONFIG=…]` | 只起服务（前台调试） | 是 |
| `make run MANIFEST=…` | 起服务 → warmup → 发车 → 落库 → 停服务 | 是 |
| `make clean` | 清缓存；不动观测库与 `results/` | 否 |

## 源码入口（GPU 算法与调度器）

| 模块 | 入口 | 说明 |
|---|---|---|
| **GPU 组批/调度算法（核心）** | `src/p1/service/batcher.py::BarrierBatcher` | `run()`（主循环）、`_pick_source()`（长短队列选择/隔离）、`_collect()` / `_collect_free_slot()`（空槽与攒批）、`_pack()`（FCFS vs token 预算）、`_submit_barrier()`（barrier 提交）、`set_max_num_seqs()` / `set_token_budget()` / `set_isolate_long()`（热改） |
| 服务与热改接口 | `src/p1/service/app.py` | FastAPI/SSE；`/generate`、`/admin/limit`、`/admin/isolate`；启动时创建 vLLM 引擎 |
| vLLM 引擎适配 | `src/p1/service/engine.py`、`src/p1/service/config.py` | AsyncLLM 初始化、`add_batch` / `pause_generation` / `resume_generation` |
| 单 run 驱动 | `src/p1/run.py` | manifest 校验、起停服务、warmup、负载器、动作时间表、观察窗闭合 |
| 观测/计时 | `src/p1/metrics/timing.py`、`src/p1/observe/schema.sql`、`writer.py` | 五段原始纳秒唯一定义；七表只追加 |
| 负载与合成数据生成 | `src/p1/loadgen/open.py::PromptPool.build` / `build_plan` | 短/长 prompt 池按 tokenizer 实测 token 数；固定 seed 泊松到达序列 |
| 诊断/归因 | `src/p1/diag/rules.py`、`attrib.py`、`rank.py` | 三类规则、协变量归因、根因排序 |
| 处置链 | `src/p1/agent/{instruct,propose,gate,execute,judge}.py` | 指令→提案→批准→执行→观察→撤销；判据纯函数 |
| 故障注入 | `scripts/inject_fault.py` | 类别 → 中性相位/配置变更；写 `eval/ground_truth/` |
| 评测 | `eval/s4_mttd.py`、`s5_score.py`、`s7_score.py`、`s10_score.py`、`s10_align.py` | 唯一读真值的程序；S7 holdout / S10 v4 / 对齐 |
| 图表与导出 | `scripts/s8_figs.py`、`s8_export.py`、`s9_*.py`、`s10_*_report.py` | 7 张图、逐事件表、验收补充、pilot 选档 |

## 数据、许可与生成方法

- **无外部数据集**。请求来自程序生成的合成 prompt 池：`PromptPool.build` 用 12 条固定句子按
  tokenizer 实测 token 数拼到目标长度（短约 202 tok，长 1,010–1,212 tok）；`build_plan` 用
  `random.Random(seed)` 先抽 prompt 再抽泊松到达间隔，整段计划在发车前生成。同 manifest 可
  完全重建到达序列，`replay` 比对 hash。
- **数据生成复现**：`make inject` 生成 `conf/runs/<run_id>.yaml` 与 `eval/ground_truth/<run_id>.json`；
  `make run` 重跑得到 `artifacts/obs/p1.db`（不入库）与 `results/<run_id>/summary.json`。
- **许可**：代码、脚本、配置、报告、图表及合成请求数据采用 **MIT**（见 [`LICENSE`](LICENSE)）；
  Qwen3-8B 模型按 **Apache-2.0** 使用，不随仓库分发；vLLM/torch 等按各自上游许可。
- **数据不进 Git 的部分**：`artifacts/`（原始观测库、日志、显存采样）不入库；`results/` 的
  `summary.json` / `known_gaps.json`（及各 run 冻结快照）入库，可追回；DB 可由 manifest 重建。

## 三条注意

1. **`make eval` 返回 1 是正常的**——S7 holdout 2/4 FAIL 是实测结论，不是脚本坏了；`make s10`
   的 NOT_MEASURED / FAIL 同理。不要为了“过”改判据或重标标签。
2. **冻结标签不要动**：`freeze=795faf2`（S8）、`freeze2` / `freeze3`（S10）；历史数据只按当时判据判。
   S10 之后 `src/p1/agent/execute.py` 的 v3/v4 dispatch 已修，但 912–922 的 observed 行仍为 v3；
   官方 v4 分数由 `eval/s10_score.py` 从原始 requests 现算。
3. **`inject` / `diag` 默认不落盘**；写 conf 与写库都要显式 `WRITE=1`——两者都改物证。

阶段过程、作废结论与交接记录在 [`PLAN.md`](PLAN.md) §9 与 [`docs/reports/`](docs/reports/)；
接手先读 `docs/handoff/` 最新交接单。
