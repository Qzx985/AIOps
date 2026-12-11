# AIOps — GPU 推理服务的批处理调度、性能诊断与恢复

一个可复现的实验工程：在单张 3090 上跑 vLLM 流式服务，用开环负载器重放请求，
按 15 s 窗做阈值诊断、按协变量做归因，再由智能体拟处置方案、人工批准后热改配置并撤销。
全部原始记录落在一个 SQLite 库里，报告里每个数字都能追到行。

**门禁现状（先看这三行，别猜）**

```
G6  ❌ 不通过            判据缺陷（一条）+ 实现形态错误（一条）
G7  流程 ✅ / 分数 FAIL  2/4；arrival 偏 24.8%、len 偏 199.5%
tag  只到 g5 + freeze   无 g6、无 g7
```

> `make eval` **会返回 1**，这是 holdout 分数 FAIL 的事实，不是脚本坏了。
> 交付说明见 `docs/reports/S8-final-report.md`；缺口清单见该文 §7。

---

## 1. 环境

| 项 | 实测值 |
|---|---|
| GPU | NVIDIA GeForce RTX 3090（24,576 MiB，cc 8.6），驱动 621.24 |
| 系统 | WSL2 / Ubuntu 26.04.1 LTS，仓库在 `/mnt/d/AIOps`（drvfs） |
| Python | 3.12.16，venv 在 **`~/.venvs/p1`**（ext4，**不在仓库里**，见 ADR 0001 D-2） |
| 推理引擎 | vLLM 0.34.0 / torch 2.14.0+cu130，`FLASH_ATTN` 后端 |
| 模型 | Qwen3-8B，revision `b968826`，bf16，15.26 GiB，落在 `~/models/Qwen3-8B` |
| 关键服务配置 | `max_num_seqs=15`、`max_num_batched_tokens=16384`、KV 池钉死 20,992 token |

**依赖安装走国内镜像**（`pypi.org` 直连只有 1.4 MB/s，`github.com` 不可达）：`uv` 从阿里云 PyPI，
Python 由 NJU 镜像的 python-build-standalone 提供。地址写死在 `scripts/s0_bootstrap.sh`，见 ADR 0001 D-1。

---

## 2. 装

```bash
make env          # 幂等；逐步硬门禁，任一步不过就停
```

它做四件事：建 venv（`~/.venvs/p1`）→ 装 vLLM/torch → 校验 `torch.cuda` 与 bf16 → 拉模型并逐片对账。
全部耗时口径与踩坑记录在 `docs/adr/0001-s0-environment.md`。

**模型不放仓库**（15 GiB），路径在 `conf/service/*.yaml` 的 `model` 字段；换机器改这里，不要改代码。

---

## 3. 命令

| 命令 | 干什么 | 占 GPU |
|---|---|---|
| `make test` | 12 个自检脚本，**288 项**（schema / writer / loadgen / 注入 / 诊断 / 归因 / 账本 / 判据 / 评测） | 否 |
| `make accept [RUN_ID=x]` | G1 十条验收（同 seed 序列 hash、`client_lag` p99、五段齐全、窗口对账） | 否 |
| `make replay MANIFEST=conf/runs/x.yaml` | 只重建请求序列并比对 hash，不跑服务 | 否 |
| `make eval [PREFIX=a-conc]` | 打分器；默认只看 `h-*`（holdout），**返回 1 = 分数 FAIL** | 否 |
| `make report` | 重画 6 张图 + 导出逐事件表/调查记录（写 `docs/figs`、`docs/tables`、`docs/reports`） | 否 |
| `make inject FAULT=f-arrival SEED=101 [WRITE=1]` | 生成故障注入计划；默认 dry-run，`WRITE=1` 才落 manifest + 真值 | 否 |
| `make diag RUN_ID=x [WRITE=1]` | 按 15 s 窗跑阈值规则；`WRITE=1` 才写库 | 否 |
| `make serve` | 只起服务（前台，调试用） | **是** |
| `make run MANIFEST=conf/runs/x.yaml` | 起服务 → warmup → 发车 → 落库 → 停服务（一条命令起停） | **是** |
| `make clean` | 清缓存；**不动**观测库与 `results/` | 否 |

`make run` 前有 `guard-conf`：`conf/` 有未提交或未跟踪改动就拒绝开跑——没入库的 manifest 等于
没有预注册物证，跑出来的数字不可追溯。

### 一次最小复现（不占 GPU，约 3 分钟）

```bash
make test                                  # 应 288/288
make accept RUN_ID=a-conc-s103             # 应 10/10（读 results/ 与库，不重跑）
make eval                                  # 返回 1：holdout 2/4 FAIL，这是事实
make report                                # 重画图 + 重出表
git diff --stat freeze..HEAD -- src conf   # 应为空：实验路径零改动（这才是硬不变式）
git diff --stat freeze..HEAD               # 只应出现 docs/ results/ scripts/ Makefile
```

### 跑一组新实验（占 GPU，约 3 分钟/组）

```bash
make inject FAULT=f-len SEED=104 WRITE=1   # 生成 conf/runs/f-len-s104.yaml + 真值
git add conf/runs/f-len-s104.yaml && git commit -m "conf: f-len-s104"   # 必须，否则 guard-conf 拒跑
make run MANIFEST=conf/runs/f-len-s104.yaml
make diag RUN_ID=f-len-s104 WRITE=1
make accept RUN_ID=f-len-s104
```

---

## 4. 源码入口（任务书要求的"算法/调度器源码位置"）

| 你要找的 | 在哪 |
|---|---|
| 请求队列 + 组批（FCFS / token 预算 / 隔离长请求） | `src/p1/service/batcher.py` |
| barrier 提交（`pause_generation(keep)` 冻调度再整批 `add_batch`） | 同上，`_collect()` / `submit()` |
| 准入队列与热改并发上限 | `src/p1/service/app.py`（`POST /admin/limit`、`/admin/isolate`，默认关闭） |
| 五段计时（唯一定义处） | `src/p1/metrics/timing.py` |
| 数据模型（7 表、状态机、账本触发器） | `src/p1/observe/schema.sql`、`writer.py` |
| 阈值规则（15 s 非重叠窗 → incident） | `src/p1/diag/rules.py` |
| 协变量归因与排序（12 个 term 打分） | `src/p1/diag/attrib.py`、`rank.py` |
| 处置链（指令 → 提案 → 闸门 → 执行 → 撤销） | `src/p1/agent/{instruct,propose,gate,execute}.py` |
| 判据（纯函数，阈值进、结论出） | `src/p1/agent/judge.py` |
| 故障注入（把"类别"翻译成中性调度变更） | `scripts/inject_fault.py` |
| 评测（唯一读 ground truth 的地方） | `eval/s4_mttd.py`、`eval/s5_score.py`、`eval/s7_score.py` |
| 报告图表与表格 | `scripts/s8_figs.py`、`scripts/s8_export.py` |

---

## 5. 数据与许可

- **代码**：本仓库代码为课程作业产物，随仓库分发。
- **模型**：Qwen3-8B（Apache-2.0），**不随仓库分发**，由 `make env` 按 revision 拉取并校验分片。
- **实验数据**：无外部数据集。请求是**程序生成的合成 prompt 池**（短 202 tok / 长 1,010–1,212 tok，
  由 `src/p1/loadgen/` 按 token 数现建），种子与序列哈希随 manifest 落库，可完全重建。
- **观测库**：`artifacts/obs/p1.db`（17 MB，**不入库**，`.gitignore` 忽略）。它可以从
  `conf/runs/*.yaml` + 重跑重建；`results/` 里的 `summary.json` 是它的冻结快照，**入库**。
- **图片与表格**：`docs/figs/*.png`、`docs/tables/*.csv` 由脚本生成，随仓库走，可随时重算。

---

## 6. 目录

```
PLAN.md            阶段与门禁、预注册、20 行进度日志（跨会话接手只看最后一行）
AGENT.md           红线（B.10 预注册 / B.12 真值隔离 / B.15 账本只追加）
Makefile           全部命令
conf/              slo*.yaml 阈值、s5/s6 判据、service/ 引擎配置、runs/ 82 份 manifest
src/p1/            service · observe · loadgen · diag · agent · metrics
eval/              ground_truth/（42 份）+ 三个打分器
scripts/           注入、回放、验收、各阶段自检、图表与导出
results/<run_id>/  summary.json + known_gaps.json + manifest.sha256（80 组）
docs/reports/      阶段报告、裁决书、总报告、附录 A/B/C/E
docs/adr/          0001–0008，每个决策的"为什么"
```

---

## 7. 三条红线（接手的人先读这个）

1. **不改 `freeze`**（`795faf2`）。判据、代码、holdout 名单三件一起冻；冻完只能写解释。
2. **不改判据来救结果**。`conf/s6_v2.yaml` 的阈值与 `conf/slo_v3.yaml` 的 350 ms 都不许动；
   v3 只能"换新 seed 重新 freeze"（前置条件见总报告 §7）。
3. **不把 FAIL 写成"未达预期"**，也不把 `not_measured` 折算成 fail 或 pass。分母进正文。

发现文档里有对不上的数字，**不改历史**，写到 `docs/reports/S8-corrections.md`。
