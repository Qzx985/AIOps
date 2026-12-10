# S4 交接单 — 故障与规则：三类注入、阈值诊断、事件合并、MTTD

> 面向"另一个会话、零上下文"的接手说明。读这份 + `PLAN.md` §4/§5 S4 + `AGENT.md` 就能开工。
> 写于 2026-12-10。S3 已过 G3：tag `g3` → `ae2c258`，`main` 在其后一个文档提交（`d5e7f3a` S3 阶段报告）。

---

## 0. 一句话现状

服务层已经能自己组批（准入队列 + 自由槽位 + `batch_target` + `token_budget` + `pause_generation(keep)` 原子提交），
S3 跑完 12 组主实验、**G3 通过**（3.0 rps / mixed / short 上两版 P95 TTFT 差 +24.7%、CI 不重叠）。

**S4 是全新的一层**：现在库里 `incidents` / `diagnoses` 两张表**有结构、没有任何写入方**；
`src/p1/diag/` 只有一个空 `__init__.py`；`eval/` 目录不存在；`scripts/inject_fault.py` 不存在；
`conf/slo.yaml` 的三条告警阈值**至今没有任何程序在读**。S4 要从零把这条链路建起来。

**开工前必须先解决一个会直接让 G4 判负的问题**（详见 §5 第 1 条）：
`conf/slo.yaml` 里 `engine_queue_wait_p95_high: > 50 ms` 这条规则，在 S2 之后的架构下**永远不触发**
（S3 实测引擎侧 queue_wait p50 0.5–0.8 ms、p95 1.0–1.5 ms，而服务侧是 85–620 ms）。
照现状做，S4 会"一条告警都检测不到"，然后误以为是代码写错了。

## 1. 接手先跑三条命令（约 3 分钟，不占 GPU）

```bash
cd /mnt/d/AIOps
make test                                                          # 72 项 CPU 自检
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py # 63 项组批器自检
make accept RUN_ID=m-mixed-fcfs-r3-s101                            # 应 G1 PASS（10/10）
```

预期：**72 项 PASS / 63 项 PASS / G1 PASS(10/10)**。任何一条不过，先停下报我。

可选第四条（确认 S3 的证据还在）：`PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_g3.py --prefix m-`
应输出 `G3: PASS`（1/8 条件满足，3.4 rps 标"参考"）。

**`make accept` 不带 RUN_ID 会验"库里最后写入的那个 run"**——现在那是 `m-mixed-budget-r4-s101`
（3.4 rps 过载档，TTFT 很大但全部 success），它未必红，但**不是**你要验的那组。一律显式给 RUN_ID。

## 2. 不许重开的决定

| 来源 | 内容 |
|---|---|
| `docs/adr/0001` D-1~D-13 | 环境、容量、时钟、token 预算第二道闸 |
| `docs/adr/0002` D-14/D-15 | 稳态窗口 `discard_start_s`；`client_lag` 自旋窗 10 ms |
| `docs/adr/0003` D-16/D-17 | `sent_ns` 记在发车决策处；`client_lag` 与 `arrival_lag` 并列报 |
| `docs/adr/0004` D-18~D-21 | `batch_target`（等槽数 = 本批实际条数）、`token_budget` 服务层解耦、CI 口径、run 90 s |
| `conf/g3.yaml` | G3 判据与 `excluded_conditions`（3.4 rps 预注册排除）——**S4 不要动它** |
| `AGENT.md` B 节 | 指标只在 `src/p1/metrics/timing.py`；SQL 不写派生列；`done` 必须带五个原始 ns |
| `AGENT.md` B.12 / C 红线 | `src/p1/diag/`、`src/p1/agent/` **不许出现** `root_cause` / `label` / `is_holdout` 字段名 |
| `conf/service/pinned-kv*.yaml` | KV 池钉死 3,095,396,352 B（328 blocks = 20,992 token） |
| 派发/屏障 | 自由槽位 + `pause_generation(mode="keep")`；`gather` 已被证伪，别退回去 |
| 一个 run_id 只跑一次 | 改任何参数 = 新 run_id（DB 直接拒） |

改任何一条都要先改文档再 commit，且不许在跑完数据后回改与本轮结论相关的条款。

## 3. S4 要交付什么

PLAN §5 五项 + §4 门禁：

1. `scripts/inject_fault.py` —— **三类故障**（PLAN §6 给的三组：`f-arrival` 流量增加 / `f-len` 输入变长 / `f-conc` 并发上限降低）
2. 正常 + 三类 × 3 seed 跑完（`n-s{101,102,103}` 已有 s101；`f-*-s{101,102,103}`）
3. 阈值规则诊断 `src/p1/diag/rules.py`（读 `conf/slo.yaml` 的预注册阈值，**不许自己另定一套数**）
4. 告警按事件合并表（`incidents.event_key` / `merged_into` 已建好索引）
5. MTTD / 正常窗口误报统计

**G4 判据**：每类可重放；告警能指到 `request_id`；MTTD 与误报可出数。

三件事的口径提醒：

- **可重放** = 同一 seed 重跑，故障注入时刻与序列 hash 一致（复用 `make replay` 的思路，注入脚本要能只重建不执行）；
- **指到 request_id** = `incidents.evidence_json` 里必须有受影响请求的 `request_id` 列表，且能在库里 join 到（C 红线：追不回的数字不许写）；
- **MTTD** = `detected_at_ns - window_end_ns`（schema 已按这个定义，`CHECK detected_at >= window_end` 已强制）。

## 4. 已经测到的常数（S4 拿来用，别重测）

| 量 | 值 | 来源 |
|---|---|---|
| 服务容量 | fcfs **2.97** / budget **3.50** rps（10 rps 过载探针） | S3 §4.1 |
| 容量随负载漂移 | 3.4 rps 时 fcfs 实际撑住 **3.30**（批 2.23，比过载时的 6.32 小、效率更高） | S3 §4.2 |
| P95 TTFT（mixed / short 类） | 1.2→375、2.67→1,682、3.0→2,204、3.4→6,052 ms | S3 §4.2 |
| P95 TTFT（short 负载） | 1.2→263、2.67→213、3.0→215 ms（**三档都没到拐点**） | S3 §4.2 |
| 服务侧 queue_wait p50 | 85 / 135 / 620 ms（1.2 / 3.0 / 3.4 rps） | S3 §4.4 |
| **引擎侧 queue_wait** | **p50 0.5–0.8 ms、p95 1.0–1.5 ms（过载档也是）** | 本次核对 |
| 单条服务时间 | p50 2.3 s（prefill + 64 token decode） | S2 §4.6 |
| 屏障税 | 饱和时 `pause_ms` ≈ 50 ms/批 | S2 §8 |
| `arrival_lag` | p99 11.2 ms（每请求新建 TCP） | S2 §4.7 |
| 启动 | 服务约 21–23 s；90 s 负载的 run 全程约 150 s | 各 run 日志 |
| 峰值显存 | 21,310–22,106 MiB（KV 钉死后无压力） | S3 §4.2 |

## 5. 开工前必须拍的事（别自己定）

| # | 问题 | 现状/建议起点 | 为什么必须预注册 |
|---|---|---|---|
| 1 | **告警阈值要不要重注册** | `slo.yaml` 三条里有一条**是死规则**（引擎侧 queue_wait 实测 ≤1.5 ms，阈值 50 ms 永远不触发）；另两条也会误报（SLO 250 ms 在 mixed/1.2 rps 就已被击穿：375 ms） | 按 B.10 只能**新增 `conf/slo_v2.yaml`**，不许原地改。不先定，S4 要么检测不到、要么 100% 误报 |
| 2 | 三类故障怎么"注入" | `f-arrival`/`f-len` 换 workload 就行；`f-conc` 要降 `max_num_seqs`，**必须重启服务**（引擎参数），是"整段 run 异常"还是"run 中途切换"？ | 决定 MTTD 有没有意义：整段异常时 MTTD 只能从 run 起点算，中途切换才有"故障发生时刻" |
| 3 | 检测窗口多长 | `slo.yaml` 写的是 `window_s: 30`，但 S3 的 run 只有 90 s（扣掉 discard 只剩 77–85 s），30 s 窗口只有 3 个点 | 窗口太长 → MTTD 分辨率粗；太短 → 近饱和点 P95 抖（S3 §8 第 3 条），误报爆表 |
| 4 | "正常窗口"用哪些 run 当误报基线 | 候选：`m-short-{fcfs,budget}-r2/r3`（213–228 ms，SLO 内）；`m-mixed-*-r1`（375 ms，**已击穿 SLO**，不能当正常） | 误报率的分母必须是"公认正常"的 run，选错了结论就是反的 |

## 6. 核心风险：S3 的三条弱点会直接传染给 S4

1. **近饱和点 P95 不平稳**：S3 在 3.4 rps 上，同配置同 seed 两次运行，平稳性结论相反（rho 0.324 vs 0.104）。
   → S4 若用 P95 做告警判据，**故障强度必须落在稳定区**，否则"检测到"和"没检测到"是掷硬币。
2. **run 间方差大**：同配置 pilot 3,471 ms vs 正式 2,204 ms（差 57%）。单 run 内 bootstrap 不覆盖这个方差。
   → 误报统计不能只跑一组"正常"，至少 3 seed（PLAN 已经要求 3 seed，别省）。
3. **吞吐=到达率的 run 没有饱和**：S3 的 12 组全部 100% success。若 S4 的故障是"流量增加"，
   必须加到**超过 2.97 rps**才看得出效果，否则故障 run 和正常 run 一样。

## 7. 代码在哪、改哪里

| 位置 | 现状 | S4 要做什么 |
|---|---|---|
| `src/p1/diag/` | 只有空 `__init__.py` | 新增 `rules.py`（读 `conf/slo*.yaml` 的阈值 → 滑窗 → 产出 incident 候选） |
| `src/p1/observe/schema.sql` | `incidents` / `diagnoses` 表与索引**已建好**（含 `event_key`/`merged_into`/`evidence_json`） | 不用改结构；写之前先读字段注释（窗口自洽、只含外部可观测信息） |
| `src/p1/observe/writer.py` | 有 `request_row` / `build_run_spec` / 契约校验 | 加 `incident_row` / `diagnosis_row`，照现有风格做契约校验（缺字段当场炸） |
| `conf/slo.yaml` | 三条告警阈值，**没有任何程序读** | 不许改；新增 `conf/slo_v2.yaml`（第 5 节第 1 条拍完再写） |
| `scripts/` | 无 `inject_fault.py` | 新增；要能 `--dry-run` 只重建序列（可重放的物证） |
| `eval/` | **不存在** | 建 `eval/ground_truth/<run_id>.json`（根因、注入时刻、类别）。只有 `eval/` 下程序能读（B.12） |
| `src/p1/run.py` | 有 `check_env` / `known_gaps` / 显存采样 | 故障 run 也走同一个 `make run`，别另写一套启动逻辑 |
| `conf/runs/` | 14 份 m-* + 10 份 pilot | 新增 `n-s{102,103}` 与 `f-{arrival,len,conc}-s{101,102,103}` |

## 8. 建议顺序

1. **先拍 §5 四件事**，把结论写进 `PLAN.md` §6 与（涉及新阈值时）`conf/slo_v2.yaml` + ADR 0005；
2. 写 `scripts/inject_fault.py`（先只支持 `--dry-run` 重建序列，证明"可重放"）；
3. 写 `src/p1/diag/rules.py` + `incident_row`，先用**已有库里的 run**（不花 GPU）跑通"读库 → 滑窗 → 产 incident → 落库"；
4. 跑 3 个 pilot（`s4-pilot-*`）确认三类故障各自能被检测到、且正常 run 不误报；
5. 再跑满 `n-s{102,103}` + `f-*-s{101,102,103}`（约 9–11 组，每组约 150 s）；
6. 出 MTTD / 误报表，写 S4 阶段报告，`make test` + `make accept` 全绿后合 main、打 `g4`。

每步收工都在 `s4` 分支 commit，**未过 G4 不许落 main**。

## 9. 陷阱清单（S2/S3 攒下的，别再来一遍）

1. **`slo.yaml` 的引擎侧排队规则已失效**（§5 第 1 条）——别拿它当"检测不到就是代码错"。
2. **`make accept` 默认验最新 run**：过载 run 必然红，要显式 `RUN_ID=`。
3. **`started_ns` 是 per-VM 单调钟**：WSL 重启会归零，不能跨 run 排序（库里已有倒挂实例）。
4. **`client_lag` 与 `arrival_lag` 不是一回事**：0.037 ms vs 11.2 ms，只报前者算造假口径。
5. **`make run` 会拒脏 conf**（连未跟踪文件也算脏）：新 manifest 必须先 commit。
6. **一个 run_id 只能跑一次**：改任何参数 = 新 run_id。
7. **`pause_fast` 用引擎内部接口**：失败会降级成 gather 并把原因写进批次 `notes`——跑完 `grep` 一下。
8. **峰值显存只能取 `nvidia-smi`**：主进程 `torch.cuda` 计数恒为 0（引擎在子进程）。
9. **`gather(add_request...)` 不是 barrier**：别退回去。
10. **shell 里 `$VAR` 与 `\n` 会被中间层吃掉**（Git Bash → wsl.exe）：写字面路径、别用循环变量。
11. **中文输出在 Git Bash 会花屏**：重定向到文件再读。
12. **`by_class[cls]` 里没有 `n`**：样本数在 `ttft_ms.n`（S3 踩过 KeyError）。
13. **近饱和点 P95 不平稳**：判"检测到/没检测到"之前，先跑 `s3_g3.py` 里的 `spearman_vs_time` 看一眼 rho。

## 10. 环境与命令

```bash
# 分支：从 main 切 s4（main 当前 d5e7f3a）
git checkout main && git checkout -b s4

# Python：WSL 内 ~/.venvs/p1（ext4）；所有脚本都要 PYTHONPATH=src
PYTHONPATH=src ~/.venvs/p1/bin/python -m p1.run --manifest conf/runs/<run_id>.yaml

# 观测库：artifacts/obs/p1.db（schema v2）；服务日志：artifacts/logs/runs/<run_id>.service.log
# 结果三件套：results/<run_id>/{summary.json,known_gaps.json,manifest.sha256}
# 显存采样：artifacts/mem/<run_id>.csv（200 ms 一次，不进指标口径）

make run MANIFEST=conf/runs/x.yaml
make replay MANIFEST=conf/runs/x.yaml      # 只重建序列比对 hash（不占 GPU）
make accept RUN_ID=x
make test
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_check_boundary.py --run-id x
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_g3.py --prefix m-
```

## 11. 完成 S4 的判定

- 三类故障各有 `f-*-s{101,102,103}` 三组结果，`make replay` 能重建同一序列；
- `incidents` 有行、`evidence_json` 里的 `request_id` **全部能在 `requests` 表 join 到**；
- 事件合并生效：同一 `event_key` 的连续告警并成一条（`merged_into` 指向首条）；
- MTTD 有数（按 §5 拍定的窗口口径），正常 run 的误报率有数（分母 = 正常窗口数，写清是哪些 run）；
- `make test` + `make accept`（新 run）全绿，再谈 G4 过不过。

---

## 附：给新会话的启动指令

把下面这段整段贴进新会话：

```
你是本项目的开发智能体，接手 S4（故障与规则）。

开发前先在 git 中从 main 新建 s4 分支。

先按顺序读这五份，不要跳读：
1. PLAN.md —— 重点 §4 阶段表、§5 S4 清单、§6 run 命名、§7 指标口径
2. AGENT.md —— 规则优先于计划；B 节实验纪律（尤其 B.12 标签隔离）、C 节红线
3. docs/handoff/S4-handoff.md —— 本次交接单，含必须拍板的事、S3 的三条弱点如何传染、13 条陷阱
4. docs/reports/S3-stage-report.md —— S3 做到哪、§8 是遗留问题
5. conf/slo.yaml 与 conf/g3.yaml —— 预注册的告警阈值与 G3 判据

读完立刻跑这三条，确认环境可接手（约 3 分钟，不占 GPU）：
cd /mnt/d/AIOps
make test
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py
make accept RUN_ID=m-mixed-fcfs-r3-s101
预期：72 项 PASS / 63 项 PASS / G1 PASS(10/10)。任何一条不过，先停下报我。

不许重开的约束：
- ADR 0001 D-1~D-13、ADR 0002 D-14/D-15、ADR 0003 D-16/D-17、ADR 0004 D-18~D-21 已定，改要先改文档
- 指标公式只存在 src/p1/metrics/timing.py，SQL 里不许写派生列
- KV 池已钉死 20,992 token（conf/service/pinned-kv.yaml），别改回 gpu_memory_utilization 反推
- 派发是"自由槽位"，barrier 是 pause_generation(keep)；gather 已被证伪
- conf/slo.yaml 只许新增版本（slo_v2.yaml），不许原地改
- src/p1/diag 与 src/p1/agent 里不许出现 root_cause / label / is_holdout 字段名
- 从 main 切 s4 干活，未过 G4 不许落 main
- 一个 run_id 只能跑一次，改参数=新 run_id
- 每完成一步先报验收结果，我确认后再继续

开工前必须问我四件事（交接单 §5）：告警阈值要不要重注册（引擎侧那条已失效）、
三类故障怎么注入（整段 run 还是中途切换）、检测窗口多长、正常窗口误报基线用哪些 run。

背景（决定了第一步该做什么）：库里 incidents/diagnoses 两张表有结构但没有任何写入方，
src/p1/diag 是空的，eval/ 不存在，inject_fault.py 不存在，slo.yaml 的三条阈值至今没有程序在读。
S4 是从零建这条链路，不是改现有代码。
```

---

## 附二：S4 一开工就会撞上的三个问题（提前说）

1. **`f-conc`（并发上限降低）必须重启服务**：`max_num_seqs` 是引擎参数，不是热可改的。
   如果故障要求"run 中途切换"，就得在 run 里重启服务——那会打断 SSE 流、产生一批
   `still_queued`/`error`，这些**本身就是故障信号**，但也会污染成功率分母，口径要先定。
2. **30 s 检测窗口在 90 s 的 run 里只有 3 个点**：P95 由 3 个滑窗决定，MTTD 的分辨率就是 30 s。
   要么缩短窗口（但 S3 的抖动会变成误报），要么加长 run（90→150 s，机时翻倍）。
3. **误报基线可能根本不存在**：S3 的 mixed 组在 1.2 rps 就已经 375 ms（SLO 250 ms）。
   真正"正常"的只有 short 负载的 r2/r3（213–228 ms）。如果故障是 mixed 上的，
   正常基线就得另造——这属于实验设计决策，S4 不许自己拍。
