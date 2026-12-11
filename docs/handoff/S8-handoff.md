# S8 交接单 — 报告与仓库（零上下文可读）

- 日期：2026-12-11
- 干活分支：从 `main` 切（`git checkout -b s8`），**不要动 `freeze`**
- 状态：S0–S7 全部结束。**G6 ❌ 不通过；G7 流程达成但 holdout 分数 FAIL；无 `g6`/`g7` tag**

---

## 0. 一句话交接

**链路是通的（125 行账本、30 条人工批准）、判据是修过两轮的、holdout 是跑过的，
但 G6 与 G7 的分数都没过。S8 的任务不是把它们救回来，是把它们讲清楚。**

---

## 1. 硬状态（都可以现场核验）

```
main = a39c193（S7 收尾提交）
tag  = g0 g1 g2 g3 g4 g5 + freeze(795faf2)     ← 无 g6、无 g7
验收 = make test 288/288 ｜ 组批器 93/93 ｜ make accept a-conc-s103 10/10 ｜ s2_check_boundary PASS
账本 = actions 125 行（proposed 31 / approved 30 / executed 29 / observed 23 / undone 12）
       runs 77 个（a-* 12 个处置组，h-* 4 个 holdout）
       incidents 181 ｜ diagnoses 30
results/ 80 个目录 ｜ docs/reports 10 份 ｜ docs/adr 0001–0008
```

30 条 `approved` **全部是 `human:Qzx985`**——其中 24 条是在本会话中真实敲下的
（S6 的 20 条是 agent 代记的，已列为已知缺口）。

**冻结纪律**：`git diff --stat freeze..HEAD` 应当只有文档与 `results/`。
跑 holdout 用的就是 `freeze` 那份代码，S8 不许改判据、不许重跑 901。

---

## 2. 必读（按这个顺序，别跳）

1. `PLAN.md` §4 门禁表 + §9 进度日志（20 行，从后往前读）
2. `docs/reports/S7-holdout-report.md` —— **§0 门禁定性**尤其重要，它定义了交付里该怎么写
3. `docs/reports/S6-gate-verdict.md` —— G6 为什么挂，已签
4. `docs/reports/S6-v2-stage-report.md` —— **§5 结论降级表**：哪两条结论作废了
5. `docs/handoff/S7-holdout-plan.md` §5（不许做的事）
6. `AGENT.md` —— B 段红线（B.10 预注册、B.12 ground truth、B.14 抓不到的等于没发生、B.15 账本只追加）

---

## 3. S8 要交付什么

`PLAN.md` §5 S8 七项，逐条对应 `G8`："别人按 README 一条命令能跑"。

| # | 交付物 | 现状 |
|---|---|---|
| 1 | README（环境、启动、注入、回放、评测、清理） | 无 |
| 2 | **逐事件结果表** | 无（数据在 `incidents` 181 行里） |
| 3 | **完整调查记录**（原始输入/查询/证据/操作/最终状态） | 数据在 `actions` 125 行里，无导出 |
| 4 | 图表终稿 | 无（`artifacts/mem/*.csv`、`gpu_timeline` 有原始数据） |
| 5 | 开发数据 vs holdout 划分说明 | 有素材（seed 901 / 101–104 的用法），无成文 |
| 6 | 各程序可读字段说明（注入/诊断/评测） | 无 |
| 7 | 依赖与数据许可 | 无 |

**另外两件必须做、但不在清单里**：

- **`make report` 与 `make inject`、`make diag` 仍是 `exit 1`**（`Makefile`）。G8 要求
  "一条命令能跑"，至少要决定这三个是补实现还是从 README 里明确划掉。
- **总报告**：把 G6 与 G7 放在一起解释，而不是藏起来。

---

## 4. 三件绝不砍（PLAN 明写）

1. **holdout 组**
2. **误诊案例**（S5 已有真实误诊，别丢）
3. **逐事件结果表**

---

## 5. 已知缺口（写报告时必须原样写进去，不许抹平）

1. **G6 不通过**：判据一（可复现）败在分母不稳，判据二（撤销）败在判据与 D-37 自相矛盾。
2. **G7 holdout 分数 FAIL**：2/4。`h-arrival` effect 偏 24.8% > 15%；`h-len` 偏 199.5%。
   `h-conc` 与 `h-normal` 通过（后者是全项目第一次验证"规则不误报"）。
3. **两条结论已作废**：S6 报告「隔离把短排队 445→1919（反噬）」、以及「等槽截断无效」。
   推它们的是 a-len 类 **run 间方差 2.1×**（同配置只换 seed：1026 / 2217 / 2141）。
4. **`a-len` 没有可用的正式结论**：隔离可复现地修好了 prefill（249/255/258），
   但排队效应在分辨率下测不出来。判据"after 回到基线 ±15%"对 len 可能天生不可达
   （四次跑最好 675.9，仍 3× 基线）。
5. **error_rate 维度是空的**：所有 run 0 失败，"处置避免了丢弃"永远无法证明。
6. **可复现性只在 conc 类成立**（101/103，after 相对差 2.0%）。
7. **34 个历史 run 的 `summary.service.batch_target` 记成 1（实跑 8）**：代码已修，历史未改写。
8. **S6 的 20 条 approve 是 agent 代记的**（known_gap 第一号）；S7 起 6 条是本人敲的。

---

## 6. 红线（S8 不许做）

- **不许改 `conf/s6_v2.yaml` 的任何阈值**，也不许"为了报告好看"重跑 holdout。
- **不许把 `not_measured` 写成 `fail`，也不许把 FAIL 写成"未达预期"**。
- **不许改写 `freeze` 之前的提交或 `results/` 里的数字**。发现错了就开新文件写更正。
- **不许只报通过的 run**。2/4 的分母必须出现在正文，不能进脚注。
- 打 tag：`g8` 只在 README 真能一条命令跑通时才打；`g6`/`g7` **永远不打**。

---

## 7. 建议顺序

1. **总报告骨架**（决定其余章节怎么写）：结论先行 → 三行门禁现状 → 证据如何追溯
2. **逐事件表 + 调查记录导出**（写个小脚本从 `incidents`/`actions` 出表，放进 `eval/` 或 `scripts/`）
3. **开发/holdout 划分说明**（素材现成，1 小时）
4. **图表**（4–6 张：转折点曲线、P95 分布、批大小、方差对照）
5. **README**（最后写——它要引用前面定下的命令与结论）
6. **G8 自检**：在一台干净机器/新用户下按 README 走一遍

---

## 8. 坑（S7 新增，接在前面那 17 条后面）

15. **事件判据要数「越线窗」，不能数「事件头」**——S4 的合并会把相邻窗并进同一条链，
    `a-len-p3` 处置段实测 2201/1349 ms 却"头数 0"，方向恰好支持"处置有效"。
16. **空 `incidents` 表不等于没告警**，等于没判过。处置组现在会在 observe 之前自动诊断。
17. **无条件截断会废掉 `batch_target`**（空槽 1 就发 1 条）；截断必须带"另一侧有活"这个条件。
18. **`observe` 的打印行报的是整体判定，不是被观察那一段**——`h-arrival|undo` 账本里是
    `verdict=fail / undo=pass`，日志显示"判定=不成立"极易误读。**这是 S8 的清理项**，
    改法：打印被观察段的 verdict，整体判定另起一行。
19. **shell 循环变量会被 Git Bash → `wsl.exe` 中间层吃掉**（`for c in ...` 里的 `$c` 变空）。
    多条命令就分别调，别写循环。
20. **用 Edit 只替换日志行行首会把后半截留在新行末尾** —— 改 PLAN 的表格行一律整行替换或脚本追加。

---

## 9. 复现（新会话开局先跑这三条）

```bash
cd /mnt/d/AIOps && git status --short          # 应为空
make test                                      # 288/288
make accept RUN_ID=a-conc-s103                 # 10/10，G1 PASS
make eval                                      # 默认只看 h-，返回 1（holdout 分数 FAIL 是事实）
git diff --stat freeze..HEAD                  # 应只有文档与 results/
```
