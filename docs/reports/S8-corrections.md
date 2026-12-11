# 更正记录（S8）

> 原则：**history 不改写**。`freeze` 之前的提交、`results/` 里的数字、已签的裁决书，一处都不动。
> 发现的错、对不上的数、口径变化，全部记在这里，并在总报告里引用本文件的条号。

---

## C-1　批准条数的分解与交接单对不上（2026-12-11）

**交接单原话**（`docs/handoff/S8-handoff.md` §1）：

> 30 条 `approved` **全部是 `human:Qzx985`**——其中 24 条是在本会话中真实敲下的
>（S6 的 20 条是 agent 代记的，已列为已知缺口）。

**问题**：24 + 20 + 6（§5 缺口 8 说 S7 有 6 条本人敲）= 50 ≠ 30，三处数字凑不到一起。

**现场核验**（只读 `artifacts/obs/p1.db`）：

```
select status,count(*) from actions group by status
  proposed 31 ｜ approved 30 ｜ executed 29 ｜ observed 23 ｜ undone 12   → 125 行，与交接单一致
select actor,count(*) from actions where status='approved' group by actor
  human:Qzx985 30                                                        → 与交接单一致
按 run 前缀分：
  a-*（S6 的 12 组处置 run）24 条
  h-*（S7 的 3 组 holdout）  6 条
```

**正确的说法**：

- **30 条批准 = 24（S6，`a-*` 组，agent 代记）+ 6（S7，`h-*` 组，本人敲）**；
- 交接单里的"20 条"是 S6 阶段报告写作时的快照（当时账本 48 行 / 12 条批准），后续 a-len-p5/p6 等 run 补跑后涨到 24，交接单沿用了旧数；
- "24 条是在本会话中真实敲下的"这一句不成立——**24 恰好是 S6 的条数，而这 24 条正是代记的那批**。两处把同一个 24 读反了。

**影响**：§8 分工与 §7 缺口 8 必须按"24 代记 / 6 本人"写。G6/G7 的裁定不受影响（裁定看的是判据与门禁，不是谁敲的批准）。

**未做**：不改交接单原文（它是 S7 的交付物），只在本文件更正。

---

## C-2　交接单记的 `main` 是旧点（2026-12-11）

- 交接单 §1 写 `main = a39c193（S7 收尾提交）`；
- 实测 `main = bf01ef4`（`docs: S8 交接单 + S7 收尾日志`），`a39c193` 是它的父提交。

**不是错误**：交接单写于 `a39c193` 之后、收尾提交之前，属时间差。S8 从 `bf01ef4` 切 `s8`，`git diff --stat freeze..HEAD` 仍只有文档与 `results/`（16 文件，代码零改动），冻结纪律成立。

---

## C-3　S8 接手时的复验基线（2026-12-11，供后面各节引用）

| 项 | 结果 |
|---|---|
| `git status --short` | 空 |
| `make test` | **288/288**（12 个自检脚本：21+33+18+25+30+23+22+24+24+10+44+14） |
| `make accept RUN_ID=a-conc-s103` | **10/10**，`client_lag` p99 0.044 ms（n=309，max 4.409） |
| `git diff --stat freeze..HEAD` | 16 文件 / +1159 / −8，全部为 `docs/` 与 `results/`，**代码行数为 0** |
| 库计数 | runs 77 ｜ requests 21,430 ｜ batches 13,356 ｜ incidents 181 ｜ diagnoses 30 ｜ actions 125 ｜ config_changes 52 |

> `make test` 的 288 是 12 个脚本的合计，不是单一套件——报告里引用时写"12 个自检脚本合计 288 项"。

---

## C-4　"`freeze..HEAD` 只有文档与 `results/`"这个说法要加限定（2026-12-11）

**交接单原话**（`docs/handoff/S8-handoff.md` §1）：

> **冻结纪律**：`git diff --stat freeze..HEAD` 应当只有文档与 `results/`。

**S8 的实际状态**：整体 diff 是 **30 个文件 / +3603 / −8**，多出两组：

| 多出来的 | 为什么 |
|---|---|
| `scripts/s8_figs.py`、`scripts/s8_export.py` | 报告图表与逐事件表的生成脚本（任务书要求"附逐事件结果表"，手抄不可接受） |
| `Makefile` | 把 `inject / diag / report` 三个 `exit 1` 换成薄封装（G8"一条命令能跑"） |

**正确的判据（S8 起）**：

```
git diff --stat freeze..HEAD -- src conf     # 必须为空 —— 这才是"代码冻结"的硬不变式
```

复验结果：**空**。也就是说 `src/p1/` 与 `conf/` 一行未动，跑 holdout 用的就是 `freeze` 那份代码。
整体 diff 允许出现 `docs/`、`results/`、`scripts/`、`Makefile`——后两者不进实验链路，
它们是"怎么把结果拿出来"，不是"结果是怎么产生的"。

**为什么不改交接单**：它是 S7 的交付物，按"不改历史"的规则只在这里更正。
README、总报告 §6.1、附录 C 已按新口径写。

---

## C-5　`results/` 不是 80 组，是 76 组（2026-12-11）

**错在哪**：C-3 与总报告早期版本写"`results/` 80 组"。这个数来自 `ls results | wc -l`，
而那个目录里除了 run 子目录还有 4 个 S3 阶段的汇总文件（`s3_curves.html`、`s3_g3.json`、
`s3_gpu_align.json`、`s3_table.csv`）。

**正确计数**：

| 量 | 值 | 核对方式 |
|---|---|---|
| `results/` 的 run 子目录 | **76** | `ls -d results/*/ \| wc -l` |
| `runs` 表行数 | **77** | `select count(*) from runs` |
| 差的那 1 个 | `a-conc-s102` | 81 s 时 requests 未落库、run 中断，没有快照（S6 阶段报告 §3 有记录） |

`results/` 根目录下的 4 个文件是 S3 的曲线与对齐产物，不属于任何 run。

已同步修正：总报告抬头与 §0.4、`README.md` 目录说明。
