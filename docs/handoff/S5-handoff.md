# S5 交接单 — 归因与混叠：协变量、首选根因、P95 匹配实验、误诊案例

> 面向"另一个会话、零上下文"的接手说明。读这份 + `PLAN.md` §4/§5 S5 + `AGENT.md` 就能开工。
> 写于 2026-12-10。S4 已过 G4：tag `g4` → `2c1907f`，main 已 ff-only 合入。

---

## 0. 一句话现状

S4 把"故障 → 告警 → 指到 request_id → MTTD"整条链路建起来了：三类故障各 3 个 seed
共 9 组正式 run、45 条告警合并成 19 个事件、1,366 个 request_id 全部可 join、
MTTD 6/21/36 s、误报 ttft 0/18 与 queue 1/18。

**S5 是全新的一层**：`diagnoses` 表现在**有结构、0 行数据**；`src/p1/agent/` 不存在；
`eval/` 下只有 `ground_truth/` 与 `s4_mttd.py`；`scripts/` 下没有归因脚本。
S5 要从零建"告警 → 候选根因排序 → 证据"和"混叠对照"两件事。

## 1. 接手先跑三条命令（约 4 分钟，不占 GPU）

```bash
cd /mnt/d/AIOps
make test                                                          # 126 项
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py # 71 项
make accept RUN_ID=f-arrival-s101                                  # G1 PASS(10/10)
```

预期：**126 / 71 / G1 PASS**。任何一条不过，先停下报我。

第四条（确认 S4 的证据还在，可选）：
`PYTHONPATH=src ~/.venvs/p1/bin/python eval/s4_mttd.py`
应输出 MTTD 6/21/36 s 与误报 0/15、0~1/18。

## 2. 不许重开的决定

| 来源 | 内容 |
|---|---|
| `docs/adr/0001` D-1~D-13 | 环境、容量、时钟、token 预算第二道闸 |
| `docs/adr/0002` D-14/D-15 | 稳态窗口 `discard_start_s`；`client_lag` 自旋窗 |
| `docs/adr/0003` D-16/D-17 | `sent_ns` 记在发车决策处；`client_lag` 与 `arrival_lag` 并列报 |
| `docs/adr/0004` D-18~D-21 | `batch_target`、`token_budget` 解耦、CI 口径、run 90 s |
| `docs/adr/0005` D-22~D-29 | S4 阈值/窗口/注入/MTTD 口径、manifest 与 ground truth 的两分法、`detected_at` 语义 |
| `conf/slo_v3.yaml` | 三条阈值（ttft 350 / service queue_wait 200 / error_rate 1%）——**S5 不要动它** |
| `conf/g3.yaml` | G3 判据与 `excluded_conditions`——已冻结 |
| `AGENT.md` B 节 | 指标只在 `src/p1/metrics/timing.py`；SQL 不写派生列；`done` 带五个原始 ns |
| `AGENT.md` B.12 / C 红线 | `src/p1/diag/`、`src/p1/agent/` **不许出现** `root_cause` / `label` / `is_holdout` |
| `conf/service/pinned-kv*.yaml` | KV 池钉死 3,095,396,352 B |
| 派发/屏障 | 自由槽位 + `pause_generation(mode="keep")`；`gather` 已证伪，别退回去 |
| 一个 run_id 只跑一次 | 改任何参数 = 新 run_id（DB 直接拒） |
| `conf/slo_v*.yaml` | 只许新增版本（`slo_v4.yaml`），不许原地改 |

## 3. S5 要交付什么

PLAN §5 七项 + §4 门禁 G5：

1. **协变量归因**：至少覆盖到达率、队列长、生效配置值三类协变量
2. **首选根因排序** + `evidence_json` 能指到 `request_id` / `batch_id`（C 红线）
3. **混叠组 1**：突发流量，并发不变
4. **混叠组 2**：正常序列，并发下降
5. **两组 P95 差 ≤ 预注册容差**（`conf/slo_v3.yaml::ablation.p95_match_tolerance_pct: 10`）
6. **插一次无关 config 变更**，检查诊断是否误判
7. **误诊 / 记录不足案例整理**

**G5 判据**：首选根因正确率可报；**必须有一个真实误诊或记录不足案例**。
后者是硬要求 —— `diagnoses.primary_cause` 允许为空就是为它准备的
（表结构注释：允许"证据不足，排不出首位"这种诚实结论）。

## 4. 已经测到的常数（S5 拿来用，别重测）

| 量 | 值 | 来源 |
|---|---|---|
| 三类故障的首报观测（ttft / queue） | arrival 1673~2505 / 1336~2254；len 386~529 / 379~1200；conc 397~1628 / 315~1375 | S4 §4.2 |
| MTTD | 6 / 21 / 36 s（= 51−45 + 15k，15 s 窗粒度） | S4 §4.2 |
| 误报（23 窗基线 + 18 窗故障前段） | ttft 0/18（最大 346.1，阈值 350，**余量 +1%**）；queue 1/18（202.3） | S4 §4.2 |
| 主信号 / 次信号 | **`service.queue_wait` 是主检测器**；`short.ttft` 贴线，只能当次信号 | S4 §11 / ADR §13 |
| 正常档基线 | short p95 205–274 ms，排队 p95 93–156 ms | S4 §4.2 |
| 服务容量 | fcfs 2.97 / budget 3.50 rps（mixed 10 rps 探针）；short 容量 > 6.0（未测到上界） | S3 §4.1 / S4 §4.1 |
| `f-conc` 的机制 | 8 == `batch_target`，退化为锁步串行批，**不是"并发减半"** | S4 §8 第 4 条 |
| 90 s run 耗时 | 约 2.2 min/组（含 23 s 启动） | S4 实测 |

## 5. 开工前必须拍的事（别自己定）

| # | 问题 | 现状/建议起点 | 为什么必须预注册 |
|---|---|---|---|
| 1 | **混叠两组能不能直接复用 S4 的 `f-*`** | `f-arrival` 与 `f-conc` 在"外部可观测"上本来就该像；但两组目前的 P95 差远大于 10%（arrival 1673+ vs conc 397+）。要么调强度重跑，要么承认"用已有组凑不出对齐" | 决定要不要新烧 4–6 组 run；也决定 S5 是"设计实验"还是"挑选实验" |
| 2 | **P95 对齐用哪个数** | `conf/slo_v3.yaml` 只写了 `p95_metric: short.ttft_ms.p95`，没说整段还是某个窗口；故障 run 的整段 p95 被故障段主导，用它会掩盖混叠 | 口径不定，两组永远"差 3%"或"差 300%"，全看怎么算 |
| 3 | **"无关 config 变更"改哪个键** | `run.py::CONFIG_CHANGE_ALLOWED` 目前**只允许 `max_num_seqs`**。要插"无关"变更必须扩白名单（如 `max_wait_ms` 的 no-op 改动） | 扩白名单是改代码 + 新实验组；不先定，第 6 项做不了 |
| 4 | **误诊案例从哪来** | 现成素材：`f-len-s102` 的 w0（queue 202.3 / ttft 346.1，在 onset 前 24 s）——它是误报，不是误诊。要"误诊"得让诊断**在真故障上排错根因** | G5 硬要求一个真实误诊，不能编；从哪个 case 取必须先定 |

## 6. 核心风险：S4 的弱点会直接传染给 S5

1. **两个阈值都贴线**（ttft +1%、queue −1%）。混叠实验要求"两组 P95 对齐到 10% 以内"，
   而对齐点上阈值本身就在抖动 —— **对齐与可检测性会互相挤压**。
   若两组都贴线，诊断分不开是必然的，不是归因算法不行。
2. **`error_rate` 全程未激活**。三类故障都没出现丢弃，所以"丢弃"这个协变量在
   现有数据里恒为 0，归因时它是个不携带信息的特征。要么接受，要么补一组会出现
   timeout 的过载（那会污染成功率分母，B.9 的口径问题重新出现）。
3. **MTTD 分辨率 = 15 s**。归因要做时间对齐时，6/21/36 三个值会退化成"1~3 个窗"。
   别在报告里把它们当连续量做统计。
4. **`run_id` 前缀泄漏类别**（`f-arrival-*`）。诊断程序**不得据 run_id 分支**；
   S5 的误诊评估要按 run_id 盲化。这是已知的残余泄漏。

## 7. 代码在哪、改哪里

| 位置 | 现状 | S5 要做什么 |
|---|---|---|
| `src/p1/diag/rules.py` | 窗口 → 判据 → incident（430 行） | 只读它产出的 `incidents`，**不要改它的判据** |
| `src/p1/diag/` | 只有 `rules.py` | 新增归因模块（协变量抽取 + 根因排序）；不读 ground truth |
| `src/p1/agent/` | **不存在** | S6 才建；S5 若需要"拟动作"再开，且同样不许有标签字段 |
| `src/p1/observe/writer.py` | 有 `incident_row` / `config_change_row` | 加 `diagnosis_row`，照现有风格做契约校验 |
| `src/p1/observe/db.py` | 有 `insert_diagnoses` + `DIAGNOSIS_COLUMNS` | 直接用，结构不用改 |
| `eval/` | 只有 `ground_truth/` + `s4_mttd.py` | 新增评分脚本（首选根因正确率）；**只有这里能读 ground truth** |
| `conf/runs/` | 9 份 f-* + 4 份 pilot + 14 份 m-* | 新增混叠组 `c-burst-*` / `c-conc-*`（PLAN §6 已给命名） |
| `scripts/inject_fault.py` | 三类故障，读 `slo_v3.yaml` | 混叠组可以复用它的相位机制，但强度要另外预注册 |

## 8. 建议顺序

1. **先拍 §5 四件事**，写进 `PLAN.md` §6 与（涉及新判据时）`conf/s5.yaml` + ADR 0006；
2. 写协变量抽取（纯读库，不占 GPU）：到达率、服务侧 queue_wait、生效配置值、
   批大小/填充率（`batches` 表）、prefill 分项；
3. 写根因排序 + `diagnosis_row`，**先用已有的 19 个事件**跑通"读库 → 排根因 → 落库"，
   与 `eval/ground_truth/` 比对出首选根因正确率（这一步就能出 G5 的一半）；
4. 再决定混叠是"复用 f-*"还是"新跑 c-*"，跑 pilot 调到 P95 对齐；
5. 插无关 config 变更（要先扩 `CONFIG_CHANGE_ALLOWED`）；
6. 整理误诊 / 记录不足案例，写 S5 阶段报告，全绿后合 main、打 `g5`。

每步收工都在 `s5` 分支 commit，**未过 G5 不许落 main**。

## 9. 陷阱清单（S2/S3/S4 攒下的，别再来一遍）

1. **`make accept` 默认验最新 run**：一律显式 `RUN_ID=`。
2. **`make run` 会拒脏 conf**（连未跟踪文件也算脏）：新 manifest 必须先 commit。
   这是 S4 踩过的：pilot 也得先 commit 才能跑。
3. **`started_ns` 是 per-VM 单调钟**：WSL 重启会归零，不能跨 run 排序。
4. **`client_lag` 与 `arrival_lag` 不是一回事**：0.019 ms vs 11 ms。
5. **shell 循环变量会被中间层吃掉**（Git Bash → wsl.exe，S4 踩了 3 次）：
   写死路径，或把循环写进 `.sh` 文件再 `bash 文件`。
6. **中文输出在 Git Bash 会花屏**：重定向到文件再读。
7. **`by_class[cls]` 里没有 `n`**：样本数在 `ttft_ms.n`。
8. **`clear_incidents` 必须两步删**：`merged_into` 自引用 + RESTRICT。
9. **`timing.pct(values, q)` 的 q 是 0–1 小数**，不是 0–100。
10. **验收失败先怀疑验收工具**：S4 的 6 组 G1-1 假失败是 `s1_accept.py` 没传 `phases`。
11. **别用 sleep 轮询代替事件**（B.14）；**别在 `src/p1/` 里读 ground truth**（B.12）。
12. **改 PLAN 的表格行要用足够长的 `old_string`**：S4 两次吃掉上一行日志。

## 10. 环境与命令

```bash
# 分支：从 main 切 s5（main 当前 2c1907f，tag g4）
git checkout main && git checkout -b s5

# Python：WSL 内 ~/.venvs/p1；所有脚本都要 PYTHONPATH=src
# 观测库：artifacts/obs/p1.db；服务日志：artifacts/logs/runs/<run_id>.service.log

make test
make run MANIFEST=conf/runs/x.yaml
make replay MANIFEST=conf/runs/x.yaml
make accept RUN_ID=x
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s4_diagnose.py --run-id x --write
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_check_boundary.py --run-id x
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s4_mttd.py
```

## 11. 完成 S5 的判定

- 混叠两组各有 ≥3 个 seed，实际 P95 差 ≤ 10%（`conf/slo_v3.yaml::ablation`），
  对齐失败的组要如实报"没对上"；
- `diagnoses` 有行，每行 `ranked_json` 按 score 降序、`evidence_json` 指得到 `request_id`/`batch_id`；
- 首选根因正确率有数（分母 = 参与评分的 incident 数，写清哪些被排除）；
- **至少一个真实误诊或"证据不足排不出首位"的案例**，写清为什么；
- `make test` + `make accept`（新 run）全绿，再谈 G5 过不过。

---

## 附：给新会话的启动指令

把下面这段整段贴进新会话：

```
你是本项目的开发智能体，接手 S5（归因与混叠）。

开发前先在 git 中从 main 新建 s5 分支。

先按顺序读这五份，不要跳读：
1. PLAN.md —— 重点 §4 阶段表、§5 S5 清单、§6 run 命名、§7 指标口径
2. AGENT.md —— 规则优先于计划；B 节实验纪律（尤其 B.12 标签隔离）、C 节红线
3. docs/handoff/S5-handoff.md —— 本次交接单，含必须拍板的事、S4 弱点如何传染、12 条陷阱
4. docs/reports/S4-stage-report.md —— S4 做到哪、§8 是 known_gaps
5. conf/slo_v3.yaml —— 预注册的告警阈值与混叠容差

读完立刻跑这三条，确认环境可接手（约 4 分钟，不占 GPU）：
cd /mnt/d/AIOps
make test
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py
make accept RUN_ID=f-arrival-s101
预期：126 项 PASS / 71 项 PASS / G1 PASS(10/10)。任何一条不过，先停下报我。

不许重开的约束：
- ADR 0001~0005 已定（D-1~D-29），改要先改文档
- 指标公式只存在 src/p1/metrics/timing.py，SQL 里不许写派生列
- KV 池已钉死 20,992 token，别改回 gpu_memory_utilization 反推
- 派发是"自由槽位"，barrier 是 pause_generation(keep)；gather 已被证伪
- conf/slo_v3.yaml 的三条阈值不许动（正式数据已产生，改了就是 v4 且 holdout 作废）
- src/p1/diag 与 src/p1/agent 里不许出现 root_cause / label / is_holdout 字段名
- 只有 eval/ 下程序能读 eval/ground_truth/
- 从 main 切 s5 干活，未过 G5 不许落 main
- 一个 run_id 只能跑一次，改参数=新 run_id
- 每完成一步先报验收结果，我确认后再继续

开工前必须问我四件事（交接单 §5）：
混叠两组能不能直接复用 S4 的 f-*、P95 对齐用整段还是窗口、
"无关 config 变更"改哪个键（现在白名单只有 max_num_seqs）、误诊案例从哪来。

背景（决定了第一步该做什么）：库里 diagnoses 表 0 行但结构已建
（primary_cause 允许为空，就是为"证据不足"准备的）；incidents 已有 19 个事件
（9 组正式 + 4 组 pilot + S3 的若干）；eval/ 下只有 ground_truth 与 s4_mttd.py；
src/p1/agent/ 不存在。S5 是从零建归因这一层，不是改现有代码。
```
