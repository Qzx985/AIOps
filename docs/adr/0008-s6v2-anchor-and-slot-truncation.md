# ADR 0008 — S6 判据 v2：把锚从「故障段」换成「基线」，以及等槽截断

- 日期：2026-12-10
- 状态：已生效（`conf/s6_v2.yaml` 已 commit；**v1 一字未改**）
- 相关：`PLAN.md` §4 G6 / §5 S6、`AGENT.md` B.10 / B.15、`docs/reports/S6-stage-report.md` §5.2 §5.3 §5.4、
  `docs/handoff/S7-handoff.md` §3 P0/P1
- 配置：`conf/s6_v2.yaml`（新增，`supersedes: conf/s6.yaml`，`applies_to: new_runs_only`）
- 代码：`src/p1/agent/judge.py`（判据纯函数）、`src/p1/agent/execute.py::_observe_v2`、
  `src/p1/service/batcher.py::_other_side_waiting`、`scripts/s6_rejudge.py`（只读复判）

本文记录三项决定（D-40~D-42）与一条**在实现中发现的判据漏洞**（D-43 记法，非决策）。
背景：G6 未过，三条理由中两条是判据缺陷、一条是实现形态错误（S6 报告 §5）。

---

## 1. D-40 判据的锚改为 baseline，fault 退出分母

**事实**（本轮从 `artifacts/obs/p1.db` 经 `execute.segment_p95 → timing.pct` 重算，
与 S6 报告逐位吻合）：

| run | base | fault | after | undo | after 相对 base | undo/base | v1 撤销回归（相对 fault） |
|---|---|---|---|---|---|---|---|
| a-conc-s101 | 229.1 | 509.5 | 227.8 | 654.1 | −0.6% | 2.86× | 24.9% 过 |
| a-conc-s103 | 224.2 | 1171.4 | 232.4 | 1212.7 | +3.7% | 5.41× | 3.5% 过 |
| a-arrival-p17 | 221.8 | 754.1 | 230.6 | 1018.1 | +4.0% | 4.59× | 29.8% **不过** |
| a-arrival-p32 | 216.4 | 488.4 | 231.2 | 708.3 | +6.8% | 3.27× | 36.8% **不过** |

两条读法，一条稳定一条不稳，差别只在分母：

- **baseline 稳**：216.4–229.2，极差 5.8%；
- **fault 不稳**：fault/base 在 2.22×–5.22× 之间，跨 run 差 2.4 倍。

分母不稳，比值就不稳 —— 这就是 v1 的"降幅百分比差 24.9 pp"与"撤销回归 2/4 越线"
的共同成因，而不是处置本身不稳定。**处置后的绝对水平在四条 run 里是 227.8–232.4（极差 2.0%）。**

决定：

```
故障成立   p95(fault) >= max(350, 1.5 × p95(baseline))      绝对线下限 + 相对线下限
处置有效   |p95(after) − p95(baseline)| / p95(baseline) <= 10%
可复现     两 seed 各自过判据，且 after 绝对 p95 相对差 <= 10%
```

`fault` 从此只出现在"故障成不成立"这一条里，**再不当任何分母**。
相对 fault 的降幅与回归一律降为附录（`conf/s6_v2.yaml::judgement.reproducibility.appendix_only`）。

容差 10% 的依据不是拍的：实测最坏 6.8%（p32）→ 留 1.47× 余量；
不取 5% 是因为 baseline 自身的跨 run 极差就是 5.8%，5% 的门槛比噪声还小。

> **"回到基线"本身即效果**，不必再要求"降幅 ≥ X%"：
> fault_valid 已先证明故障把 P95 抬到 1.5×base 以上，after 回到 base±10% 就意味着
> 抬升被消掉了。降幅是被推出来的，不是被判出来的。

## 2. D-41 撤销判据：回到故障态 + 告警**重现**（v1 的 second 删掉）

v1 的 `judgement.undo.second` 写的是"撤销后不再新发 incident"，与 D-37 自相矛盾：
撤销 = 回到故障态，告警本来就该回来。实测正是"w1 报 → w3/w4 静默 → w5/w6 又报"。

决定（两条缺一不可）：

```
p95(undo) >= 1.5 × p95(baseline)      ← 与 fault_valid 的 rel_floor 同一个数，不是巧合
undo 段越线窗数 >= 1                   ← 重现才是撤销生效的证据
```

`undo/base` 实测 2.86×–5.41×，1.5× 留 1.9× 余量。

## 3. D-42 isolate_long 走「等槽时截断本批」，槽位分区后置

拍板依据不是"改动小"，是**已有数据反对先做分区**：
`a-len-p4` 把长批限到 4 个槽（等价于软性槽位分区），结果是短排队 1919→1801（几乎没动）、
长排队 3337→6457（明显恶化）。在阻塞未修的前提下做分区，等于重跑 a-len-p4。

修法（`batcher.py`）：

```
空槽 > 0 且**另一侧有请求在等** → 按当前空槽数截断本批，余下按 FIFO 退回 pending 队首
否则                          → 原样等够 need 个槽
```

**"另一侧有活"这个条件是必须的**：无条件截断等于废掉 `batch_target` ——
空槽 1 个就发 1 条，`batch_target=8` 的"等够 8 个槽"永远走不到，批大小退回 S2 的 1.03，
而 batch_target 是 ADR 0004 D-18 预注册的容量/延迟权衡。
隔离关闭时 `_other_side_waiting()` 恒 False，**本改动对既有 run 的行为一字不变**
（`make accept a-conc-s103` 10/10、`s2_check_boundary` PASS 已复核）。

## 4. 附：实现中发现的两个问题（不是决策，但比决策更值钱）

### 4.1 事件判据数「越线窗」，不能数「事件头」

第一版 v2 用事件头数（`merged_into IS NULL`）判"处置段静默"，是错的。
S4 的事件合并会把相邻窗按 `event_key` 并进同一条链，于是"一直在越线"可以表现为
"事件头数 = 0"：`a-len-p3` 的 w3/w4 实测 2201 / 1349 ms，两个窗都在越线，
但告警被并进了 w01 的事件，处置段头数是 0。

**这恰好指向"处置有效"的方向** —— 与 S6 §5.1 那条"内存里算的数会恰好支持你的结论"
同一类错误，只是这次的偏差藏在合并逻辑里。改为 `COUNT(DISTINCT window_start_ns)`。
反例已固化为用例（`s6_verify_judge.py` §3b：同一份数据，数头放过、数窗拦下）。

### 4.2 五个处置 run 的 incidents 表从来没写过

`a-arrival-*` / `a-len-*` 从没跑过 `s4_diagnose`，所以 v1 的第二条撤销判据
在这 5 组上不是"没成立"，而是"**没法判**"。本轮补跑 `--write`（离线、确定性派生、
不占 GPU；`requests/batches/config_changes/actions` 一字未动），并在 v2 里把
"必须先诊断"写成前置条件：缺数据记 `fail_mode=not_measured`，**不许坍缩成 FAIL**。

## 5. 边界：v2 不给历史数据翻案

G6 的结论按 **v1** 判据冻结为「不通过」——三条理由都是既成事实。
`conf/s6_v2.yaml` 是在看过这 4 组之后写的，所以：

- 它**只对新数据生效**（`applies_to: new_runs_only`）；
- 附录复判（`scripts/s6_rejudge.py`，只读、永不提供 `--write`）只作证据，
  必须写明"4 个点不构成独立验证，真正的检验是 S7 holdout"；
- 拿它回头改判 S6 已跑数据 = "跑完数据改阈值"（C 红线）。

## 6. 未解决

1. **可复现只有 conc 一类有真正的两 seed 证据**（101/103，after 相对差 2.0%）；
   arrival 只有两档 pilot（阶跃高度不同，不是同配置两 seed）；len 无正式数据。
2. **同 run 内相邻窗的噪声底仍未实测**（v1 的 15% 门槛就是从这里推的，不是量的）。
3. `isolate_long` 修复后**还没有跑过任何新数据** —— 边界性质已在 CPU 侧复核，
   但"等槽截断是否真的把短排队拉回来"只有 GPU 上跑一组 a-len 才知道。
4. `a-conc` 第二 seed 是 103 而非预注册的 102（s102 死于实现缺陷、零数据）。
