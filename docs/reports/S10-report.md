# S10 报告 — 新 seed 重 freeze 的尝试：三项仍未补齐

- 日期：2026-12-14
- 分支：`s10`；`freeze2` = 65001b3（v3 pilot）；`freeze3` = bcadc08（v4 终版）
- 判据：`conf/s10.yaml`（v3，已废弃为 pilot）/ `conf/s10_v2.yaml`（v4，本报告用）
- 数据：30 组新 seed（912–922），全部 `finished`；另有 902–905 与 p10–p13 为 pilot
- 结论：**G6 5/9、G7 5/11、对齐 32.9% > 25%；三项均未补齐。**
  这不是再改一个阈值能修的；原因在故障强度与隔离机制本身。

---

## 0. 一句话

按用户拍板的“len 按 prefill 机制判”建了 v3/v4，用 912–922 跑了 30 组。
结果：**conc 2/3 成立，len 的 prefill 3/3 成立但 TTFT 反而更差，arrival 3/3 都回不到基线，对齐 32.9% 未达 25%。**
因此不能写“补齐”，只能写“已定位到四个设计问题，需要先做故障强度 pilot，再 freeze”。

---

## 1. 这一轮做了什么

| 阶段 | 内容 |
|---|---|
| v3 pilot | 902/903 各 3 类 + conc 951/953 + len 951/952；暴露“事件门槛”和“撤销幅度”两处判据结构问题 |
| v4 重 freeze | `conf/s10_v2.yaml`：effect 只看段 p95（单侧不劣于基线）；undo 看配置回退 + ≥0.90×after；类别 ≥2/3 |
| 评估数据 | G6 912/913/914，G7 915/916/917，正常 915/916，对齐 918–922 |
| 运行 | 30 组，`artifacts/logs/s10_eval.log`，全部 OK |
| 评分 | `eval/s10_score.py`（v4）、`eval/s10_align.py`（v4），只看原始 `requests` |

> **运行期接线缺陷**：`execute.observe` 在 `spec_version>=3` 时固定加载 v3，
> 所以 30 组的 `actions.result.spec_version` 都写成 3。已在跑完后修复为按传入版本加载。
> 本报告的 v4 结论由 `eval/s10_score.py` 从原始 requests 现算，不依赖这些 observed 行。

---

## 2. G6：5/9，三类只有 conc 与 len 过

| run | 类 | seed | 处置后 p95 | 效果 | 撤销 | 判定 | 说明 |
|---|---|---|---|---|---|---|---|
| a-conc-s912 | conc | 912 | 230.4 | pass | pass | **pass** | 基线 236.4 |
| a-conc-s913 | conc | 913 | 229.1 | — | — | not_measured | 故障段 250.7 < 350，故障未成立 |
| a-conc-s914 | conc | 914 | 254.3 | pass | pass | **pass** | 基线 239.5 |
| a-arrival-s912 | arrival | 912 | 254.0 | fail (+26.7%) | pass | fail | 基线 200.4 |
| a-arrival-s913 | arrival | 913 | 260.5 | fail (+38.3%) | pass | fail | 基线 188.3 |
| a-arrival-s914 | arrival | 914 | 243.1 | fail (+37.9%) | pass | fail | 基线 176.2 |
| a-len-s912 | len | 912 | prefill 138.7 | pass | pass | **pass** | TTFT 仍高 |
| a-len-s913 | len | 913 | prefill 141.8 | pass | pass | **pass** | TTFT 仍高 |
| a-len-s914 | len | 914 | prefill 143.5 | pass | pass | **pass** | TTFT 仍高 |

**可复现性**：conc 通过 seed 的 after 极差 9.9% ≤15%；len 三个 prefill 全 ≤300；
arrival 0 个 seed 单独通过，所以类别 `not_measured`。

**G6 判定：NOT_MEASURED**（不是 PASS，也不是 FAIL——arrival 有 3 个 fail，conc 有 1 个 no_fault）。

---

## 3. G7：5/11，len 只有 1/3

| run | 类 | seed | 处置后 | 效果 | 撤销 | 判定 | 说明 |
|---|---|---|---|---|---|---|---|
| h-conc-s915 | conc | 915 | 239.8 | pass | pass | **pass** | 基线 265.3（−10.6%） |
| h-conc-s916 | conc | 916 | 227.4 | — | — | not_measured | 故障段 263.7 < 350 |
| h-conc-s917 | conc | 917 | 236.8 | pass | pass | **pass** | 基线 230.1 |
| h-arrival-s915 | arrival | 915 | 288.4 | fail (+30.8%) | pass | fail | 基线 220.5 |
| h-arrival-s916 | arrival | 916 | 249.3 | fail (+28.4%) | pass | fail | 基线 194.2 |
| h-arrival-s917 | arrival | 917 | 266.8 | fail (+15.6%) | pass | fail | 基线 230.7 |
| h-len-s915 | len | 915 | prefill 165.7 | fail | fail | fail | **TTFT 704.3 > 故障 586.0**（方向反） |
| h-len-s916 | len | 916 | prefill 140.3 | fail | fail | fail | TTFT 方向不成立 |
| h-len-s917 | len | 917 | prefill 140.1 | pass | pass | **pass** | TTFT 方向成立 |
| h-normal-s915 | normal | 915 | — | — | — | **pass** | 7 窗零告警 |
| h-normal-s916 | normal | 916 | — | — | — | **pass** | 7 窗零告警 |

**G7 判定：NOT_MEASURED**（conc 2/3 过、len 1/3 过、arrival 0/3 过、正常组 2/2 过）。

---

## 4. 对齐：32.9% > 25%

| seed | burst p95 | conc p95 | Δ |
|---|---|---|---|
| 918 | 1,186.8 | 1,009.5 | 16.2% |
| 919 | 485.4 | 237.7 | 68.5% |
| 920 | 1,107.0 | 897.5 | 20.9% |
| 921 | 1,185.5 | 981.5 | 18.8% |
| 922 | 1,290.8 | 780.4 | 49.3% |
| **池化** | **1,155.5（n=944）** | **829.3（n=579）** | **32.9%** |

4.6 rps 在 918–922 上整体比 conc 高 33%，不是旧的 3 seed 的 16.3%。
强度不可跨 seed 迁移：**4.6 这档必须重新 pilot**，不能拿 101/102/103 的结果外推。

---

## 5. 为什么没补齐：四个设计问题

### 5.1 conc 故障在 2.67 rps 下本身不稳

- a-conc-s913 故障段 **250.7 ms**（基线 219.4，1.14×）→ 不成立；
- h-conc-s916 故障段 **263.7 ms**（1.21×）→ 不成立；
- 同配置另两个 seed 是 2629 / 2800 ms。
这不是判据，是"cap 8 在 2.67 rps 下是否过载"随 seed 变了。要稳定，必须把基座到达率或 cap 强度重新 pilot
（2.67 的 cap 8 容量在临界，3.0 的基线又 369.8 ms 已超 SLO——p13 实测）。

### 5.2 arrival 3.5 rps 超出恢复动作的容量

- 处置后 243–260 ms，基线 176–230，残差 **15.6–38.3%**；
- 动作只能把 `max_num_seqs` 从 10 调到 **15（引擎上限）**，3.5 rps 下的积压排不空；
- 既有的 `a-arrival-p32`（3.2 rps）处置后 231.2 vs 基线 216.4（**6.8%**）说明 **3.2 才是可恢复档**，
  但 3.2 是 S6 的 pilot，不能拿它给 3.5 的失败翻案。S10 若用 3.2，必须**重新 freeze、换 seed**。

### 5.3 len：prefill 修好，TTFT 反而更差

h-len-s915 实测：

| 段 | short prefill p95 | short TTFT p95 |
|---|---|---|
| 基线 | 136.6 | 276.9 |
| 故障 | 400.7 | 586.0 |
| 处置后 | **165.7** | **704.3** |
| 撤销 | — | 624.1 |

隔离确实把 prefill 从 401 压到 166（机制成立），但 TTFT 从 586 **升到 704**：
长 prefill 不再与短请求混装，却仍占满 GPU，短请求排队更集中。
所以"prefill ≤300 → G7 pass"会得出一个**用户感知更差**的"通过"。
v4 因此加了 `require_ttft_direction`，h-len 915/916 判 fail；不加则 3/3 过但结论不可信。
**单卡隔离不能恢复 len 的交互 TTFT，这是 S8 已给出的结论，S10 再次证实。**

### 5.4 对齐 4.6 不是新 seed 的可迁移档

旧 3 seed 的 4.6 池化 562 vs 662（16.3%）；新 5 seed 是 1155 vs 829（32.9%）。
同一 `to=4.6` 在不同 seed 上偏了 33%，说明 burst 的 p95 对 seed 的响应不是平移。
要补，只能**在新 seed 上重新扫 4.2–4.8**（pilot），选档后再 freeze；不能沿用 4.6。

---

## 6. 结论与下一步

**本轮没有补齐三项。** 可以确定的结论：

1. conc 的 2/3 成立（912/914；913 故障不成立）；
2. len 的 prefill 机制 3/3 成立，但 TTFT 不可恢复，且部分 seed 更差；
3. arrival 3.5 不可恢复（残差 15.6–38.3%），3.2 有历史证据但未在新 seed 上验证；
4. 对齐 4.6 在新 seed 上 32.9%，不可迁移。

**正确的下一步（不是再改阈值）**：

1. **故障强度 pilot 轮**（单独 seed，不进评估）：
   - conc：2.67 / 3.0 / 3.2 各 3 seed，选"故障成立且基线 <300 ms"的档；
   - arrival：3.2 / 3.35 各 3 seed，选"故障成立且处置后回基线"的档；
   - burst：4.2 / 4.3 / 4.4 / 4.5 各 3 seed，选与 conc 池化差 ≤10% 的档。
2. 用选定的三档 + **全新评估 seed** 重新 freeze（v5），一次跑完 G6/G7/对齐。
3. len 只剩两条路：
   - 接受"机制层通过、SLO 层更差"，在报告里明确写"没有恢复交互 TTFT"；
   - 或改调度器（chunked prefill / 优先级），真正压 TTFT——这超出任务书三类动作，需要另立实验组。

在此之前，**不能**在总报告里写"三项已补齐"、"G7 通过"或"隔离恢复了交互延迟"。

---

## 7. 复现

```bash
# v4 评分（只读，不写库）
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s10_score.py --set g6
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s10_score.py --set g7
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s10_align.py

# 原始逐组
cat docs/tables/s10_g6.json
cat docs/tables/s10_g7.json
cat docs/tables/s10_alignment.json
```

**数据划分**：902/903（v3）与 951–954（p10–p13）是 pilot；912–922 是 v4 评估数据；
`freeze3` 之后未再改 `src/conf` 的判据（运行期 v3 接线缺陷只影响 observed 行，
v4 评分从原始 requests 现算）。
