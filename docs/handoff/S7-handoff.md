# S7 交接单 — 从 S6（未过门禁）交接到下一轮

> 面向"另一个会话、零上下文"。读这份 + `PLAN.md` + `AGENT.md` + `docs/reports/S6-stage-report.md` 即可开工。
> 写于 2026-12-10。**`s6` 已 ff-only 合入 main（代码合入点 `07ca138`，其后 `bfc6eb1` 只补文档），但故意没有打 `g6` tag。**

---

## 0. 一句话现状

S6 把"提案 → 人工闸门 → 执行 → 观察 → 撤销"整条链建起来了，三类动作**全部实现**，
账本 **80 行**（proposed 21 / approved 20 / executed 19 / observed 13 / undone 7）、有一条完整链（`a-conc-s103|apply`）。但 **G6 没过**，三条理由都写得住：

1. **可复现性按预注册判据 FAIL**：处置降幅 −55.3% vs −80.2%，差 24.9 个百分点 > 20；
2. **arrival 的撤销判据结构性失效**：29.8% / 36.8% > 25%，因为增长型故障的故障段不是稳态；
3. **`isolate_long` 净效果为负**：它把短请求的 prefill 修好了（393→255），却把排队推高（445→1919）。

**最有价值的一条结论**（下一轮要基于它）：

> `f-len` 尾效应的主因不是"批内混装"，而是**槽位等待**。
> 隔离掉混装之后混装批次 16→8、短 prefill 好转，但短请求排队反而更差 ——
> 因为 `_collect` 等槽时 `await _slot_free.wait()` 把整个循环占住，另一侧被饿死。

## 1. 接手先跑（约 4 分钟，不占 GPU）

```bash
cd /mnt/d/AIOps
make test                                                      # 225 项
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py   # 83 项
make accept RUN_ID=a-conc-s103                                 # G1 PASS(10/10)
```

预期 **225 / 83 / 10-10**。任何一条不过，先停下报我。

看一眼处置账本（了解 S6 交付物长什么样）：
```bash
PYTHONPATH=src ~/.venvs/p1/bin/python -c "
from p1.observe import db as obsdb
with obsdb.ObsDB() as s:
    for r in s.conn.execute(\"SELECT action_id, seq, status, actor FROM actions WHERE action_id LIKE 'a-conc-s103%' ORDER BY action_id, seq\"):
        print(tuple(r))
"
```

## 2. 不许重开的决定

| 来源 | 内容 |
|---|---|
| ADR 0001~0006 | D-1~D-34（环境、容量、时钟、token 预算、稳态窗、混叠口径） |
| **ADR 0007** | D-35~D-39：四段结构 111 s、同批口径转义、撤销容差 25%、闸门做成前置条件、`resize_capacity` 必须换基座 |
| `conf/s6.yaml` | S6 预注册（时段/判据/三类动作/账本语义）。**不原地改**（B.10）——要改就开 `s6_v2.yaml` + `s7-*` 规则，两版并列报 |
| `conf/slo_v3.yaml` | 三条阈值不动 |
| `actions` 账本 | 只追加；`approved` 必须 `human:*`；`executed` 必须带目标版本与观察窗；`undone` 必须指回撤销它的动作 |
| 闸门 | 开跑前 `check_actions_approved` + 执行前 `gate.require_approved`，**两道**。绕过它 = C 红线作废 |

## 3. 未解决清单（按优先级）

### P0 · 判据修复（不修就没法裁门禁）
1. **`judgement.undo.second`（"撤销后不再新发 incident"）与 D-37 自相矛盾**：
   撤销 = 回到故障态，告警本来就该回来。实测就是 w01 报 → 处置段静默 → w05 又报。
2. **"相对故障段"的判据对增长型故障失效**：故障段是"从 onset 起累积 30 s"的值，不是稳态。
   建议改口径：撤销段与**基线**比（"是否回到故障活性"），或对增长型故障改用"P95 远高于基线 + 告警重现"。
3. **可复现性判据（±20 个百分点）本身要改**：处置后的**绝对** P95 在四条 run 里落在
   227.8–232.4（极差 2%），而一切"相对故障段"的量都不可复现。判据应写成绝对值或"相对基线"。

### P1 · `isolate_long` 的正确形态
- 已定位：**等槽阻塞**（`_collect` 里 `while free_slots() < need: await _slot_free.wait()` 占住整个循环）。
- 两个方向：
  (a) 等槽时按当前空槽截断本批、余下退回 `pending`（改动小，仍单循环）；
  (b) 换动作语义：**给短请求预留槽位/容量分区**（不是换队列）——按§0 的结论，这才是对症的。
- 无论哪条，**先在 `s2_verify_batcher` 加"一侧等槽时另一侧仍能发车"的用例**，再跑边界校验。

### P2 · 数据缺口
4. `a-arrival` 只有两条 pilot，没有正式组（撤销门槛未过）；
5. `a-len` 没有任何正式数据；
6. `a-conc` 第二 seed 用的是 s103（s102 死于实现缺陷、零数据），偏离预注册 `s{101,102}`；
7. 账本里 `failed` / `rejected` / `expired` / `noop` **一次都没产生过**。

## 4. 已测常数（别重测）

| 量 | 值 |
|---|---|
| 处置后绝对 P95（四条 run） | **227.8 / 232.4 / 230.6 / 231.2**（极差 2%） |
| conc 类故障段（两条） | 509.5 / 1171.4（同配置不同 seed 差 2.3 倍） |
| arrival 基座要求 | 10 槽跑 2.67 rps 时 w0 P95 已 **638 ms**（门槛 300）→ 基座必须 1.7 rps |
| `f-len` 拆解（a-len-p3） | 短：queue 445→**1919**、prefill 393→**255**；长：queue 3337 |
| 混装批次 | `f-len-s101` 16 → `a-len-p3` 8（隔离减半，未清零） |
| 处置组 run 耗时 | 约 3.5 min/组（111 s + 23 s 启动 + warmup） |

## 5. 开工前必须拍的事

| # | 问题 | 建议起点 |
|---|---|---|
| 1 | **先出 `s6_v2` 修判据，还是先裁 G6？** | 建议先 `s6_v2`：判据不修，"可复现 FAIL"这句话就没法消解，S7 的 holdout 会继承同一个缺陷 |
| 2 | **`isolate_long` 走 (a) 截断 还是 (b) 槽位分区？** | 建议 (b)：§0 的结论指向"槽位"而不是"队列"；(a) 只是修 bug，(b) 才是对症 |
| 3 | **可复现性判据改成什么？** | 建议：处置后绝对 P95 与基线的差 ≤ 5%，或"回到基线的 ±5%"；百分比版列为附录 |

## 6. 陷阱清单（S2~S6 攒的，S6 新增三条）

1. `make accept` 默认验最新 run：**一律显式 `RUN_ID=`**。
2. `make run` 拒脏 `conf/`，也拒**整个仓库**的已跟踪改动；工具改了要先 commit。
3. `started_ns` 是 per-VM 单调钟，WSL 重启归零，不能跨 run 排序。
4. `client_lag` 与 `arrival_lag` 不是一回事（0.02 ms vs 11 ms），并列报。
5. shell 循环变量会被中间层吃掉（Git Bash → wsl.exe）：写死或放进 `.sh`。
6. 中文输出在 Git Bash 会花屏：重定向到文件再读。
7. `timing.pct(values, q)` 的 q 是 0–1。
8. 清告警前必须先 `clear_diagnoses`（RESTRICT）。
9. **验收失败先怀疑验收工具**（S4/S5/S6 各有一次是测试预期写错，不是代码错）。
10. `git add` 要覆盖全部改动文件；补救办法是 `git worktree add --detach /tmp/x HEAD` 后在里面跑自检。
11. **改 `PLAN.md` 表格行必须整行替换，且要"追加"不是"覆盖"** —— 这一条 S6 又踩了 **3 次**
    （都是把上一行覆盖掉）。改完立刻 `grep -c` 该阶段的行数。
12. **账本与数据的时间边界**（S6 最贵的一课）：`requests` 要等 run 结束才批量落库，
    所以"观察窗在 run 中途闭合"只能拿到空数据；用内存记录又会漏掉在飞的最慢请求、
    把 after 段算好（方向恰好支持"处置有效"）。**正确做法：81 s 真撤销，run 结束、数据落库后再补账本**
    （`observed → undone → observed`）。
13. 服务端**没有** `prompt_class`：请求体只带 prompt / max_tokens / request_id，
    类别是客户端概念。要用长度分档就得服务端按 tokenize 后实测 token 数判（阈值 600）。
14. `_collect` 的 `await _slot_free.wait()` 会占住整个循环；单循环设计下，
    一侧等槽会饿死另一侧（`isolate_long` 第一版就死在这里）。

## 7. 环境与命令

```bash
# 分支：从 main（bfc6eb1，无 g6 tag；tag 只到 g5）切 s6v2 或 s7
git checkout main && git checkout -b s6v2
# Python：WSL 内 ~/.venvs/p1；脚本都要 PYTHONPATH=src
# 观测库：artifacts/obs/p1.db（不在 git 里，评估必须在本地跑）

make test
make run MANIFEST=conf/runs/x.yaml
make accept RUN_ID=x
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_propose.py --sweep
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_propose.py "<incident_id> <action_type> [k=v]" --action-id 'x|apply' --write
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_act.py approve --action-id 'x|apply' --actor human:<名字>
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_act.py observe --action-id 'x|apply' --run-id x
```

## 8. 附：给新会话的启动指令（整段贴进去）

```
你是本项目的开发智能体。接手一个**未过门禁**的阶段：S6（处置与撤销）已合入 main
（代码 07ca138 / 文档 bfc6eb1，tag 只到 g5），但**故意没有打 g6 tag**，因为 G6 没过。

先按顺序读这六份，不要跳读：
1. PLAN.md —— 重点 §4 G6、§5 S6 清单（含两次小结）、§7 口径、§9 日志最后三行
2. AGENT.md —— 规则优先于计划；B.15 变更即事务；C 红线（未人工 approve 执行=作废）
3. docs/handoff/S7-handoff.md —— 本交接单（未解决清单、三件必须拍板、14 条陷阱）
4. docs/reports/S6-stage-report.md —— S6 到底做到哪；§5.2/§5.4 是两条最值钱的结论
5. conf/s6.yaml + docs/adr/0007 —— 预注册与 D-35~D-39
6. src/p1/service/batcher.py 的 _pick_source / _collect —— 隔离与等槽阻塞就在这

读完立刻跑三条确认环境（约 4 分钟，不占 GPU）：
cd /mnt/d/AIOps
make test
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py
make accept RUN_ID=a-conc-s103
预期 225 / 83 / 10-10。任何一条不过，先停下报我。

不许重开的约束：
- ADR 0001~0007 已定（D-1~D-39）；conf/s6.yaml、conf/slo_v3.yaml 不原地改，
  要改就开 s6_v2.yaml + 两版并列报
- actions 是只追加账本；approved 必须 human:*；绕过闸门 = 实验作废
- 指标公式只存在 src/p1/metrics/timing.py
- src/p1/diag 与 src/p1/agent 里不许出现真值字段名；只有 eval/ 能读 eval/ground_truth/
- 从 main 切分支干活；未过门禁不许打 tag
- 一个 run_id 只能跑一次

开工前必须问我三件事（交接单 §5）：
先出 s6_v2 修判据还是先裁 G6、isolate_long 走"等槽截断"还是"槽位分区"、
可复现性判据改成绝对值还是相对基线。

背景（决定了第一步该做什么）：
G6 不过的三条理由是——可复现性 24.9pp > 20、arrival 撤销回归 29.8%/36.8% > 25%、
isolate_long 净效果为负（短 prefill 393→255 修好了，但排队 445→1919 崩了，
根因是 _collect 等槽时占住整个循环）。处置后**绝对** P95 在四条 run 里是 227.8–232.4，
极差只有 2% —— 这是目前唯一站得住的"可复现"证据。
```

---

## 9. 一句话交接

**"链路是通的，账本是干净的，判据是坏的，隔离是对的但实现方式错。"**
下一轮先修判据（`s6_v2`），再决定 `isolate_long` 是截断还是改槽位分区，然后才谈 S7 的 holdout。
