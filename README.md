# AIOps — GPU 推理服务的批处理调度、性能诊断与恢复

## 这个项目是干嘛的

问答服务高峰期有个典型现象：**提交问题后要等很久才出第一个字，之后的速度又和平时差不多。**
本项目在单张 GPU 上复现这个现象、查明那几百毫秒花在哪一段，并验证处置办法是否有效。

为此做了四件事，也是这个仓库的四条主线：

1. **调度**——短问答与长材料共用一张卡。写两版组批器（按到达顺序 / 按 token 预算），
   测"谁先上卡"对两类用户的影响，找延迟与吞吐的转折点。
2. **观测**——一个请求拆成五个时刻（到达 / 入队 / 开始处理 / 首字 / 结束），全部落 SQLite；
   只存原始纳秒，派生量读时再算，报告里每个数字都能追回原始行。
3. **诊断**——先做固定阈值规则，再做一套把负载变化考虑进去的协变量归因；
   队列积压、响应慢、超时三类告警按事件合并，给出按可能性排序的根因和支撑证据。
4. **处置**——给智能体一条指令（"恢复交互请求的响应速度"），它拟操作、人审核、系统执行、
   观察窗内评测，并且**能撤销**。每一步进只追加的账本。

跑下来的结果：**执行链完整**（21,430 条请求 / 13,356 个批次 / 181 个事件 / 125 行账本），
**两个终局门禁没过**——G6 判据有缺陷，G7 的 holdout 分数 2/4 FAIL。原因与最诚实的表述在
[`报告.md`](报告.md)，没有藏。逐条对照任务书的验收复核与缺口补充见
[`docs/reports/S9-acceptance.md`](docs/reports/S9-acceptance.md)（含逐窗分类、请求—实例/版本关联、
批次调度原因、跨规则事件合并、闭环低估量化与基线对比表）。
S10 的新 seed 重 freeze 尝试与三项仍未补齐的原因见
[`docs/reports/S10-report.md`](docs/reports/S10-report.md)。
最终验收版总报告见 [`报告.md`](报告.md)（源：`docs/reports/S11-final-report.md`）：
含 S9 验收补充、S10 四轮强度 pilot、arrival 不可恢复的结论与最终目标状态。

## 它长什么样

```
负载生成器 → 服务(FastAPI/SSE) → 组批器 → vLLM → GPU
                 ↓                      ↑
           SQLite 7 表 → 规则诊断 → 归因 → 智能体 → 热改 / 撤销
```

组件依赖、接口签名、七张表的数据模型见 [`报告.md`](报告.md) 第 2 节；架构图在
[`docs/figs/fig1_system.png`](docs/figs/fig1_system.png)。

## 怎么启动

**环境要求**（实测值，换机器按这个对照）

| 项 | 值 |
|---|---|
| GPU | RTX 3090 24 GB（cc 8.6），驱动 621.24 |
| 系统 | WSL2 / Ubuntu 26.04，仓库在 `/mnt/d/AIOps` |
| Python | 3.12，venv 在 `~/.venvs/p1`（ext4，**不在仓库里**，理由见 `docs/adr/0001`） |
| 引擎 / 模型 | vLLM 0.34.0 + torch 2.14.0+cu130；Qwen3-8B（bf16，`~/models/Qwen3-8B`，不随仓库分发） |

**三步验证能跑**（不占 GPU，约 3 分钟）

```bash
make env                                  # 装环境：建 venv、装依赖、拉模型、逐片校验
make test                                 # 296 项自检，应全 PASS
make accept RUN_ID=a-conc-s103            # G1 验收，应 10/10
```

**真跑一组实验**（占 GPU，约 3 分钟/组）

```bash
make inject FAULT=f-len SEED=104 WRITE=1  # 生成注入计划 + 真值
git add conf/runs/f-len-s104.yaml && git commit -m "conf: f-len-s104"   # 必须提交，否则拒绝开跑
make run MANIFEST=conf/runs/f-len-s104.yaml                            # 一条命令起停
make diag RUN_ID=f-len-s104 WRITE=1                                    # 出事件
make accept RUN_ID=f-len-s104                                          # 验收入库
```

`make run` 前有 `guard-conf`：`conf/` 有未提交或未跟踪的改动就拒绝开跑——没入库的 manifest
等于没有预注册物证，跑出来的数字不可追溯。

## 命令速查

| 命令 | 干什么 | 占 GPU |
|---|---|---|
| `make env` | 装环境（幂等，逐步硬门禁） | 否 |
| `make test` | 12 个自检脚本，296 项 | 否 |
| `make accept [RUN_ID=x]` | G1 十条验收（序列 hash、`client_lag`、五段齐全、窗口对账） | 否 |
| `make replay MANIFEST=…` | 只重建请求序列并比对 hash | 否 |
| `make inject FAULT=… SEED=… [WRITE=1]` | 生成故障注入计划，默认 dry-run | 否 |
| `make diag [RUN_ID=x] [WRITE=1]` | 按 15 s 窗跑阈值规则，默认只看不写 | 否 |
| `make eval [PREFIX=a-conc]` | 打分器；默认只看 `h-*`（holdout），**返回 1 = 分数 FAIL** | 否 |
| `make report` | 重画 6 张图、重出逐事件表与调查记录、同步根目录 `报告.md` | 否 |
| `make s9` | 验收补充：逐窗分类、请求上下文、批次原因、复合事件、显存图（只读） | 否 |
| `make serve` | 只起服务（前台调试） | 是 |
| `make run MANIFEST=…` | 起服务 → warmup → 发车 → 落库 → 停服务 | 是 |
| `make clean` | 清缓存；**不动**观测库与 `results/` | 否 |

## 源码在哪

| 你要找的 | 位置 |
|---|---|
| 请求队列与组批（FCFS / token 预算 / 隔离长请求） | `src/p1/service/batcher.py` |
| 服务与热改入口（`/admin/limit`、`/admin/isolate`） | `src/p1/service/app.py` |
| 五段计时（唯一定义处） | `src/p1/metrics/timing.py` |
| 七张表与账本状态机 | `src/p1/observe/schema.sql`、`writer.py` |
| 阈值规则 / 协变量归因 | `src/p1/diag/rules.py`、`attrib.py`、`rank.py` |
| 处置链与判据 | `src/p1/agent/{instruct,propose,gate,execute}.py`、`judge.py` |
| 故障注入（把"类别"翻译成中性调度变更） | `scripts/inject_fault.py` |
| 评测（唯一读真值的地方） | `eval/s4_mttd.py`、`s5_score.py`、`s7_score.py` |
| 图表与表格生成 | `scripts/s8_figs.py`、`s8_export.py` |

## 数据与许可

- **无外部数据集**。请求是程序生成的合成 prompt 池（短 202 tok / 长 1,010–1,212 tok），
  种子与序列哈希随 manifest 落库，可完全重建。
- **代码**为本课程作业产物；**模型** Qwen3-8B（Apache-2.0）不随仓库分发，由 `make env` 按 revision 拉取并校验。
- `artifacts/obs/p1.db`（原始观测库，17 MB）不入库，可由 `conf/runs/*.yaml` 重跑重建；
  `results/` 下的 `summary.json` 是它的冻结快照，入库。

## 三条注意

1. **`make eval` 返回 1 是正常的**——holdout 2/4 FAIL 是实测结论，不是脚本坏了。
2. **不要动 `freeze`**（`795faf2`）。判据、代码、holdout 名单一起冻在那一刻，之后只写解释。
   硬不变式：`git diff --stat freeze..HEAD -- src conf` 必须为空。
3. **`inject` / `diag` 默认不落盘**，写 conf 与写库都要显式 `WRITE=1`——两者都改物证。

过程记录（每阶段做了什么、哪些结论作废了）在 [`PLAN.md`](PLAN.md) §9 与 [`docs/reports/`](docs/reports/)；
接手的人先读 `docs/handoff/` 里最新那份交接单。
