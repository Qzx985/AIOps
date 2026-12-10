# S6 交接单 — 处置与撤销：指令→提案→审核→执行→观察窗→撤销

> 面向"另一个会话、零上下文"的接手说明。读这份 + `PLAN.md` §4/§5 S6 + `AGENT.md` 就能开工。
> 写于 2026-12-10。S5 已过 G5：tag `g5` → `b6bffab`，其后 `de5bbe0` 是纯文档提交。

---

## 0. 一句话现状

S5 把"告警 → 候选根因排序 → 证据"建起来了：**30 条诊断**（27 条有首选根因），
正式 9 组首选根因 **16/18 = 88.9%**，混叠两臂 **11/11**，混叠 P95 **16.3%**（没对上，如实报）。

**S6 是全新的一层，而且第一次会"真的动系统"**：`actions` 表**有结构、0 行数据**；
`src/p1/agent/` 不存在；没有任何"提案 / 审核 / 执行 / 撤销"的代码。
`/admin/limit` 只能热改 `max_num_seqs` 与 `token_budget`，且**默认 403**（要 `--admin-limit`）。
`run.py::apply_config_changes` 是 **manifest 驱动**的定时变更，**不是** S6 要的"指令驱动 + 人工闸门"，
两者不要混。

## 1. 接手先跑三条命令（约 4 分钟，不占 GPU）

```bash
cd /mnt/d/AIOps
make test                                                        # 172 项
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py   # 75 项
make accept RUN_ID=c-burst-s101                                  # G1 PASS(10/10)
```

预期：**172 / 75 / G1 10/10**。任何一条不过，先停下报我。

第四条（确认 S5 的证据还在，可选）：
```bash
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s5_score.py            # 16/18 = 88.9%
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s5_score.py --set ablation   # 11/11
```

## 2. 不许重开的决定

| 来源 | 内容 |
|---|---|
| `docs/adr/0001`~`0005` | D-1~D-29：环境、容量、时钟、token 预算闸、稳态窗、client/arrival lag 并列、CI 口径、S4 阈值与注入 |
| `docs/adr/0006` | D-30~D-34：词表 4 项、只读 4 张公开表、基线固定 w0/w1、混叠口径、无关变更的可证明性 |
| `conf/slo_v3.yaml` | 三条阈值（350 / 200 / 1%）——**S6 不许动**。处置实验若要改阈值，那是新版本 slo_v4 且 holdout 作废 |
| `conf/s5.yaml` | 词表与打分权重。**不许在 S6 里回头修 `config_lowered_recent` 的 15 s 回看窗**（那是 S5 已验证过的规则，改它要开 `s5_v2` + 两版并列报，见 S5 报告 §8.3） |
| `AGENT.md` C 红线 | **处置动作未经人工 approve 直接执行 = 实验作废**；诊断程序不许读根因标签；报告里不许有追不回的数字 |
| `AGENT.md` B.15 | 账本只追加；`actions` 的 DELETE / UPDATE 已被 schema 触发器挡住，不许绕 |
| `conf/service/pinned-kv*.yaml` | KV 池钉死 3,095,396,352 B（20,992 token），别改回按 util 反推 |
| 派发/屏障 | 自由槽位 + `pause_generation(mode="keep")`；`gather` 已证伪（S2 探针） |
| 一个 run_id 只跑一次 | 改任何参数 = 新 run_id（DB 直接拒） |

## 3. S6 要交付什么

PLAN §5 六项 + §4 G6：

1. **指令解析** + **提案生成**（含影响面、预期收益、回滚方案）
2. **人工 approve 闸门**（`actions.status='approved'` 必须有 `actor`，schema 已强制）
3. **三类动作**：`restore_config` / `isolate_long` / `resize_capacity`
4. **观察窗统计**（处置前后同批请求对比）
5. **undo 执行与验证**
6. **action ledger**（`actions` 表，一行 = 一次状态迁移）

**G6 判据**：同批请求前后 P95 对比**可复现**；撤销后**指标可回**。
前者要求"再来一次还是这个结论"，后者要求撤销不是摆设。

## 4. 已经测到的常数（S6 拿来用，别重测）

| 量 | 值 | 来源 |
|---|---|---|
| 正常档基线 | short p95 205–274 ms；排队 p95 93–156 ms | S4 §4.2 / S5 §4.2 |
| 三类故障的故障段 P95 | arrival 1,914–15,450；len 216–2,542；conc 221–1,234 | S5 §4.4 |
| **同配置同 seed 两次运行的差** | 故障段池化 **640.3 vs 374.5（52.4%）** | S5 §4.4 —— **这是 S6 前后对比的噪声底** |
| conc 臂跨 seed 极差 | 612.4 / 221.2 / 818.4（**3.7×**） | S5 §4.4 |
| 检出的 seed 依赖 | `c-conc-s102` 三个故障窗全部低于 350，**零告警** | S5 §4.4 |
| 诊断首选根因 | 27/30 有根因；**3 个为 NULL**（`f-conc-s102` w4 ×2、`f-len-s102` w0 ×1） | S5 §4.3 |
| `actions` 现状 | **0 行**；schema v2；`source` 枚举里已有 `action` | 库直查 |
| 热改入口 | `/admin/limit`：`max_num_seqs`（≥ `batch_target`）、`token_budget`（budget 臂拒）；**一次只能一个键** | S5 代码 |
| 90 s run 耗时 | 约 2.2 min/组（含 23 s 启动） | S4/S5 实测 |

## 5. 开工前必须拍的事（别自己定）

| # | 问题 | 现状/建议起点 | 为什么必须预注册 |
|---|---|---|---|
| 1 | **处置实验的时段结构**：一个 run 内四段，还是 PLAN §6 的 6 组 before/after？ | 建议**一个 run 内四段、时长 150 s**：故障 20 s → 处置 50 s → 撤销 95 s；窗口仍 15 s 不变。理由：S5 已量到**同配置同 seed 两次跑差 52.4%**，跨 run 比"前后"会把效果埋进噪声 | 决定要不要新烧 3~6 组 150 s 的 run；也决定"前后对比"到底在比什么 |
| 2 | **"同批请求"怎么定义** | 建议：同一 run 内、同一 `prompt_class`、处置前窗口 vs 处置后窗口的请求集。**不是同一个 `batch_id`** —— 一个批是原子的，批内没有"前后" | 口径不定，前后对比永远"有效"或永远"无效"，全看怎么算 |
| 3 | **undo 的验证容差** | 建议 **25%**（不沿用 10%：S5 证明 10% 在 run 间方差下不可达）。第二判据：撤销后**不再新发告警事件** | 10% 会得到"撤销失败"的假结论；容差必须跑之前定 |
| 4 | **`isolate_long` 的实现成本** | 唯一要改调度路径的动作：长请求单独 admit 队列 + 独立组批。**风险点**：现在 `engine.add_batch` 的 pause/resume 没有全局锁，两路并发提交会让"整批进同一 step"失效（G2 的边界性质当场破） | 决定是"三类都做"还是"两类 + 记 known_gap"；也决定要不要先加提交锁 |

三类动作与故障维度的推荐映射（单因子，处置恰好打在故障的那个维度上）：

| 故障 | 处置动作 | 机制 |
|---|---|---|
| `f-conc`（并发上限被下调） | `restore_config` | `/admin/limit` 把 `max_num_seqs` 调回 15 |
| `f-arrival`（到达率上移） | `resize_capacity` | 抬高服务侧并发上限/攒批目标，吸收突发 |
| `f-len`（长短混合） | `isolate_long` | 长请求独立排队，短请求不再被尾效应拖住 |

**approve 的形态由 schema 决定，没有第二种选择**：`status='approved'` 必须有 `actor`，
且 `actor` 应为 `human:<name>`；脚本自己 approve = 违反 C 红线。
建议三段式 CLI，三次人工动作各留一行账本：
`s6_act propose` → `s6_act approve --actor human:<name>` → `s6_act execute`。

## 6. 核心风险：S5 的弱点会直接传染给 S6

1. **前后对比的噪声底就是 52%。** S5 用同一份 manifest、同一个 seed 跑两次，
   故障段 P95 相差 52.4%。所以"处置后 P95 降了 30%"在跨 run 比较里**什么都不能说明**。
   这是第 1 项必须选"一个 run 内四段"的真正原因：只有同进程、同序列前缀，前后才可比。
2. **阈值贴线 + 检出是 seed 依赖的。** `c-conc-s102` 三窗全不越线、零告警。
   如果处置实验挑到这种 seed，"处置前"就没有告警可对着看，观察窗没有分母。
3. **3 条诊断为 NULL（证据不足）。** 这正是 S6 的闸门：`primary_cause` 为空时
   **必须拒绝生成提案**（"不知道该修什么，就不要动手"）。这条要写进代码，不只是写在文档里。
4. **`error_rate` 维度缺失**（15 组零失败）。所以"处置避免了丢弃"这种收益**无法证明**，
   只能证明延迟维度的收益。报告不许把"没丢请求"写成处置的功劳。

## 7. 代码在哪、改哪里

| 位置 | 现状 | S6 要做什么 |
|---|---|---|
| `src/p1/observe/schema.sql::actions` | 表与触发器已建，0 行 | **不动**。7 个 status、4 个 action_type、5 条 CHECK 已经够用 |
| `src/p1/observe/db.py` | 没有 actions 的写入接口 | 加 `insert_actions` / `current_action_state(action_id)`（取 seq 最大那行） |
| `src/p1/observe/writer.py` | 有 `incident_row` / `config_change_row` / `diagnosis_row` | 加 `action_row`，照现有风格：提案行必须带三件套、执行行必须带目标版本与观察窗 |
| `src/p1/agent/` | **不存在** | 新建：`instruct.py`（指令→动作参数）、`propose.py`（读 diagnosis + 协变量→提案）、`gate.py`（approve 闸门）。**同样不许出现真值字段名**（B.12，与 diag 同标准） |
| `src/p1/service/batcher.py` | 有 `set_max_num_seqs` / `set_token_budget` | `isolate_long` 需要新队列 + 独立组批；**先给 `engine.add_batch` 加提交锁**，否则两路并发会破 G2 |
| `src/p1/service/app.py::/admin/limit` | 支持两个键，一次一个 | 若 `isolate_long` 需要运行中开关，加一个 `POST /admin/isolate`（默认 403，理由同 admin/limit） |
| `scripts/` | 无处置脚本 | `s6_act.py`（propose/approve/execute/observe/undo 五个子命令）、`s6_verify_*.py` |
| `eval/` | 有 `s4_mttd.py` / `s5_score.py` | 新增处置效果评估：前后窗对比 + 撤销回归 + 可复现性（两次跑同一处置，结论是否一致） |
| `conf/runs/` | 61 个 run | 新增 `a-{arrival,len,conc}-before/after`（或按第 1 项的决定换成单 run 四段） |

## 8. 建议顺序

1. **先拍 §5 四件事**，写进 `PLAN.md` §6 与 `conf/s6.yaml` + ADR 0007（预注册：时段结构、同批口径、undo 容差、动作参数）；
2. 写 `action_row` + `db.insert_actions` + 自检（纯 CPU）：**账本语义先立住**——
   proposed 缺 proposal_json 必须被拒、approved 缺 actor 必须被拒、executed 缺 target_config_version 必须被拒、
   同一 action_id 的 seq 必须连续递增、**不许 UPDATE**（触发器已挡，自检要验证它真的挡）；
3. 用**已有 30 条诊断**跑通"读诊断 → 出提案"（不占 GPU、不动系统）：报告里要有"影响面/预期收益/回滚方案"三件套，
   并对 3 条 NULL 诊断断言**拒绝提案**；
4. 再做 `restore_config` 和 `resize_capacity` 两条（都走 `/admin/limit`，最小风险），
   在一个 run 内跑 before→处置→观察→撤销→再观察；
5. `isolate_long` 放最后：先加提交锁、跑 `s2_check_boundary` 证明 G2 没被破，再动真负载；
6. 整理处置前后对比 + 撤销回归 + 可复现性，写 S6 阶段报告，全绿后合 main、打 `g6`。

每步收工都在 `s6` 分支 commit，**未过 G6 不许落 main**。

## 9. 陷阱清单（S2/S3/S4/S5 攒下的，别再来一遍）

1. **`make accept` 默认验最新 run**：一律显式 `RUN_ID=`。
2. **`make run` 会拒脏 conf**（未跟踪文件也算脏），也会拒**整个仓库**的已跟踪改动
   （S5 踩过：改了 `s5_align.py` 没提交，`make run` 直接拒绝）。manifest 与工具都要先 commit。
3. **`started_ns` 是 per-VM 单调钟**：WSL 重启归零，不能跨 run 排序。
4. **`client_lag` 与 `arrival_lag` 不是一回事**（0.02 ms vs 11 ms），并列报。
5. **shell 循环变量会被中间层吃掉**（Git Bash → wsl.exe）；写死路径或把循环写进 `.sh`。
6. **中文输出在 Git Bash 会花屏**：重定向到文件再读。
7. **`timing.pct(values, q)` 的 q 是 0–1 小数**，不是 0–100。
8. **`clear_incidents` 必须两步删**（`merged_into` 自引用 + RESTRICT）；
   **清告警之前必须先 `clear_diagnoses`**（diagnoses → incidents 也是 RESTRICT）。
9. **验收失败先怀疑验收工具**（S4 的 G1-1 假失败、S5 的负向测试假阳性都是工具问题）。
10. **`git add` 要覆盖全部改动文件**：S5 的 `d0c0d25` 漏了 `attrib.py`，
    工作树能跑、提交出来 AttributeError，`make test` 因为跑工作树而发现不了。
    **补救办法**：`git worktree add --detach /tmp/x HEAD` 后在里面跑自检，证明"提交即自洽"。
11. **改 `PLAN.md` 的表格行必须用整行做 `old_string`**：S5 坏了两次
    （一次吞掉上一行、一次把四个单元格换成一格）。改完立刻 `grep` 行数与相邻行。
12. **别用 sleep 轮询代替事件**（B.14）；**别在 `src/p1/` 里读 ground truth**（B.12）。
13. **`/admin/limit` 一次只能改一个键**（S5 加的约束）：两条一起改，事后没人说得清这个窗是谁造成的。

## 10. 环境与命令

```bash
# 分支：从 main 切 s6（main 当前 de5bbe0，tag g5 → b6bffab）
git checkout main && git checkout -b s6

# Python：WSL 内 ~/.venvs/p1；所有脚本都要 PYTHONPATH=src
# 观测库：artifacts/obs/p1.db；服务日志：artifacts/logs/runs/<run_id>.service.log

make test
make run MANIFEST=conf/runs/x.yaml
make accept RUN_ID=x
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s4_diagnose.py --run-id x --write
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s5_attribute.py --run-id x --write
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s5_score.py --set formal
```

## 11. 完成 S6 的判定

- `actions` 有行，且每个 action_id 的 seq 从 0 连续递增到最终状态（账本可追）；
  每个 `approved` 行带 `human:*` 的 actor；每个 `executed` 行带目标配置版本与观察窗；
  每个 `undone` 行指回被撤销的动作；
- **至少一条完整链**：处置前 P95 → 处置后 P95（同一 run、同一 prompt_class、同口径），
  差值方向与提案的"预期收益"一致，且**用同一处置再跑一次结论不变**（G6 的"可复现"）；
- **撤销后指标可回**：撤销后的两个整窗 P95 与处置前窗口相差 ≤ 预注册容差，
  且撤销后**不再新发告警事件**；
- `primary_cause` 为 NULL 的诊断**一律没生成提案**（3 条 NULL 是现成的测试素材）；
- `make test` + `make accept`（新 run）+ 边界校验全绿，再谈 G6 过不过。

---

## 附：给新会话的启动指令

把下面这段整段贴进新会话：

```
你是本项目的开发智能体，接手 S6（处置与撤销）。

开发前先在 git 中从 main 新建 s6 分支。

先按顺序读这五份，不要跳读：
1. PLAN.md —— 重点 §4 G6、§5 S6 清单、§6 run 命名、§7 指标口径
2. AGENT.md —— 规则优先于计划；B.15 变更即事务、C 节红线（未经人工 approve 执行=作废）
3. docs/handoff/S6-handoff.md —— 本次交接单，含必须拍板的事、S5 弱点如何传染、13 条陷阱
4. docs/reports/S5-stage-report.md —— S5 做到哪、§8 是 known_gaps（尤其 52.4% 的 run 间方差）
5. src/p1/observe/schema.sql 的 actions 段 —— 账本的 schema 已经把语义定死了

读完立刻跑这三条，确认环境可接手（约 4 分钟，不占 GPU）：
cd /mnt/d/AIOps
make test
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py
make accept RUN_ID=c-burst-s101
预期：172 / 75 / G1 PASS(10/10)。任何一条不过，先停下报我。

不许重开的约束：
- ADR 0001~0006 已定（D-1~D-34），改要先改文档
- conf/slo_v3.yaml 三条阈值不动；conf/s5.yaml 的词表与权重不动
  （尤其不许顺手修 config_lowered_recent 的 15 s 回看窗——要改就开 s5_v2，两版并列报）
- 指标公式只存在 src/p1/metrics/timing.py，SQL 里不许写派生列
- 派发是"自由槽位"，barrier 是 pause_generation(keep)；gather 已被证伪
- actions 是只追加账本，DELETE/UPDATE 已被触发器挡住
- src/p1/diag 与 src/p1/agent 里不许出现 root_cause / label / is_holdout 字段名
- 只有 eval/ 下程序能读 eval/ground_truth/
- 从 main 切 s6 干活，未过 G6 不许落 main
- 一个 run_id 只能跑一次，改参数=新 run_id
- 每完成一步先报验收结果，我确认后再继续

开工前必须问我四件事（交接单 §5）：
处置实验用"一个 run 内四段"还是 6 组 before/after、"同批请求"怎么定义、
undo 的验证容差取多少、isolate_long 是三类都做还是两类+记 gap。

背景（决定了第一步该做什么）：actions 表 0 行但 schema 已把账本语义定死
（approved 必须有 actor、executed 必须有 target_config_version、undone 必须指回原动作）；
diagnoses 有 30 行（27 有首选根因、3 个 NULL）；src/p1/agent/ 不存在；
/admin/limit 已支持 max_num_seqs 与 token_budget 且默认 403。
S6 是从零建"提案—审核—执行—观察—撤销"这一层，不是改诊断。
```
