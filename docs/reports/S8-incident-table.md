# 附录 A　逐事件结果表与处置账本

> 本文件由 `scripts/s8_export.py` 从 `artifacts/obs/p1.db` 现算生成，**不是手抄的**。改库或改口径后重跑脚本即可。

- 事件（`incidents`）：**181 行**，其中合并入他行 103 行
- 诊断（`diagnoses`）：**27 行**（覆盖 27 / 181 个 incident 行）
- 处置账本（`actions`）：**125 行**，approved 30 行

## §0 口径（与 `eval/s5_score.py` 同一套，不另立）

1. **事件单位 = `incidents` 行**。`merged_into` 非空的仍列出，但计分只数 `merged_into` 为空的头行（同一事件不重复计分）。
2. **判对** = `primary_cause` 落在 `conf/s5.yaml::cause_vocabulary[].truth_class` 里。只有 9 组 `f-*` 与 holdout 处置组有真值类；`h-normal` 无真值类，记「—」。
3. **pre-onset** = 窗口结束早于 `fault_onset_s` 的行；这一段没有真值类可对，单独标出，不并入正确率分母。
4. 时间一律**相对本 run 的 `load_t0_ns`**（per-VM 单调钟），跨 run 不可比。
5. 真值只在本文件里出现。`src/p1/diag` 与 `src/p1/agent` 读不到它（`scripts/s4_verify_inject.py` 有负向断言）。
6. 打分时用的是 `case-<sha1(run_id)[:8]>` 盲化 id；本表为便于核对，列出真实 `run_id`，**但打分脚本不接受这个表的输入**。

## §1 按 run 汇总

| run | 行数 | 头行 | 合并 | 有归因 | ✓ | ✗ | 空根因 | 未归因 | pre | 首选根因（条数） |
|---|---|---|---|---|---|---|---|---|---|---|
| `a-arrival-p17-s101` | 8 | 4 | 4 | 0 | 0 | 0 | 0 | 8 | 0 | — |
| `a-arrival-p32-s101` | 7 | 4 | 3 | 0 | 0 | 0 | 0 | 7 | 0 | — |
| `a-conc-s101` | 4 | 4 | 0 | 0 | 0 | 0 | 0 | 4 | 0 | — |
| `a-conc-s103` | 8 | 4 | 4 | 0 | 0 | 0 | 0 | 8 | 0 | — |
| `a-len-p3-s101` | 11 | 3 | 8 | 0 | 0 | 0 | 0 | 11 | 0 | — |
| `a-len-p4-s101` | 11 | 3 | 8 | 0 | 0 | 0 | 0 | 11 | 0 | — |
| `a-len-p5-s101` | 11 | 3 | 8 | 0 | 0 | 0 | 0 | 11 | 0 | — |
| `a-len-p6-s102` | 11 | 2 | 9 | 0 | 0 | 0 | 0 | 11 | 0 | — |
| `c-burst-s101` | 3 | 2 | 1 | 2 | 2 | 0 | 0 | 1 | 0 | arrival_surge×2 |
| `c-burst-s102` | 1 | 1 | 0 | 1 | 1 | 0 | 0 | 0 | 0 | arrival_surge×1 |
| `c-burst-s103` | 4 | 4 | 0 | 4 | 4 | 0 | 0 | 0 | 0 | arrival_surge×4 |
| `c-conc-s101` | 2 | 2 | 0 | 2 | 2 | 0 | 0 | 0 | 0 | concurrency_limit_drop×2 |
| `c-conc-s103` | 4 | 2 | 2 | 2 | 2 | 0 | 0 | 2 | 0 | concurrency_limit_drop×2 |
| `f-arrival-s101` | 6 | 2 | 4 | 2 | 2 | 0 | 0 | 4 | 0 | arrival_surge×2 |
| `f-arrival-s102` | 4 | 2 | 2 | 2 | 2 | 0 | 0 | 2 | 0 | arrival_surge×2 |
| `f-arrival-s103` | 6 | 2 | 4 | 2 | 2 | 0 | 0 | 4 | 0 | arrival_surge×2 |
| `f-conc-s101` | 6 | 2 | 4 | 2 | 2 | 0 | 0 | 4 | 0 | concurrency_limit_drop×2 |
| `f-conc-s102` | 2 | 2 | 0 | 0 | 0 | 0 | 2 | 0 | 0 | — |
| `f-conc-s103` | 4 | 2 | 2 | 2 | 2 | 0 | 0 | 2 | 0 | concurrency_limit_drop×2 |
| `f-len-s101` | 6 | 2 | 4 | 2 | 2 | 0 | 0 | 4 | 0 | input_length_shift×2 |
| `f-len-s102` | 6 | 3 | 3 | 2 | 2 | 0 | 0 | 3 | 1 | input_length_shift×2 |
| `f-len-s103` | 5 | 2 | 3 | 2 | 2 | 0 | 0 | 3 | 0 | input_length_shift×2 |
| `h-arrival-s901` | 6 | 4 | 2 | 0 | 0 | 0 | 0 | 6 | 0 | — |
| `h-conc-s901` | 6 | 4 | 2 | 0 | 0 | 0 | 0 | 6 | 0 | — |
| `h-len-s901` | 10 | 4 | 6 | 0 | 0 | 0 | 0 | 10 | 0 | — |
| `m-mixed-fcfs-r3-s101` | 9 | 2 | 7 | 0 | 0 | 0 | 0 | 0 | 0 | — |
| `m-short-budget-r2-s101` | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | — |
| `s4-pilot-f-arrival6-s101` | 6 | 2 | 4 | 0 | 0 | 0 | 0 | 6 | 0 | — |
| `s4-pilot-f-conc-s101` | 6 | 2 | 4 | 0 | 0 | 0 | 0 | 6 | 0 | — |
| `s4-pilot-f-len-s101` | 6 | 2 | 4 | 0 | 0 | 0 | 0 | 6 | 0 | — |

**合计：判对 27 / 29**（分母 = onset 后、有真值类、且**跑过诊断**的行；另有 2 行「诊断了但根因为空」，按 `eval/s5_score.py` 的口径算错）。

「未归因」140 行 = 有真值类、也有 `incidents` 行，但该 run **没跑过归因**（`s5_attribute.py`，`diagnoses` 表为空）。事件检测与归因是两件事：S6/S7 的判据只要事件级越线窗，不需要归因。这些行不进任何分数的分母。

## §2a 正式故障 9 组（G4/G5 的原文分母）

| # | 事件 | 窗 [起, 止) s | 规则 | 观测 / 阈值 | 并入 | 请求 | 首选根因（conf） | 真值 | 判 |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 1398.5 / 200 | — | 26 | arrival_surge（0.95） | f-arrival | ✓ |
| 2 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 1673.5 / 350 | — | 27 | arrival_surge（0.95） | f-arrival | ✓ |
| 3 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 3800.9 / 200 | w002 | 86 | — | f-arrival | 未归因 |
| 4 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 4216.1 / 350 | w002 | 86 | — | f-arrival | 未归因 |
| 5 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 13247.3 / 200 | w002 | 99 | — | f-arrival | 未归因 |
| 6 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 13665.0 / 350 | w002 | 99 | — | f-arrival | 未归因 |
| 7 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 1336.4 / 200 | — | 56 | arrival_surge（0.95） | f-arrival | ✓ |
| 8 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 1699.6 / 350 | — | 50 | arrival_surge（0.95） | f-arrival | ✓ |
| 9 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 1711.4 / 200 | w003 | 52 | — | f-arrival | 未归因 |
| 10 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 2008.8 / 350 | w003 | 52 | — | f-arrival | 未归因 |
| 11 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 2253.7 / 200 | — | 33 | arrival_surge（0.95） | f-arrival | ✓ |
| 12 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 2505.0 / 350 | — | 38 | arrival_surge（0.95） | f-arrival | ✓ |
| 13 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 9502.6 / 200 | w002 | 91 | — | f-arrival | 未归因 |
| 14 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 9929.1 / 350 | w002 | 91 | — | f-arrival | 未归因 |
| 15 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 15699.6 / 200 | w002 | 89 | — | f-arrival | 未归因 |
| 16 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 16133.4 / 350 | w002 | 89 | — | f-arrival | 未归因 |
| 17 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 315.1 / 200 | — | 4 | concurrency_limit_drop（0.75） | f-conc | ✓ |
| 18 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 396.6 / 350 | — | 2 | concurrency_limit_drop（0.75） | f-conc | ✓ |
| 19 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 1042.8 / 200 | w002 | 8 | — | f-conc | 未归因 |
| 20 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 1210.2 / 350 | w002 | 7 | — | f-conc | 未归因 |
| 21 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 321.1 / 200 | w002 | 3 | — | f-conc | 未归因 |
| 22 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 404.5 / 350 | w002 | 3 | — | f-conc | 未归因 |
| 23 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 434.0 / 200 | — | 8 | — | f-conc | 空根因 |
| 24 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 516.1 / 350 | — | 4 | — | f-conc | 空根因 |
| 25 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 1375.3 / 200 | — | 15 | concurrency_limit_drop（0.75） | f-conc | ✓ |
| 26 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 1628.2 / 350 | — | 14 | concurrency_limit_drop（0.75） | f-conc | ✓ |
| 27 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 994.3 / 200 | w002 | 18 | — | f-conc | 未归因 |
| 28 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 1248.5 / 350 | w002 | 18 | — | f-conc | 未归因 |
| 29 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 441.3 / 200 | — | 4 | input_length_shift（0.95） | f-len | ✓ |
| 30 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 528.6 / 350 | — | 2 | input_length_shift（0.95） | f-len | ✓ |
| 31 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 1779.2 / 200 | w002 | 17 | — | f-len | 未归因 |
| 32 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 2422.2 / 350 | w002 | 9 | — | f-len | 未归因 |
| 33 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 2542.3 / 200 | w002 | 50 | — | f-len | 未归因 |
| 34 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 3338.5 / 350 | w002 | 24 | — | f-len | 未归因 |
| 35 | `w000` | [6.0, 21.0) | service_queue_wait_p95_high | 202.3 / 200 | — | 4 | — | f-len | pre-onset |
| 36 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 416.3 / 350 | — | 2 | input_length_shift（0.85） | f-len | ✓ |
| 37 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 1199.7 / 200 | — | 18 | input_length_shift（0.85） | f-len | ✓ |
| 38 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 1854.1 / 350 | w002 | 13 | — | f-len | 未归因 |
| 39 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 1278.8 / 200 | w003 | 23 | — | f-len | 未归因 |
| 40 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 1475.0 / 350 | w002 | 13 | — | f-len | 未归因 |
| 41 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 378.6 / 200 | — | 4 | input_length_shift（0.85） | f-len | ✓ |
| 42 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 353.8 / 200 | w002 | 5 | — | f-len | 未归因 |
| 43 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 385.8 / 350 | — | 3 | input_length_shift（0.95） | f-len | ✓ |
| 44 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 342.1 / 200 | w002 | 3 | — | f-len | 未归因 |
| 45 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 486.7 / 350 | w003 | 4 | — | f-len | 未归因 |

## §2b 混叠对照 6 组（G5 第 5 项）

| # | 事件 | 窗 [起, 止) s | 规则 | 观测 / 阈值 | 并入 | 请求 | 首选根因（conf） | 真值 | 判 |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 202.7 / 200 | — | 4 | arrival_surge（0.85） | c-burst | ✓ |
| 2 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 455.5 / 200 | w003 | 9 | — | c-burst | 未归因 |
| 3 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 588.2 / 350 | — | 7 | arrival_surge（0.95） | c-burst | ✓ |
| 4 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 260.7 / 200 | — | 6 | arrival_surge（0.85） | c-burst | ✓ |
| 5 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 466.0 / 200 | — | 12 | arrival_surge（0.95） | c-burst | ✓ |
| 6 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 578.6 / 350 | — | 11 | arrival_surge（0.95） | c-burst | ✓ |
| 7 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 590.0 / 200 | — | 30 | arrival_surge（0.95） | c-burst | ✓ |
| 8 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 721.4 / 350 | — | 28 | arrival_surge（0.95） | c-burst | ✓ |
| 9 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 902.3 / 200 | — | 6 | concurrency_limit_drop（0.75） | c-conc | ✓ |
| 10 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 1057.2 / 350 | — | 6 | concurrency_limit_drop（0.75） | c-conc | ✓ |
| 11 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 1243.8 / 200 | — | 12 | concurrency_limit_drop（0.75） | c-conc | ✓ |
| 12 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 1482.5 / 350 | — | 11 | concurrency_limit_drop（0.75） | c-conc | ✓ |
| 13 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 564.6 / 200 | w002 | 9 | — | c-conc | 未归因 |
| 14 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 698.2 / 350 | w002 | 9 | — | c-conc | 未归因 |

## §2c S6 处置 12 组（G6 的评估对象）

| # | 事件 | 窗 [起, 止) s | 规则 | 观测 / 阈值 | 并入 | 请求 | 首选根因（conf） | 真值 | 判 |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 863.7 / 200 | — | 10 | — | a-arrival | 未归因 |
| 2 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 943.9 / 350 | — | 8 | — | a-arrival | 未归因 |
| 3 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 375.2 / 200 | w001 | 3 | — | a-arrival | 未归因 |
| 4 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 456.3 / 350 | w001 | 3 | — | a-arrival | 未归因 |
| 5 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 1308.6 / 200 | — | 22 | — | a-arrival | 未归因 |
| 6 | `w005` | [81.0, 96.0) | short_ttft_p95_breach | 1469.0 / 350 | — | 21 | — | a-arrival | 未归因 |
| 7 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 389.1 / 200 | w005 | 13 | — | a-arrival | 未归因 |
| 8 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 524.6 / 350 | w005 | 9 | — | a-arrival | 未归因 |
| 9 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 408.5 / 200 | — | 5 | — | a-arrival | 未归因 |
| 10 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 488.4 / 350 | — | 5 | — | a-arrival | 未归因 |
| 11 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 221.7 / 200 | w001 | 3 | — | a-arrival | 未归因 |
| 12 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 523.4 / 200 | — | 5 | — | a-arrival | 未归因 |
| 13 | `w005` | [81.0, 96.0) | short_ttft_p95_breach | 614.1 / 350 | — | 4 | — | a-arrival | 未归因 |
| 14 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 747.2 / 200 | w005 | 13 | — | a-arrival | 未归因 |
| 15 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 908.4 / 350 | w005 | 12 | — | a-arrival | 未归因 |
| 16 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 554.7 / 200 | — | 5 | — | a-conc | 未归因 |
| 17 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 634.0 / 350 | — | 4 | — | a-conc | 未归因 |
| 18 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 560.1 / 200 | — | 11 | — | a-conc | 未归因 |
| 19 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 675.4 / 350 | — | 11 | — | a-conc | 未归因 |
| 20 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 516.4 / 200 | — | 5 | — | a-conc | 未归因 |
| 21 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 612.2 / 350 | — | 4 | — | a-conc | 未归因 |
| 22 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 1348.1 / 200 | w001 | 16 | — | a-conc | 未归因 |
| 23 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 1597.9 / 350 | w001 | 15 | — | a-conc | 未归因 |
| 24 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 1206.8 / 200 | — | 22 | — | a-conc | 未归因 |
| 25 | `w005` | [81.0, 96.0) | short_ttft_p95_breach | 1369.0 / 350 | — | 22 | — | a-conc | 未归因 |
| 26 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 943.8 / 200 | w005 | 12 | — | a-conc | 未归因 |
| 27 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 1080.9 / 350 | w005 | 12 | — | a-conc | 未归因 |
| 28 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 445.1 / 200 | — | 4 | — | a-len | 未归因 |
| 29 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 1042.2 / 350 | — | 4 | — | a-len | 未归因 |
| 30 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 444.7 / 200 | w001 | 10 | — | a-len | 未归因 |
| 31 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 519.4 / 350 | w001 | 5 | — | a-len | 未归因 |
| 32 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 2106.7 / 200 | w001 | 30 | — | a-len | 未归因 |
| 33 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 2200.7 / 350 | w001 | 14 | — | a-len | 未归因 |
| 34 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 3336.0 / 200 | w001 | 31 | — | a-len | 未归因 |
| 35 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 1348.8 / 350 | w001 | 11 | — | a-len | 未归因 |
| 36 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 1638.2 / 200 | w001 | 14 | — | a-len | 未归因 |
| 37 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 360.0 / 200 | w001 | 11 | — | a-len | 未归因 |
| 38 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 725.2 / 350 | — | 8 | — | a-len | 未归因 |
| 39 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 442.8 / 200 | — | 4 | — | a-len | 未归因 |
| 40 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 1044.1 / 350 | — | 3 | — | a-len | 未归因 |
| 41 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 449.1 / 200 | w001 | 10 | — | a-len | 未归因 |
| 42 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 545.4 / 350 | w001 | 5 | — | a-len | 未归因 |
| 43 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 3088.5 / 200 | w001 | 27 | — | a-len | 未归因 |
| 44 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 2195.8 / 350 | w001 | 9 | — | a-len | 未归因 |
| 45 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 6456.9 / 200 | w001 | 29 | — | a-len | 未归因 |
| 46 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 886.2 / 350 | w001 | 6 | — | a-len | 未归因 |
| 47 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 3216.2 / 200 | w001 | 20 | — | a-len | 未归因 |
| 48 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 338.4 / 200 | w001 | 11 | — | a-len | 未归因 |
| 49 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 714.1 / 350 | — | 8 | — | a-len | 未归因 |
| 50 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 465.2 / 200 | — | 4 | — | a-len | 未归因 |
| 51 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 1077.2 / 350 | — | 4 | — | a-len | 未归因 |
| 52 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 457.8 / 200 | w001 | 12 | — | a-len | 未归因 |
| 53 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 800.5 / 350 | w001 | 5 | — | a-len | 未归因 |
| 54 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 3284.4 / 200 | w001 | 26 | — | a-len | 未归因 |
| 55 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 2361.7 / 350 | w001 | 9 | — | a-len | 未归因 |
| 56 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 7019.5 / 200 | w001 | 26 | — | a-len | 未归因 |
| 57 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 935.4 / 350 | w001 | 6 | — | a-len | 未归因 |
| 58 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 3241.4 / 200 | w001 | 20 | — | a-len | 未归因 |
| 59 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 372.5 / 200 | w001 | 12 | — | a-len | 未归因 |
| 60 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 745.4 / 350 | — | 8 | — | a-len | 未归因 |
| 61 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 302.4 / 200 | — | 4 | — | a-len | 未归因 |
| 62 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 436.9 / 350 | — | 4 | — | a-len | 未归因 |
| 63 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 341.2 / 200 | w001 | 7 | — | a-len | 未归因 |
| 64 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 423.3 / 350 | w001 | 8 | — | a-len | 未归因 |
| 65 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 3295.0 / 200 | w001 | 36 | — | a-len | 未归因 |
| 66 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 1201.6 / 350 | w001 | 14 | — | a-len | 未归因 |
| 67 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 3604.6 / 200 | w001 | 28 | — | a-len | 未归因 |
| 68 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 699.7 / 350 | w001 | 6 | — | a-len | 未归因 |
| 69 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 740.6 / 200 | w001 | 12 | — | a-len | 未归因 |
| 70 | `w005` | [81.0, 96.0) | short_ttft_p95_breach | 946.6 / 350 | w001 | 8 | — | a-len | 未归因 |
| 71 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 507.3 / 200 | w001 | 15 | — | a-len | 未归因 |

## §2d S7 holdout 4 组（G7 的原文分母）

| # | 事件 | 窗 [起, 止) s | 规则 | 观测 / 阈值 | 并入 | 请求 | 首选根因（conf） | 真值 | 判 |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 955.4 / 200 | — | 13 | — | a-arrival | 未归因 |
| 2 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 1114.8 / 350 | — | 11 | — | a-arrival | 未归因 |
| 3 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 893.0 / 200 | — | 12 | — | a-arrival | 未归因 |
| 4 | `w005` | [81.0, 96.0) | short_ttft_p95_breach | 1081.2 / 350 | — | 11 | — | a-arrival | 未归因 |
| 5 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 503.4 / 200 | w005 | 9 | — | a-arrival | 未归因 |
| 6 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 638.4 / 350 | w005 | 8 | — | a-arrival | 未归因 |
| 7 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 799.9 / 200 | — | 10 | — | a-conc | 未归因 |
| 8 | `w002` | [36.0, 51.0) | short_ttft_p95_breach | 877.8 / 350 | — | 10 | — | a-conc | 未归因 |
| 9 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 807.8 / 200 | — | 17 | — | a-conc | 未归因 |
| 10 | `w005` | [81.0, 96.0) | short_ttft_p95_breach | 940.9 / 350 | — | 16 | — | a-conc | 未归因 |
| 11 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 871.2 / 200 | w005 | 5 | — | a-conc | 未归因 |
| 12 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 986.3 / 350 | w005 | 5 | — | a-conc | 未归因 |
| 13 | `w001` | [21.0, 36.0) | service_queue_wait_p95_high | 354.9 / 200 | — | 6 | — | a-len | 未归因 |
| 14 | `w001` | [21.0, 36.0) | short_ttft_p95_breach | 467.9 / 350 | — | 4 | — | a-len | 未归因 |
| 15 | `w002` | [36.0, 51.0) | service_queue_wait_p95_high | 414.1 / 200 | w001 | 11 | — | a-len | 未归因 |
| 16 | `w003` | [51.0, 66.0) | service_queue_wait_p95_high | 4384.7 / 200 | w001 | 27 | — | a-len | 未归因 |
| 17 | `w003` | [51.0, 66.0) | short_ttft_p95_breach | 647.6 / 350 | — | 8 | — | a-len | 未归因 |
| 18 | `w004` | [66.0, 81.0) | service_queue_wait_p95_high | 6853.7 / 200 | w001 | 20 | — | a-len | 未归因 |
| 19 | `w004` | [66.0, 81.0) | short_ttft_p95_breach | 675.9 / 350 | w003 | 6 | — | a-len | 未归因 |
| 20 | `w005` | [81.0, 96.0) | service_queue_wait_p95_high | 2449.4 / 200 | w001 | 28 | — | a-len | 未归因 |
| 21 | `w006` | [96.0, 111.0) | service_queue_wait_p95_high | 2958.9 / 200 | w001 | 50 | — | a-len | 未归因 |
| 22 | `w006` | [96.0, 111.0) | short_ttft_p95_breach | 3388.7 / 350 | — | 20 | — | a-len | 未归因 |

## §24 其他 run（29 行，未进任何门禁分母）

包括 S2/S3 冒烟、S4/S5 pilot、`n-s101` 与 S3 主实验。它们没有真值类，只作链路证据，不参与任何判据。

| run | 规则 | 窗 [起, 止) s | 观测 / 阈值 |
|---|---|---|---|
| `m-mixed-fcfs-r3-s101` | service_queue_wait_p95_high | [5.0, 20.0) | 1566.8 / 200 |
| `m-mixed-fcfs-r3-s101` | short_ttft_p95_breach | [5.0, 20.0) | 2277.9 / 250 |
| `m-mixed-fcfs-r3-s101` | service_queue_wait_p95_high | [20.0, 35.0) | 318.6 / 200 |
| `m-mixed-fcfs-r3-s101` | short_ttft_p95_breach | [20.0, 35.0) | 405.9 / 250 |
| `m-mixed-fcfs-r3-s101` | service_queue_wait_p95_high | [35.0, 50.0) | 1652.7 / 200 |
| `m-mixed-fcfs-r3-s101` | short_ttft_p95_breach | [35.0, 50.0) | 2023.3 / 250 |
| `m-mixed-fcfs-r3-s101` | service_queue_wait_p95_high | [50.0, 65.0) | 1868.5 / 200 |
| `m-mixed-fcfs-r3-s101` | short_ttft_p95_breach | [50.0, 65.0) | 2518.9 / 250 |
| `m-mixed-fcfs-r3-s101` | service_queue_wait_p95_high | [65.0, 80.0) | 1071.6 / 200 |
| `m-short-budget-r2-s101` | short_ttft_p95_breach | [21.0, 36.0) | 256.1 / 250 |
| `m-short-budget-r2-s101` | short_ttft_p95_breach | [36.0, 51.0) | 263.6 / 250 |
| `s4-pilot-f-arrival6-s101` | service_queue_wait_p95_high | [36.0, 51.0) | 1481.7 / 200 |
| `s4-pilot-f-arrival6-s101` | short_ttft_p95_breach | [36.0, 51.0) | 1759.7 / 350 |
| `s4-pilot-f-arrival6-s101` | service_queue_wait_p95_high | [51.0, 66.0) | 5358.4 / 200 |
| `s4-pilot-f-arrival6-s101` | short_ttft_p95_breach | [51.0, 66.0) | 5780.3 / 350 |
| `s4-pilot-f-arrival6-s101` | service_queue_wait_p95_high | [66.0, 81.0) | 15127.0 / 200 |
| `s4-pilot-f-arrival6-s101` | short_ttft_p95_breach | [66.0, 81.0) | 15549.1 / 350 |
| `s4-pilot-f-conc-s101` | service_queue_wait_p95_high | [36.0, 51.0) | 341.1 / 200 |
| `s4-pilot-f-conc-s101` | short_ttft_p95_breach | [36.0, 51.0) | 422.4 / 350 |
| `s4-pilot-f-conc-s101` | service_queue_wait_p95_high | [51.0, 66.0) | 1068.3 / 200 |
| `s4-pilot-f-conc-s101` | short_ttft_p95_breach | [51.0, 66.0) | 1235.0 / 350 |
| `s4-pilot-f-conc-s101` | service_queue_wait_p95_high | [66.0, 81.0) | 314.7 / 200 |
| `s4-pilot-f-conc-s101` | short_ttft_p95_breach | [66.0, 81.0) | 396.8 / 350 |
| `s4-pilot-f-len-s101` | service_queue_wait_p95_high | [36.0, 51.0) | 404.8 / 200 |
| `s4-pilot-f-len-s101` | short_ttft_p95_breach | [36.0, 51.0) | 488.8 / 350 |
| `s4-pilot-f-len-s101` | service_queue_wait_p95_high | [51.0, 66.0) | 1699.8 / 200 |
| `s4-pilot-f-len-s101` | short_ttft_p95_breach | [51.0, 66.0) | 2264.2 / 350 |
| `s4-pilot-f-len-s101` | service_queue_wait_p95_high | [66.0, 81.0) | 2162.3 / 200 |
| `s4-pilot-f-len-s101` | short_ttft_p95_breach | [66.0, 81.0) | 2817.6 / 350 |

## §3 处置账本（`actions` 全 125 行）

账本一行 = 一次状态迁移（B.15），只追加。`t_s` 是相对该 run 起点的秒数。

| # | action_id | seq | 类型 | 状态 | actor | t s | 观察窗 s | 撤销自 | 基线 / 故障 / 处置 p95 | 判定 |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `a-conc-s101|apply` | 0 | restore_config | proposed | agent:s6 | -40.6 | — | — | — | — |
| 2 | `a-conc-s101|undo` | 0 | restore_config | proposed | agent:s6 | -40.6 | — | — | — | — |
| 3 | `a-conc-s101|apply` | 1 | restore_config | approved | human:Qzx985 | -40.6 | 30 | — | — | — |
| 4 | `a-conc-s101|undo` | 1 | restore_config | approved | human:Qzx985 | -40.6 | 30 | — | — | — |
| 5 | `a-conc-s101|apply` | 2 | restore_config | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 6 | `a-conc-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 7 | `a-conc-s101|apply` | 3 | restore_config | undone | agent:s6 | 81.0 | — | undo | — | — |
| 8 | `a-conc-s102|apply` | 0 | restore_config | proposed | agent:s6 | 80.5 | — | — | — | — |
| 9 | `a-conc-s102|undo` | 0 | restore_config | proposed | agent:s6 | 80.5 | — | — | — | — |
| 10 | `a-conc-s102|apply` | 1 | restore_config | approved | human:Qzx985 | 80.5 | 30 | — | — | — |
| 11 | `a-conc-s102|undo` | 1 | restore_config | approved | human:Qzx985 | 80.5 | 30 | — | — | — |
| 12 | `a-conc-s102|apply` | 2 | restore_config | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 13 | `a-conc-s103|apply` | 0 | restore_config | proposed | agent:s6 | -233.6 | — | — | — | — |
| 14 | `a-conc-s103|undo` | 0 | restore_config | proposed | agent:s6 | -233.6 | — | — | — | — |
| 15 | `a-conc-s103|apply` | 1 | restore_config | approved | human:Qzx985 | -233.6 | 30 | — | — | — |
| 16 | `a-conc-s103|undo` | 1 | restore_config | approved | human:Qzx985 | -233.6 | 30 | — | — | — |
| 17 | `a-conc-s103|apply` | 2 | restore_config | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 18 | `a-conc-s103|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 19 | `a-conc-s103|apply` | 3 | restore_config | observed | agent:s6 | 81.0 | 30 | — | 224.2 / 1171.4 / 232.4 | effect_met=True |
| 20 | `a-conc-s103|apply` | 4 | restore_config | undone | agent:s6 | 81.0 | — | undo | — | — |
| 21 | `a-conc-s103|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 224.2 / 1171.4 / 1212.7 | effect_met=True |
| 22 | `a-arrival-s101|apply` | 0 | resize_capacity | proposed | agent:s6 | 410.9 | — | — | — | — |
| 23 | `a-arrival-s101|undo` | 0 | restore_config | proposed | agent:s6 | 410.9 | — | — | — | — |
| 24 | `a-arrival-s101|apply` | 1 | resize_capacity | approved | human:Qzx985 | 410.9 | 30 | — | — | — |
| 25 | `a-arrival-s101|undo` | 1 | restore_config | approved | human:Qzx985 | 410.9 | 30 | — | — | — |
| 26 | `a-arrival-s101|apply` | 2 | resize_capacity | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 27 | `a-arrival-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 28 | `a-arrival-s101|apply` | 3 | resize_capacity | observed | agent:s6 | 81.0 | 30 | — | 638.4 / 5528.2 / 12415.7 | effect_met=False |
| 29 | `a-arrival-s101|apply` | 4 | resize_capacity | undone | agent:s6 | 81.0 | — | undo | — | — |
| 30 | `a-arrival-s101|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 638.4 / 5528.2 / 18505.9 | effect_met=False |
| 31 | `a-arrival-p17-s101|apply` | 0 | resize_capacity | proposed | agent:s6 | 185.3 | — | — | — | — |
| 32 | `a-arrival-p17-s101|undo` | 0 | restore_config | proposed | agent:s6 | 185.3 | — | — | — | — |
| 33 | `a-arrival-p17-s101|apply` | 1 | resize_capacity | approved | human:Qzx985 | 185.3 | 30 | — | — | — |
| 34 | `a-arrival-p17-s101|undo` | 1 | restore_config | approved | human:Qzx985 | 185.3 | 30 | — | — | — |
| 35 | `a-arrival-p17-s101|apply` | 2 | resize_capacity | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 36 | `a-arrival-p17-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 37 | `a-arrival-p17-s101|apply` | 3 | resize_capacity | observed | agent:s6 | 81.0 | 30 | — | 221.8 / 754.1 / 230.6 | effect_met=True |
| 38 | `a-arrival-p17-s101|apply` | 4 | resize_capacity | undone | agent:s6 | 81.0 | — | undo | — | — |
| 39 | `a-arrival-p17-s101|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 221.8 / 754.1 / 1018.1 | effect_met=False |
| 40 | `a-arrival-p32-s101|apply` | 0 | resize_capacity | proposed | agent:s6 | 6.8 | — | — | — | — |
| 41 | `a-arrival-p32-s101|undo` | 0 | restore_config | proposed | agent:s6 | 6.8 | — | — | — | — |
| 42 | `a-arrival-p32-s101|apply` | 1 | resize_capacity | approved | human:Qzx985 | 6.8 | 30 | — | — | — |
| 43 | `a-arrival-p32-s101|undo` | 1 | restore_config | approved | human:Qzx985 | 6.8 | 30 | — | — | — |
| 44 | `a-arrival-p32-s101|apply` | 2 | resize_capacity | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 45 | `a-arrival-p32-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 46 | `a-arrival-p32-s101|apply` | 3 | resize_capacity | observed | agent:s6 | 81.0 | 30 | — | 216.4 / 488.4 / 231.2 | effect_met=True |
| 47 | `a-arrival-p32-s101|apply` | 4 | resize_capacity | undone | agent:s6 | 81.0 | — | undo | — | — |
| 48 | `a-arrival-p32-s101|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 216.4 / 488.4 / 708.3 | effect_met=False |
| 49 | `a-len-s101|apply` | 0 | isolate_long | proposed | agent:s6 | — | — | — | — | — |
| 50 | `a-len-p-s101|apply` | 0 | isolate_long | proposed | agent:s6 | 373.3 | — | — | — | — |
| 51 | `a-len-p-s101|undo` | 0 | restore_config | proposed | agent:s6 | 373.3 | — | — | — | — |
| 52 | `a-len-p-s101|apply` | 1 | isolate_long | approved | human:Qzx985 | 373.3 | 30 | — | — | — |
| 53 | `a-len-p-s101|undo` | 1 | restore_config | approved | human:Qzx985 | 373.3 | 30 | — | — | — |
| 54 | `a-len-p-s101|apply` | 2 | isolate_long | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 55 | `a-len-p-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 56 | `a-len-p2-s101|apply` | 0 | isolate_long | proposed | agent:s6 | 144.2 | — | — | — | — |
| 57 | `a-len-p2-s101|undo` | 0 | restore_config | proposed | agent:s6 | 144.2 | — | — | — | — |
| 58 | `a-len-p2-s101|apply` | 1 | isolate_long | approved | human:Qzx985 | 144.2 | 30 | — | — | — |
| 59 | `a-len-p2-s101|undo` | 1 | restore_config | approved | human:Qzx985 | 144.2 | 30 | — | — | — |
| 60 | `a-len-p2-s101|apply` | 2 | isolate_long | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 61 | `a-len-p2-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 62 | `a-len-p2-s101|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 232.3 / 772.1 / 809.5 | effect_met=True |
| 63 | `a-len-p3-s101|apply` | 0 | isolate_long | proposed | agent:s6 | -89.5 | — | — | — | — |
| 64 | `a-len-p3-s101|undo` | 0 | restore_config | proposed | agent:s6 | -89.5 | — | — | — | — |
| 65 | `a-len-p3-s101|apply` | 1 | isolate_long | approved | human:Qzx985 | -89.5 | 30 | — | — | — |
| 66 | `a-len-p3-s101|undo` | 1 | restore_config | approved | human:Qzx985 | -89.5 | 30 | — | — | — |
| 67 | `a-len-p3-s101|apply` | 2 | isolate_long | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 68 | `a-len-p3-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 69 | `a-len-p3-s101|apply` | 3 | isolate_long | observed | agent:s6 | 81.0 | 30 | — | 225.7 / 796.9 / 2141.0 | effect_met=False |
| 70 | `a-len-p3-s101|apply` | 4 | isolate_long | undone | agent:s6 | 81.0 | — | undo | — | — |
| 71 | `a-len-p3-s101|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 225.7 / 796.9 / 1806.9 | effect_met=False |
| 72 | `a-len-p4-s101|apply` | 0 | isolate_long | proposed | agent:s6 | 665.1 | — | — | — | — |
| 73 | `a-len-p4-s101|undo` | 0 | restore_config | proposed | agent:s6 | 665.1 | — | — | — | — |
| 74 | `a-len-p4-s101|apply` | 1 | isolate_long | approved | human:Qzx985 | 665.1 | 30 | — | — | — |
| 75 | `a-len-p4-s101|undo` | 1 | restore_config | approved | human:Qzx985 | 665.1 | 30 | — | — | — |
| 76 | `a-len-p4-s101|apply` | 2 | isolate_long | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 77 | `a-len-p4-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 78 | `a-len-p4-s101|apply` | 3 | isolate_long | observed | agent:s6 | 81.0 | 30 | — | 229.2 / 797.3 / 2051.7 | effect_met=False |
| 79 | `a-len-p4-s101|apply` | 4 | isolate_long | undone | agent:s6 | 81.0 | — | undo | — | — |
| 80 | `a-len-p4-s101|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 229.2 / 797.3 / 4233.6 | effect_met=False |
| 81 | `a-len-p5-s101|apply` | 0 | isolate_long | proposed | agent:s6 | 664.7 | — | — | — | — |
| 82 | `a-len-p5-s101|undo` | 0 | restore_config | proposed | agent:s6 | 664.7 | — | — | — | — |
| 83 | `a-len-p5-s101|apply` | 1 | isolate_long | approved | human:Qzx985 | 664.7 | 30 | — | — | — |
| 84 | `a-len-p5-s101|undo` | 1 | restore_config | approved | human:Qzx985 | 664.7 | 30 | — | — | — |
| 85 | `a-len-p5-s101|apply` | 2 | isolate_long | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 86 | `a-len-p5-s101|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 87 | `a-len-p5-s101|apply` | 3 | isolate_long | observed | agent:s6 | 81.0 | 30 | — | 226.4 / 1077.2 / 2216.9 | not_measured |
| 88 | `a-len-p5-s101|apply` | 4 | isolate_long | undone | agent:s6 | 81.0 | — | undo | — | — |
| 89 | `a-len-p5-s101|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 226.4 / 1077.2 / 2216.9 | not_measured |
| 90 | `a-len-p6-s102|apply` | 0 | isolate_long | proposed | agent:s6 | -1236.6 | — | — | — | — |
| 91 | `a-len-p6-s102|undo` | 0 | restore_config | proposed | agent:s6 | -1236.6 | — | — | — | — |
| 92 | `a-len-p6-s102|apply` | 1 | isolate_long | approved | human:Qzx985 | -1236.6 | 30 | — | — | — |
| 93 | `a-len-p6-s102|undo` | 1 | restore_config | approved | human:Qzx985 | -1236.6 | 30 | — | — | — |
| 94 | `a-len-p6-s102|apply` | 2 | isolate_long | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 95 | `a-len-p6-s102|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 96 | `a-len-p6-s102|apply` | 3 | isolate_long | observed | agent:s6 | 81.0 | 30 | — | 254.4 / 436.9 / 1026.1 | fail |
| 97 | `a-len-p6-s102|apply` | 4 | isolate_long | undone | agent:s6 | 81.0 | — | undo | — | — |
| 98 | `a-len-p6-s102|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 254.4 / 436.9 / 1026.1 | not_measured |
| 99 | `h-conc-s901|apply` | 0 | restore_config | proposed | agent:s6 | -2442.5 | — | — | — | — |
| 100 | `h-conc-s901|undo` | 0 | restore_config | proposed | agent:s6 | -2442.5 | — | — | — | — |
| 101 | `h-conc-s901|apply` | 1 | restore_config | approved | human:Qzx985 | -2442.5 | 30 | — | — | — |
| 102 | `h-conc-s901|undo` | 1 | restore_config | approved | human:Qzx985 | -2442.5 | 30 | — | — | — |
| 103 | `h-conc-s901|apply` | 2 | restore_config | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 104 | `h-conc-s901|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 105 | `h-conc-s901|apply` | 3 | restore_config | observed | agent:s6 | 81.0 | 30 | — | 225.0 / 703.0 / 230.0 | pass |
| 106 | `h-conc-s901|apply` | 4 | restore_config | undone | agent:s6 | 81.0 | — | undo | — | — |
| 107 | `h-conc-s901|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 225.0 / 703.0 / 230.0 | pass |
| 108 | `h-arrival-s901|apply` | 0 | resize_capacity | proposed | agent:s6 | -2597.3 | — | — | — | — |
| 109 | `h-arrival-s901|undo` | 0 | restore_config | proposed | agent:s6 | -2597.3 | — | — | — | — |
| 110 | `h-arrival-s901|apply` | 1 | resize_capacity | approved | human:Qzx985 | -2597.3 | 30 | — | — | — |
| 111 | `h-arrival-s901|undo` | 1 | restore_config | approved | human:Qzx985 | -2597.3 | 30 | — | — | — |
| 112 | `h-arrival-s901|apply` | 2 | resize_capacity | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 113 | `h-arrival-s901|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 114 | `h-arrival-s901|apply` | 3 | resize_capacity | observed | agent:s6 | 81.0 | 30 | — | 223.6 / 883.3 / 279.1 | fail |
| 115 | `h-arrival-s901|apply` | 4 | resize_capacity | undone | agent:s6 | 81.0 | — | undo | — | — |
| 116 | `h-arrival-s901|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 223.6 / 883.3 / 279.1 | fail |
| 117 | `h-len-s901|apply` | 0 | isolate_long | proposed | agent:s6 | -2761.0 | — | — | — | — |
| 118 | `h-len-s901|undo` | 0 | restore_config | proposed | agent:s6 | -2761.0 | — | — | — | — |
| 119 | `h-len-s901|apply` | 1 | isolate_long | approved | human:Qzx985 | -2761.0 | 30 | — | — | — |
| 120 | `h-len-s901|undo` | 1 | restore_config | approved | human:Qzx985 | -2761.0 | 30 | — | — | — |
| 121 | `h-len-s901|apply` | 2 | isolate_long | executed | agent:s6 | 51.0 | 30 | — | — | — |
| 122 | `h-len-s901|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | 30 | — | — | — |
| 123 | `h-len-s901|apply` | 3 | isolate_long | observed | agent:s6 | 81.0 | 30 | — | 225.7 / 663.6 / 675.9 | fail |
| 124 | `h-len-s901|apply` | 4 | isolate_long | undone | agent:s6 | 81.0 | — | undo | — | — |
| 125 | `h-len-s901|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | 30 | — | 225.7 / 663.6 / 675.9 | fail |

> 30 行 `approved` 全部是 `human:Qzx985`：24 行属 S6 的 `a-*` 组（该阶段由 agent 代记，见 `S8-corrections.md` C-1），6 行属 S7 的 `h-*` 组（本人敲）。

