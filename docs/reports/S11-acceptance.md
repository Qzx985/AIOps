# S11 最终验收清单（2026-12-15）

- 对象：`D:/AIOps` 分支 `s10`（合并到 `main` 后推送）；S8 `freeze`=795faf2，S10 `freeze3`=bcadc08
- 结论：**工程验收通过；研究目标部分达成**（G6/G7 仍未通过，S10 未补齐；不写“三项已补齐”）

| 检查 | 命令 | 结果 |
|---|---|---|
| 自检 | `make test` | **296/296 PASS**，退出 0（12 个脚本） |
| 闭环验收 | `make accept RUN_ID=a-conc-s103` | **10/10 PASS**，G1 PASS |
| 序列重放 | `make replay MANIFEST=...` × f-arrival-s101 / f-len-s102 / f-conc-s103 | **3/3 REPLAY OK** |
| S9 补充 | `make s9` | 退出 0；S9 表为 2026-12-14 快照（已从 git 保留，避免 S10 数据覆盖） |
| S7 holdout | `make eval` | **2/4 pass / 2 fail**，G7 FAIL，退出 1（预期） |
| S10 G6 | `eval/s10_score.py --set g6` | **5/9 pass**，NOT_MEASURED，退出 2 |
| S10 G7 | `eval/s10_score.py --set g7` | **5/11 pass**，NOT_MEASURED，退出 2 |
| S10 对齐 | `eval/s10_align.py` | **32.9% > 25%** FAIL，退出 1 |

## 修复记录（本轮验收发现）

1. `eval/s7_score.py` 原默认扫全部 `h-*`，被 S10 的 904/905、915–917 污染成 15 组；
   已固定 `S7_HOLDOUT` 四组 901，`make eval` 恢复 2/4。
2. `src/p1/agent/execute.py` 运行期 `observe` 曾固定加载 v3；已改为按 spec_version 加载
   （S10 912–922 的 observed 行仍为 v3，官方 v4 分数由 `s10_score.py` 从原始 requests 现算）。
3. `Makefile report` 不再用当前库重画 S8 图/重导 S8 表（会带入 S10 pilot），只同步 S11 报告。

## 终版状态

- 主实验/检测/归因：通过；混叠 16.3% 未过。
- G6：未通过（S10 v4 5/9 NOT_MEASURED）；G7：未通过（旧 2/4，S10 5/11）；对齐 32.9% 未过。
- S10 候选：conc=3.0、burst=4.3、len=A（机制层，TTFT 未恢复）；arrival 四轮无稳定档，停止。
- v5 未 freeze；最终报告见 `报告.md` / `docs/reports/S11-final-report.md`。
