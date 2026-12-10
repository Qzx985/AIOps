# S7 交接单 — 从 S6（未过门禁）交接到下一轮

> 面向"另一个会话、零上下文"。读这份 + `PLAN.md` + `AGENT.md` + `docs/reports/S6-stage-report.md` 即可开工。
> 写于 2026-12-10。**`s6` 已 ff-only 合入 main（代码合入点 `07ca138`，其后 `bfc6eb1` 只补文档），但故意没有打 `g6` tag。**

---

## 0. 一句话现状

S6 把"提案 → 人工闸门 → 执行 → 观察 → 撤销"整条链建起来了，三类动作**全部实现**，
账本 **80 行**（proposed 21 / approved 20 / executed 19 / observed 13 / undone 7）、有一条完整链（`a-conc-s103|apply`）。但 **G6 没过**，三条理由都写得住（**正式裁决见 `docs/reports/S6-gate-verdict.md`**）：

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
> **2026-12-10 已处理，见 `conf/s6_v2.yaml` + `docs/adr/0008`（D-40~D-42）。**
> 三条全部落地，且 **v1 一字未改**；v2 只对新数据生效，不给 S6 已跑的 4 组翻案（C 红线）。
> 复判工具 `scripts/s6_rejudge.py` 只读、永不 `--write`。
> 下面保留原文作对照。

1. ~~**`judgement.undo.second`（"撤销后不再新发 incident"）与 D-37 自相矛盾**~~ →
   **v2 删除该条，改为「undo 段越线窗 ≥ 1」**（重现才是撤销生效的证据）。
2. ~~**"相对故障段"的判据对增长型故障失效**~~ →
   **v2 撤销判据改为 `p95(undo) ≥ 1.5 × p95(baseline)` 且 undo 段越线窗 ≥1**。
   实测 undo/base = 2.86 / 5.41 / 4.59 / 3.27（全部同向），而相对 fault 是 24.9/3.5/29.8/36.8（2/4 越线）。
3. ~~**可复现性判据（±20 个百分点）本身要改**~~ →
   **v2 改成「两 seed 各自过判据 + after 绝对 P95 相对差 ≤ 10%」**（conc 实测 2.0%）。
   相对 fault 的百分比降为附录，不参与判定。

### P1 · `isolate_long` 的正确形态
> **2026-12-10 已拍板并实现：(a) 等槽截断**，不是槽位分区（理由：`a-len-p4` 已等价做过软性分区，
> 短排队 1919→1801、长排队 3337→6457，数据反对先做分区）。
> 实现要点：**只在「空槽 > 0 且另一侧有活」时截断**，否则原样等；隔离关闭时行为逐字不变。
> 用例 `s2_verify_batcher.py::t_isolate_slot_starvation`（10 项，含"不丢请求"与"隔离关闭不截断"）。
> **仍未验证的是效果**：GPU 上一组 a-len 才能回答"短排队拉回来了没有"。

- 已定位：**等槽阻塞**（`_collect` 里 `while free_slots() < need: await _slot_free.wait()` 占住整个循环）。
- 两个方向：
  (a) 等槽时按当前空槽截断本批、余下退回 `pending`（改动小，仍单循环）；← **采用**
  (b) 换动作语义：**给短请求预留槽位/容量分区**（不是换队列）——按§0 的结论，这才是对症的。← **后置为加固**
- 无论哪条，**先在 `s2_verify_batcher` 加"一侧等槽时另一侧仍能发车"的用例**，再跑边界校验。← **已加（10 项）**

### P2 · 数据缺口
4. `a-arrival` 只有两条 pilot，没有正式组（撤销门槛未过）；
5. `a-len` 没有任何正式数据；
6. `a-conc` 第二 seed 用的是 s103（s102 死于实现缺陷、零数据），偏离预注册 `s{101,102}`；
7. 账本里 `failed` / `rejected` / `expired` / `noop` **一次都没产生过**。
8. ~~五个处置 run 的 `incidents` 表是空的（从没跑过 diagnose）~~ →
   **2026-12-10 已补跑 `s4_diagnose --write`**（p17/p32/p3/p4；离线确定性派生，requests 等一字未动）。
   同时发现并修复一个判据漏洞：**事件要数「越线窗」不能数「事件头」**——
   S4 的合并会把相邻窗并进同一条链，`a-len-p3` 处置段 2201/1349 ms 却"头数 0"，方向恰好支持「处置有效」。
9. ~~**同 run 内相邻窗的抖动仍未实测**：v1 的 15% 效果门槛是推的、不是量的。~~ →
   **2026-12-10 已量**：处置段（系统修好的状态）相邻窗抖动 **2.2%~8.2%**，故障段 **47%~89%**
   （同一 run 两个相邻 15 s 窗就能差一倍）。据此把效果容差 10%→**15%**（= 噪声 ×1.8），
   并把撤销的评估窗从 w5+w6 收窄到 **w6**（w5 是过渡窗：`a-conc-s101` w5=228=1.00×基线、
   w6=675=2.95×，池化等于用"撤销还没发作"的窗证明"撤销生效"）。详见 ADR 0008 §7。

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

> **2026-12-10 三件都已拍板**：①先出 `s6_v2` 修判据（G6 按 v1 冻结为「不通过」）；
> ②`isolate_long` 走 **(a) 等槽截断**；③可复现性改 **相对基线**。落地见 ADR 0008。
> 下表保留为决策前的选项记录。

| # | 问题 | 结论 |
|---|---|---|
| 1 | **先出 `s6_v2` 修判据，还是先裁 G6？** | **先 s6_v2**（已做）。注意这是两件事：判据修了 ≠ G6 变通过——已跑数据只能按 v1 判 |
| 2 | **`isolate_long` 走 (a) 截断 还是 (b) 槽位分区？** | **(a)**（已做）。理由：`a-len-p4` 已等价做过软性分区并用数据否掉了它 |
| 3 | **可复现性判据改成什么？** | **相对基线**（已做）：`\|after−base\|/base ≤ 10%`，撤销用 `≥1.5×base + 越线窗≥1`；百分比版降为附录 |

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

---

## 10. 2026-12-10 接手记录（判据 v2 + 等槽修复，分支 `s6v2`）

**已做**（全部在 `s6v2` 分支，未合 main、未打 tag）：

| 项 | 结果 |
|---|---|
| 接手复验 | `make test` 225/225、组批器 83/83、`make accept a-conc-s103` 10/10 **全过** |
| 独立复核四段 p95 | 227.8 / 232.4 / 230.6 / 231.2，与报告**逐位吻合**（走 `execute.segment_p95 → timing.pct`） |
| 账本复核 | **80 行**（21/20/19/13/7），PLAN 头部原写 60 行是旧数，已改 |
| 判据 v2 | `conf/s6_v2.yaml` + `agent/judge.py`（纯函数）+ `_observe_v2` + 36 项自检 + `s6_rejudge.py`（只读） |
| 等槽阻塞 | 按 (a) 修，只在「空槽>0 且另一侧有活」时截断；隔离关闭行为逐字不变；组批器 83→**93** |
| 补落库诊断 | p17/p32/p3/p4 五个 run 补跑 `s4_diagnose --write`（空表 ≠ 没告警） |
| 回归 | `make test` **261**、组批器 **93**、`s2_check_boundary a-conc-s103` PASS、accept 10/10 |

**新踩出来的坑（已进自检，别再踩）**：

15. **事件判据要数「越线窗」，不能数「事件头」。** S4 的事件合并按 `event_key` 把相邻窗并成一条链，
    于是"一直在越线"可以表现为"事件头 = 0"：`a-len-p3` 处置段 2201/1349 ms，头数是 0。
    这个偏差**恰好指向「处置有效」**，和 §6 陷阱 12 是同一类错（会安静地支持你的结论）。
16. **空 incidents 表不等于没告警，等于没判过。** `a-arrival-*`/`a-len-*` 五个 run 从没跑过 diagnose，
    v1 的第二条撤销判据在它们上面不是"没成立"而是"没法判"。v2 把"必须先诊断"写成前置，
    缺数据记 `not_measured`，**不许坍缩成 FAIL**。
17. **无条件截断会把 `batch_target` 废掉。** 空槽 1 个就发 1 条，`batch_target=8` 永远走不到，
    批大小退回 S2 的 1.03。所以截断必须带"另一侧有活"这个条件——它同时保证了隔离关闭时零回归。

**还没做（下一步）**：

- **G6 裁决书**：按 v1 判据冻结「不通过」三条理由。判据修了不等于 G6 变通过。
- **a-len 正式组**（`a-len-s101/s102`）：要 GPU，且要先裁 G6；跑之前顺手量"同 run 相邻窗抖动"（P2-9）。
- **S7 holdout**：用 v2 判据；这是 v2 的第一个独立检验（现有 4 个点是在看过之后写的，不算验证）。

### 10.1 同日修订：判据补厚（发生在**首个新 run 之前**）

写完之后量了噪声底（P2-9，欠了 ADR 0007 §7.1 的账），发现初稿的两处口径都太薄，同日改掉：

| 项 | 初稿 | 修订 | 依据 |
|---|---|---|---|
| 效果容差 | 10% | **15%** | 处置段相邻窗抖动实测 2.2%~8.2%，10% 只高 1.2×；15% = 噪声 ×1.8 |
| 撤销评估窗 | w5+w6 池化 | **只看 w6** | w5 是过渡窗：s101 的 w5=228（1.00×）vs w6=675（2.95×） |

检验：**4 组正结果仍 pass、a-len 两组仍卡效果、v1 数字逐位不变**
（55.3/80.2/69.4/52.7、24.9/3.5/29.8/36.8）——结论一字未变，说明是修抗噪性不是拟合。

同一轮自检还抓到一个真缺陷：`eval_windows: []` 原本会**静默退回整段**（`if not w` 一把抓），
把"配置写错了"变成"照常生效"。已改成区分"没配"(None) 与"配了空"(报错)。

> 一个必须记住的坑：v2 的 15% 和 v1 的 `effect_min_pct: 15` **不是同一个量**
> （v1 是相对 fault 的降幅，v2 是相对 baseline 的偏移）。数字撞车是巧合，别顺手合并。

### 10.2 a-len-p5：等槽截断的第一组数据（2026-12-10 晚）

跑了一组 `a-len-p5-s101`（与 p3 只差代码；approve 由 `human:Qzx985` 敲）。300/300 success。

**按跑前写死的三条判据**：

| # | 判据 | 实测 | 结论 |
|---|---|---|---|
| ① | 短排队 ≤960（目标 ≤445） | **1958**（p3 是 1918） | **FAIL** |
| ② | 短 prefill ≤300 | **258**（p3 是 255） | PASS |
| ③ | 混装批次（w3-4）≤8 | **0**（p3 也是 0） | PASS |

判据①FAIL 是确定的（1958 远高于 960）。但**"截断有没有改善排队"测不出来**：
1958 vs 1918 只差 2%，而处置段相邻窗的抖动就有 2.2%~8.2% —— **2% 在噪声里**。
单 seed 单 run，"改善/没改善"都只是单点，必须补第二个 seed。

**三个仪表/接线缺陷（两个已修，一个是流程缺口）**：

1. **截断痕迹没落库**（已修）：标记只进了 `BatchMeta.timing`，而 `batches` 表没有 timing 列
   → 跑完查不到"截断到底触发过没有"。按 B.14「抓不到的等于没发生」，p5 的处置落地
   **无法证明**。已改成写进 `batches.notes`。
2. **`summary.json` 的 `service.batch_target` 记成 1**（已修）：run.py 取的是自己从配置文件
   读的 `cfg`（没经过 overrides），服务实际吃的是 manifest 的 8（服务日志
   `[startup] batcher ready ... batch_target=8` 才是原始记录）。**34 个 run 的 summary 全记错了。**
   已改成取 `/info` 自报的生效值。历史 summary **不改写**，此处仅作更正记录。
   > 这条一度让我误判"修复根本没走到"。教训：**先看原始记录（服务日志），再看派生件（summary）。**
3. **`run.py` 先 observe 后 diagnose**（未修，流程缺口）：v2 的事件判据依赖 incidents，
   而 incidents 要等 run 结束后跑 `s4_diagnose` 才有 → **任何新 run 的 observed 行必然
   `not_measured`**（p5 两行都是）。p5 的 v2 结论只能靠 `s6_rejudge` 只读复判补出来
   （fail：效果 fail / 撤销 pass）。下一轮要把诊断挪到 observe 之前。

**一个可能被推翻的结论**（S6 报告 §5.4 的主线）：

报告说"隔离把短 prefill 从 393 修到 255（生效），却把短排队从 445 推到 1919（反噬）"。
但那是**同一 run 的故障段→处置段**，而积压本来就会随时段自然增长：
无隔离的 `f-len-s101` 在同一对窗口上是 **151 → 2475（16×）**，p3 是 445 → 1919（4.3×）。
按 w3-4 直接比：**f-len 2475 vs p3 1918 —— 隔离把短排队降了 23%**，方向与报告相反。

两种读法各自只有一个 run 支撑，所以正确动作不是改结论，是**把结论降级为「未定」**。
要分开"隔离的效果"与"积压的自然增长"，得有一组同 seed 同时段的无隔离对照。
**在此之前，"尾效应主因是槽位等待"不该再被当结论用。**

**批大小（这条不受上面影响）**：w3-4 平均批 1.70（无隔离）/ 1.55（p3）/ 1.21（p4）/ 1.25（p5），
**单发批次占 70%~86%**。`max_wait=50 ms` 在 2.67 rps 下只能攒到 1–2 条 ——
批大小主要由"到达率 × max_wait"决定，不是由 `batch_target=8` 决定。
