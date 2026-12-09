# S3 交接单 — 主实验：12 组、转折点曲线、G3

> 面向"另一个会话、零上下文"的接手说明。读这份 + `PLAN.md` §4/§5/§6 + `AGENT.md` 就能开工。
> 写于 2026-12-09。S2 已过 G2：tag `g2` → `46207d7`，`main` 在其后三个提交（`b086c59` warmup 修复、
> `a68dd2a` S2 报告、`f112708` 索引）。

---

## 0. 一句话现状

服务层已经能自己组批：准入队列 + 自由槽位派发 + `max_wait` + token 预算装箱 + 老化防饿死，
整批靠 `pause_generation(mode="keep")` 原子提交，批次账本落 `batches` 表。
**8 个 run、1,203 个批次，`scheduled_ts` 组内极差全部恰为 0.000 ms**（G2 已过）。

**但 S3 有一个必须先解决的问题**：批大小卡在 1–3 条，token 预算（16,384）从未被触及，
所以 fcfs 与 budget 两版**行为完全一样**。照现在的参数跑十二组，会得到两条重合的曲线，
G3 的"P95 差 > 20%"拿不到。详见 §6。

## 1. 接手先跑三条命令（约 3 分钟，不占 GPU）

```bash
cd /mnt/d/AIOps
make test                                             # 72 项 CPU 自检
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py   # 50 项组批器自检
make accept RUN_ID=s2-smoke7-fcfs-w50-s101            # 应 G1 PASS（10/10）
```

任何一条不过，先修环境，别往下写代码。
**`make accept` 不带 RUN_ID 会验"库里最后写入的那个 run"**——现在那是 `cal-12rps-budget-long-s101`
（一个过载 run，142 条没跑完），必然红。这是正常的，不是你弄坏了。

## 2. 不许重开的决定

| 来源 | 内容 |
|---|---|
| `docs/adr/0001` D-1~D-13 | 环境、容量、时钟、token 预算第二道闸（D-11） |
| `docs/adr/0002` D-14/D-15 | 稳态窗口 `discard_start_s`；`client_lag` 自旋窗 10 ms |
| `docs/adr/0003` D-16/D-17 | `sent_ns` 记在发车决策处；`client_lag` 与 `arrival_lag` 必须并列报 |
| `AGENT.md` B 节 | 指标只在 `src/p1/metrics/timing.py`；SQL 不写派生列；`done` 事件必须带五个原始 ns |
| `conf/service/pinned-kv.yaml` | KV 池钉死 `kv_cache_memory_bytes=3,095,396,352`（328 blocks = 20,992 token） |
| 派发模型 | **自由槽位**（有空槽就交，不串行）。串行下 TTFT ≈ 批周期/2 ≈ 1.1 s，且与 max_wait 互斥 |
| barrier | `pause_generation(mode="keep")` → add 整批 → resume。`gather` 已被证伪（12 次只 1 次单 step） |

改任何一条都要先改文档再 commit，且不许在跑完数据后回改与本轮结论相关的条款。

## 3. S3 要交付什么

PLAN §5 六项：

1. 12 份 manifest（§6 命名：`m-{short|mixed}-{fcfs|budget}-r{1|2|3}-s101`，2 负载 × 2 策略 × 3 到达率）
2. 跑完 12 组
3. 到达率–P95 TTFT 曲线（**长短分开**：`mixed` 档按 `prompt_class` 拆）
4. 吞吐 / 每秒输出 token / 峰值显存图（峰值显存只能取 `nvidia-smi`，见 PLAN §3 注）
5. 转折点定位 + 批次记录与 GPU 时间线对齐
6. 批内 token 离散度与等待时间表

**G3 判据**：至少一个条件（同一到达率 + 同一负载）下，两策略 P95 TTFT 差 > 20% 且 CI 不重叠；
拒绝/超时/排队分项有数。

## 4. 已经测到的常数（S3 拿来用，别重测）

| 量 | 值 | 来源 |
|---|---|---|
| 服务容量 | **5.5–5.9 rps**（在飞顶到 15、引擎侧排队仍 <2 ms） | `cal-6/cal-14`，S2 报告 §4.6 |
| 单条服务时间 | p50 **2.3 s**（prefill 160 ms + 64 token decode） | 同上 |
| 批大小 | 3.5 rps：**1.16**（W=50）；12 rps：**2.13**（fcfs）/ **2.46**（budget） | smoke7 / cal-12 |
| fill_ratio（批大小/15） | 0.078 / 0.14 / 0.16 | 同上 |
| 屏障税 | 饱和时 `pause_ms` ≈ **50 ms/批**（等一个 decode step），约占窗口 10% | S2 报告 §4.1/§8 |
| `arrival_lag` | p99 **11.2 ms**（每请求新建 TCP 连接+accept），对 286 ms 间隔是 3.9% | smoke6/7 |
| `client_lag` | p99 **0.037 ms**（发车延迟，与上面不是一回事） | 同上 |
| 启动 | 服务约 21–23 s；60 s 负载的 run 全程约 90 s | 各 run 日志 |
| KV 池 | 20,992 token（钉死后未再漂移，5 个 run 一致） | `/info` |

## 5. 开工前必须拍的四件事（别自己定）

| # | 问题 | 建议起点 | 为什么必须预注册 |
|---|---|---|---|
| 1 | 三档到达率 | **2 / 5 / 7**（欠载 / 临界 / 饱和，容量 5.5–5.9） | 决定曲线形状；D-13 的 0.5/3.5/4.0 已作废（旧配置标定） |
| 2 | 怎么让两版真的分开 | 见 §6，三选一 | 不解决，十二组必然重合，G3 直接判负 |
| 3 | "CI 不重叠"怎么算 | 单 run 内对请求做 bootstrap（n≈300–500），或每条件补 2 个 seed | 矩阵是单 seed，跨 run 的 CI 算不出来；口径必须先写下来 |
| 4 | run 时长与 `discard_start_s` | 60 s；`discard = ceil(15/λ)` 秒（2 rps→8 s，5→3 s，7→3 s） | 窗口规则要随到达率变，且必须写在 manifest 里 |

## 6. 核心风险：批大小是个不动点

**机制**（S2 实测 + 推演）：批大小 = 提交那一刻的空槽数；而空槽是上一批完成时腾出来的。
于是批大小近似自我复制——冷启动时队列是空的，第一批只有 1 条，之后就一直 1–2 条。
**`max_wait` 救不了它**：饱和时准入队列本来就是满的，没有"等待填充"这回事，限制来自空槽。

后果：批内 token 最大只有 1,414（short）/ 11,524（long），而预算是 16,384，
所以装箱、跳过、老化全部不触发，**两版在实现上是同一台机器**。

三条杠杆（选一条，或组合，都要你拍）：

| 方案 | 做法 | 代价 | 备注 |
|---|---|---|---|
| A 加 `batch_target` | 攒到 N 条（或 `max_wait` 超时）才提交，即使有空槽也等 | 等槽 = 等引擎排空 → 退回"静态批处理"，TTFT ≈ 批周期，与 S2 smoke1 同一形态 | 最直接能让批变大；但 TTFT 会到 1.5 s 量级 |
| B 降 token 预算 | 给 budget 单独一份 `conf/service/*.yaml`，`max_num_batched_tokens` 降到批内 token 量级（如 4096） | 改引擎配置 = 新实验组；PLAN §3 当初为"避免配置假象"才取 16384，需要重新论证 | 批大小 2.5 × 1100 ≈ 2,750，4096 就能咬住 |
| C 加长输入 | 用接近 `max_model_len=2048` 的输入 | 要新 prompt 池；且批 2.5 × 2048 ≈ 5,120，仍不到 16,384 | 单靠 C 不够，得配 B |

**推荐 A + B 组合**：`batch_target` 让批到 8，预算降到 8×1100≈8,800 量级（如 9216），
这样装箱才会真的咬人。但这是实验设计决策，**必须先问**。

如果三条都不选，那就得接受"S3 的结论是'两版无差别'"，并把 G3 判负的原因写清楚——
这也是一个可写的结论，但要让用户明确同意。

## 7. 代码在哪、改哪里

| 位置 | 现状 | S3 要做什么 |
|---|---|---|
| `src/p1/service/batcher.py::_collect` | 自由槽位 + `max_wait` | 若要方案 A，加 `batch_target`（等槽逻辑） |
| `src/p1/service/batcher.py::_pack` | fcfs / budget 装箱 + 老化 | 方案 B 改预算来源即可，逻辑不用动 |
| `src/p1/service/config.py` | `policy/max_wait_ms/starvation_n/kv_cache_memory_bytes` | 若加 `batch_target`，同样走 manifest |
| `src/p1/run.py::summarise` | 已出 `by_class`（short/long）、`batches`、`engine_queue_wait`、两种 lag | 曲线脚本直接读 `results/<run_id>/summary.json`，**不要另写指标公式** |
| `scripts/` | `s2_check_boundary.py` 等 | 需要新写 `s3_curves.py`（曲线）与 `s3_g3.py`（判定差 20% + CI） |
| `conf/runs/` | 14 份（n-s101、s2-smoke×7、cal-×6） | 12 份 `m-*`，**先 commit 再跑**（`make run` 会拒脏 conf） |

## 8. 建议顺序

1. **先拍 §5 的四件事**，把它写进 `PLAN.md` §6 与（如果涉及新参数）ADR 0004；
2. **改代码 + 自检**（若需要），跑 3 个 pilot：`m-short-fcfs-r3` / `m-short-budget-r3` / `m-mixed-fcfs-r2`，
   确认两版真的分开、批大小到预期——**pilot 用 `s3-pilot-*` 前缀，不要占用 `m-*` 的 run_id**（一个 id 只能跑一次）；
3. pilot 通过后再跑满 12 组（每 run 约 90 s，合计约 20 min）；
4. 写曲线与 G3 判定脚本，出图；
5. 收尾：`make test` + `make accept RUN_ID=<新 run>` 全绿，更新 PLAN §5/§9，`s3` 分支 commit。

每步收工都在 `s3` 分支 commit，**未过 G3 不许落 main**。

## 9. 陷阱清单（S2 新增的，别再来一遍）

1. **`batch_id` 随 SSE `done` 事件回传**：`still_queued` 的请求收不到 done，库里就没有 `batch_id`，
   那批会变成"无请求指向的空批"。过载 run 必然出现，边界脚本会把它判成"判不了"而不是 FAIL。
2. **`make accept` 默认验最新 run**：过载 run 必然红（成功率不满），要显式 `RUN_ID=`。
3. **`started_ns` 是 per-VM 单调钟**：WSL 的 VM 重启会归零，**不能用来跨 run 排序**（库里有倒挂实例）。
4. **`client_lag` 与 `arrival_lag` 不是一回事**：前者 0.037 ms、后者 11.2 ms。报告里只写前者算造假口径。
5. **`make run` 会拒脏 conf**（连未跟踪文件也算脏）：新 manifest 必须先 commit。
6. **一个 run_id 只能跑一次**（DB 直接拒）；改任何参数 = 新 run_id。
7. **`pause_fast` 用引擎内部接口**：`engine_core.pause_generation_async` 不在公开 API，
   失败时会降级成普通 gather 并把原因写进批次 `notes`——跑完要 `grep` 一下有没有这条。
8. **峰值显存只能取 `nvidia-smi`**：vLLM V1 的引擎在独立进程，主进程 `torch.cuda` 计数恒为 0。
9. **`gather(add_request...)` 不是 barrier**：别退回去用它（S2 探针 12 次里只 1 次单 step）。
10. **WSL 里中文输出在 Git Bash 会花屏**：重定向到文件再读。shell 里 `$VAR` 与 `\n` 会被中间层篡改
    （`\n` 变成 `/n`、`$VAR` 变成空），写字面路径、用 `chr(10).join` 拼文件。

## 10. 环境与命令

```bash
# 分支：从 main 切 s3（main 当前 f112708）
git checkout main && git checkout -b s3

# Python：WSL 内 ~/.venvs/p1（ext4，ADR D-2）；所有脚本都要 PYTHONPATH=src
PYTHONPATH=src ~/.venvs/p1/bin/python -m p1.run --manifest conf/runs/<run_id>.yaml

# 观测库：artifacts/obs/p1.db（schema v2）；服务日志：artifacts/logs/runs/<run_id>.service.log
# 结果三件套：results/<run_id>/{summary.json,known_gaps.json,manifest.sha256}
# 服务端 trace：artifacts/traces/session-*/{requests,batches}.jsonl（最新 = 最近一次 run）

make run MANIFEST=conf/runs/x.yaml          # 起服务 → warmup(15 条一整批) → 发车 → 落库 → 停服务
make replay MANIFEST=...                    # 只重建序列比对 hash（不占 GPU）
make accept RUN_ID=x                        # G1 十条（读库 + results）
make test                                   # 72 项
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_check_boundary.py --run-id x   # G2 边界
```

## 11. 完成 S3 的判定

- 12 组跑完，每组 `results/<run_id>/` 三件套齐，`batches` 表有行、`batch_id` 全部能 join；
- 曲线能回答"哪个到达率开始拐"，且长短分开；
- **G3**：至少一个条件两策略 P95 TTFT 差 > 20%，且 CI 不重叠（口径见 §5 第 3 条）；
- 拒绝/超时/排队分项有数（`counts` 里的 `rejected/timeout/still_queued` 都单独报）；
- 收尾 `make test` + `make accept`（新 run）全绿，再谈 G3 过不过。

---

## 附：给新会话的启动指令

把下面这段整段贴进新会话：

```
你是本项目的开发智能体，接手 S3（主实验）。

开发前先在 git 中从 main 新建 s3 分支。

先按顺序读这五份，不要跳读：
1. PLAN.md —— 重点 §4 阶段表、§5 S3 清单、§6 run 命名、§7 指标口径
2. AGENT.md —— 规则优先于计划；B 节实验纪律、C 节红线
3. docs/handoff/S3-handoff.md —— 本次交接单，含必须拍板的事、批大小不动点的机制、10 条陷阱
4. docs/reports/S2-stage-report.md —— S2 做到哪、§8 是遗留问题
5. docs/adr/0003-client-lag-timing-point.md —— 两种 lag 的口径，别混用

读完立刻跑这三条，确认环境可接手（约 3 分钟，不占 GPU）：
cd /mnt/d/AIOps
make test
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py
make accept RUN_ID=s2-smoke7-fcfs-w50-s101
预期：72 项 PASS / 50 项 PASS / G1 PASS(10/10)。任何一条不过，先停下报我。

不许重开的约束：
- ADR 0001 D-1~D-13、ADR 0002 D-14/D-15、ADR 0003 D-16/D-17 已定，改要先改文档
- 指标公式只存在 src/p1/metrics/timing.py，SQL 里不许写派生列
- KV 池已钉死 20,992 token（conf/service/pinned-kv.yaml），别改回 gpu_memory_utilization 反推
- 派发是"自由槽位"，barrier 是 pause_generation(keep)；gather 已被证伪，别退回去
- 从 main 切 s3 干活，未过 G3 不许落 main
- 一个 run_id 只能跑一次，改参数=新 run_id
- 每完成一步先报验收结果，我确认后再继续

开工前必须问我四件事（交接单 §5）：三档到达率、怎么让 fcfs 与 budget 真的分开、
"CI 不重叠"的计算口径、run 时长与 discard_start_s。

背景（决定了第一步该做什么）：S2 实测批大小只有 1–3 条，token 预算 16,384 从未触及，
所以两版目前行为完全相同。直接跑 12 组会得到两条重合的曲线、G3 判负。
第一条任务是先把这件事解决掉（交接单 §6 给了三个杠杆），而不是先写 manifest。
```

---

## 附二：S3 一开工就会撞上的两个问题（提前说）

1. **G3 的 "CI 不重叠"**：矩阵是单 seed，跨 run 算不出 CI。要么在单 run 内对请求做 bootstrap
   （注意请求间有时间相关性，建议 block bootstrap，块长取一个批周期），要么每条件补 run。
   这条必须先定口径再跑，否则跑完发现"没法判"。
2. **"峰值显存图"**：run 期间需要定时采样 `nvidia-smi`，现在没有采样器。`run.py` 只在跑完后取一次
   `/info` 里的 KV 数字，**没有时间序列**。要么加一个旁路采样（`nvidia-smi --query-gpu=memory.used
   --loop-ms=200` 写文件），要么把"峰值显存"降级成"跑完后的静态读数"并在报告里说明。
