# S4 阶段报告 — 故障与规则：三类注入、阈值诊断、事件合并、MTTD

- 报告日期：2026-12-10
- 阶段：S4（11 天计划中的 D5）
- 门禁：**G4**
- 对应计划：`PLAN.md` §4 G4 / §5 S4 六项 / §6 矩阵 / §7 口径
- 决策记录：`docs/adr/0005-s4-alert-thresholds-and-fault-injection.md`（D-22~D-29）
- 预注册：`conf/slo_v2.yaml`（已由 v3 取代）、`conf/slo_v3.yaml`（正式数据前 commit）
- 交付物索引：`conf/slo_v3.yaml`、`conf/runs/f-*.yaml`（9 份）、`eval/ground_truth/f-*.json`（9 份）、
  `eval/s4_mttd.py`、`scripts/{inject_fault,s4_diagnose,s4_verify_inject,s4_verify_diag}.py`

> 本文只记录**已经测到的东西**。拿不到的量写进 §8，不估算、不补 0。

---

## 1. 一句话结论

链路从零建起来了：三类故障各自可重放（`make replay` 3/3 OK）、9 组正式 run 全部 100% success、
45 条告警合并成 19 个事件、**1,366 个 request_id 全部能 join 回 `requests`**、
MTTD 出数（6 / 21 / 36 s）、误报出数（两条规则各 0/15 与 0~1/18）。

**但有两个必须一起读的数字：**

1. `short.ttft` 的误报虽然 0/18，**余量只剩 +1%**（故障前窗最大 346.1 ms，阈值 350）。
2. `service.queue_wait` 的误报是 **1/18（5.6%）**，且那一次发生在故障前 24 秒
   （`f-len-s102` w0：202.3 ms vs 阈值 200）。**这是真实的误报，不是可忽略的边角。**

## 2. S4 要回答的问题与答案

| 问题 | 答案 | 证据 |
|---|---|---|
| 三类故障能注入吗 | 能。`f-arrival`/`f-len` 换负载相位，`f-conc` 热改组批器上限 | §4.1、§4.3 |
| 可重放吗 | 能。同 seed 重建序列指纹一致，三组 REPLAY OK | §5 |
| 能检出吗 | 9/9 检出，两条延迟规则都报 | §4.2 |
| 告警能指到 request_id 吗 | 能。1,366 个 id 全部 join 到，0 缺失 | §4.4 |
| MTTD 有多长 | 6 / 21 / 36 s（按 seed 散开），`detector_lag` 恒 0 | §4.2 |
| 误报率多少 | ttft 0/18、queue 1/18；跨 run 基线两条都是 0/15 | §4.2 |
| `error_rate` 规则有用吗 | **本轮一次没响**。9 组全部零超时零拒绝 | §4.2 |

## 3. 交付物

### 3.1 代码

| 路径 | 内容 |
|---|---|
| `scripts/inject_fault.py` | 三类故障 → 中性调度（manifest）+ 类别标签（ground truth） |
| `src/p1/diag/rules.py` | 窗口切分 → 判据计算 → incident → 事件合并 → 证据可 join 校验 |
| `src/p1/service/batcher.py` | `set_max_num_seqs()`（热改，含两条防死状态约束） |
| `src/p1/service/app.py` | `POST /admin/limit`（默认 403） |
| `src/p1/run.py` | `workload.phases` / `config_changes` 解析与执行；`apply_config_changes()` |
| `src/p1/observe/{writer,db}.py` | `IncidentRow` + 6 类契约校验；`insert_incidents` / `clear_incidents` / `config_change_row` |
| `eval/s4_mttd.py` | MTTD 与误报出数（唯一读 ground truth 的地方） |
| `scripts/s4_verify_{inject,diag}.py` | 25 + 29 项自检，接进 `make test` |

### 3.2 配置（预注册）

| 路径 | 内容 |
|---|---|
| `conf/slo_v3.yaml` | 三条阈值（TTFT 350 / service queue_wait 200 / error_rate 1%）、检测口径、故障强度、误报基线 |
| `conf/runs/f-{arrival,len,conc}-s{101,102,103}.yaml` | 9 份正式 manifest（只含中性调度） |
| `eval/ground_truth/f-*.json` | 9 份标签（类别、onset、强度规则） |

## 4. 实测结果

### 4.1 故障注入与运行

| 类 | 到达率变化 / 其余 | 9 组请求数 | 结果 |
|---|---|---|---|
| `f-arrival` | 2.67 → 6.0 rps（45 s 起） | 400 / 348 / 390 | 全 success |
| `f-len` | short → mixed（长请求 50%，45 s 起） | 250 / 233 / 236 | 全 success |
| `f-conc` | 组批器上限 15 → 8（45 s 起） | 236 / 216 / 253 | 全 success |

**9 组全部 100% success、零 rejected / 零 timeout / 零 client_overflow。**
热改执行延迟：+10.3 / +7.0 / +13.5 ms（计划 45 s），三组都返回 `degraded_to_serial=true`
——上限 8 恰等于 `batch_target=8`，组批器要等全部槽空才发车（ADR §5 caveat）。

### 4.2 检出与 MTTD

`onset_to_detect = detected_at − fault_onset`（真实 MTTD）；`detector_lag` 恒 0（窗口关闭即评估）。

| 故障类 | seed | 首报窗口观测值（ttft / queue） | MTTD（两条规则相同） |
|---|---|---|---|
| `f-arrival` | 101 | 1673.5 / 1398.5 | **6 s** |
| | 102 | 1699.6 / 1336.4 | **21 s** |
| | 103 | 2505.0 / 2253.7 | **6 s** |
| `f-len` | 101 | 528.6 / 441.3 | **6 s** |
| | 102 | 416.3 / 1199.7 | **21 s** |
| | 103 | 385.8 / 378.6 | **21 s** |
| `f-conc` | 101 | 396.6 / 315.1 | **6 s** |
| | 102 | 516.1 / 434.0 | **36 s** |
| | 103 | 1628.2 / 1375.3 | **6 s** |

**9/9 检出。** 每类 3 个 seed 的散点：arrival 6/6/21、len 6/6/21、conc 6/6/36（min/med/max）。
不再像 pilot 那样三类都等于 6 s —— 正式数据的 seed 差异把 MTTD 拉开了，这是 pilot 阶段
（每类只有 1 个 seed）看不到的。

**误报**（分母 = 正常整窗，残窗不计）：

| 来源 | 窗数 | `short.ttft>350` | `service.queue>200` | `error_rate>1%` |
|---|---|---|---|---|
| 跨 run 正常（S3 三组） | 15 | 0（最大 238.2，余量 +32%） | 0（最大 129.8，+35%） | 0 |
| 故障前段（9 组 × 2 窗） | 18 | **0**（最大 346.1，**余量 +1%**） | **1（5.6%）**，202.3，**−1%** | 0 |

那一次误报在 `f-len-s102` 的 w0（[6,21)，完全在 onset 前）：short 346.1、queue 202.3，
两个判据同时贴线。同一 run 的 w1 立刻回落到 239 / 148。
**它不是"规则写错了"，是这个 run 的早期基线比别的 run 热。**

`error_rate_high`：**9 组一次没响**。最慢的一条请求仍在 120 s 超时线内，
所以"过载"没有转化成"丢弃"。报告只能写"该规则在本轮强度下未被激活"，
不许写成"没有可用性问题"。

### 4.3 事件合并

45 条告警 → 19 个事件（26 条标 `merged_into` 指向本事件首条）。
每类都出现过"跨 onset 的窗口连到下一个窗口"的连续告警，合并逻辑把它们收成一个事件；
`f-len-s102` 是唯一出现**三段**的（w0 误报独立成事件、w2 起另起一个），
说明合并只认"窗口相邻"，误报不会被吞进真事件里 —— 这正是想要的行为。

### 4.4 证据可追溯

9 组 evidence 里共 **1,366 个 request_id，全部能在 `requests` 表 join 到，0 缺失**。
窗口倒挂 0、`detected_at` 早于窗末 0、`merged_into` 指向异常 0。
`grep` 检查：`src/p1/diag/` 与 `src/p1/agent/` 里没有 `root_cause` / `label` / `is_holdout` 字段名。

## 5. 验收

| 项 | 结果 |
|---|---|
| `make accept RUN_ID=<9 组>` | **9/9 全 10/10 PASS** |
| `scripts/s2_check_boundary.py --run-id <9 组>` | **9/9 PASS**（含 `f-conc` 降上限之后） |
| `make replay`（arrival-s101 / len-s102 / conc-s103） | **3/3 REPLAY OK** |
| `make test` | **126/126** |
| 组批器自检 | **71/71**（S2/S3 的 63 + 热改 8） |
| `eval/s4_mttd.py` | 出数正常，见 §4.2 |

> 修了一个验收工具缺陷：`s1_accept.py` 重建序列时没带 `phases`，导致 6 组 phased run
> 的 G1-1 假失败（`f-conc` 单相位所以通过）。这是工具的问题，不是数据的问题——
> 但如果不查就当成"数据坏了"，会白扔 6 组 run。

## 6. 决策记录

| # | 决策 | 一句话理由 | 详见 |
|---|---|---|---|
| D-22 | 阈值重注册到 `slo_v2`，engine 规则退役 | 引擎侧 queue_wait 实测 p95 ≤1.5 ms，50 ms 阈值永不触发 | ADR §1–2 |
| D-23 | 检测窗口 15 s 非重叠 | W=10/15/20/30 在干净 run 上误报都是 0，缩短窗口零代价 | ADR §3 |
| D-24 | 中途切换，三类共用 short@2.67 基座 | 整段异常没有故障发生时刻，MTTD 会变成检测器延迟 | ADR §4 |
| D-25 | `f-conc` 改服务侧并发上限，不改引擎参数 | 重启会污染成功率分母，与"过载造成的失败"分不开 | ADR §5 |
| D-26 | MTTD 双口径；`fault_onset` 只进 `eval/ground_truth/` | `detector_lag` 恒 0 不是成绩；真实 MTTD 要 onset | ADR §6 |
| D-27 | manifest 写中性调度，类别只进 ground truth | `make run` 走 `src/p1/run.py`，不在 `eval/` 下（B.12） | ADR §10 |
| D-28 | `detected_at_ns = window_end_ns` | 不能用 `now_ns()`：per-VM 单调钟，重启归零 | ADR §11 |
| D-29 | v2 的 TTFT 阈值口径错了 → v3（250→350） | 250 是整段 p95 阈值，却用在 15 s 窗上，4/4 pilot 误报 | ADR §13 |

## 7. 踩过的坑与修法

| # | 现象 | 根因 | 修法 |
|---|---|---|---|
| 1 | 4/4 个 pilot 在故障前 9 秒报警 | v2 把整段 run 的 p95 阈值用在 15 s 窗上（方差差一个量级） | 出 v3，阈值 250→350，口径解耦 |
| 2 | `f-arrival@4.0` 故障段与正常分不开 | short 负载容量高于 4.0，故障根本没成立 | pilot 定档到 6.0 |
| 3 | 6 组 phased run 的 G1-1 假失败 | `s1_accept.py` 重建序列没带 `phases` | 补 `phases=man.phases` |
| 4 | `clear_incidents` 撞 FOREIGN KEY | `merged_into` 自引用 + ON DELETE RESTRICT | 两步删（先删被合并行） |
| 5 | manifest 头注释写了故障类别 | 注释对解析器不可见，但 `conf/` 是预注册物证 | 断言扩到最终文本（豁免 run_id 行） |
| 6 | `make run` 拒未提交的 manifest | guard-conf 连未跟踪文件也算脏（陷阱 5） | pilot 也先 commit |
| 7 | shell 循环变量被吃掉（3 次） | Git Bash → wsl.exe 中间层展开 `$var`（陷阱 10） | 写死路径，或把循环放进 `.sh` 文件再执行 |

## 8. known_gaps

1. **误报不是 0，余量不是安全垫。** `service.queue_wait` 实测 1/18 误报（202.3 vs 200），
   `short.ttft` 最大 346.1 vs 350（+1%）。**两个阈值都贴线**。
   这意味着 S7 holdout 上大概率会复现误报，甚至更多。不许把本次的 0/15 当成"规则很稳"。
2. **`error_rate_high` 全程未激活。** 9 组零超时，这条规则只证明了"没坏到丢请求"，
   没证明它能用。要把"过载→丢弃"这条链跑通，得把强度提到出现 timeout，
   而那会让成功率分母被失败污染（B.9 的口径问题重新出现）。
3. **MTTD 的分辨率就是 15 s。** 6/21/36 三个值都是 15 s 的整数倍减 9（6=51−45）。
   真实的"故障到发现"落在 (0, 15] 之间被量化成 6，没有更细的信息。
4. **`f-conc` 的机制不是纯粹的"并发减半"。** 8 == `batch_target`，组批器退化为锁步串行批。
   报告里只能这样描述，不能说成"引擎 max_seq 降到 8"或"并发减半"。
5. **`run_id` 前缀泄漏类别**（`f-arrival-*`）。诊断程序不得据 run_id 分支；
   S5 误诊评估要按 run_id 盲化。这是残余泄漏，无法在 PLAN §6 命名规则下消除。
6. **`f-len` 的部分窗口 short 样本不足。** 故障段 short 每窗 21–27 条，个别窗 <20 判"判不了"
   （`f-len-s103` 残窗 n=16）。此时主信号是 `service.queue_wait`（不分长短类）。
7. **正常基线仍是单 seed。** 跨 run 基线三组都是 seed 101，`n-s102/n-s103` 未跑。
   误报率的跨 run 分量只反映"不同配置"，不反映"不同 seed"。
8. **两台机器/两次开机的时间戳不可比。** `detected_at_ns = window_end_ns` 规避了这个问题，
   但也意味着"检测延迟"这个量在本项目里没有独立观测值。

## 9. 复现方式

```bash
cd /mnt/d/AIOps

# 1) 纯 CPU 自检（约 3 分钟）
make test                                              # 126 项
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py   # 71 项

# 2) 重建某一组的序列（不占 GPU，验证"可重放"）
make replay MANIFEST=conf/runs/f-arrival-s101.yaml

# 3) 重新诊断（读库，不占 GPU）
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s4_diagnose.py --run-id f-arrival-s101
PYTHONPATH=src ~/.venvs/p1/bin/python eval/s4_mttd.py

# 4) 重跑某一组（run_id 已占，会被拒——这是预期行为）
make run MANIFEST=conf/runs/f-arrival-s101.yaml
```

## 10. 对后续阶段的影响

| 阶段 | S4 留给它的东西 |
|---|---|
| S5 | 三类故障的 baseline 与 onset 已就位；`service.queue_wait` 是主信号、`short.ttft` 是次信号，归因时要能分开写。误报的 1 个案例（`f-len-s102` w0）可直接当"误诊素材" |
| S6 | `config_changes` 表 + `/admin/limit` 就是处置动作的现成落点；`action` 是既有的 `source` 枚举值 |
| S7 | holdout 要覆盖"阈值贴线"这个风险：`s901` 上很可能出现误报，预注册时要先声明怎么处理 |
| S8 | §4.2 的 MTTD 散点表与 §4.3 的合并表可直接做图；§7 第 1–2 条是现成的"真实踩坑"素材 |

## 11. 下一步

G4 的六项判据都有数了。合入 main 之前需要确认：
`make test` 126/126、`make accept` 9/9、`make replay` 3/3 全绿 —— 已达。
剩下的是 S5：协变量归因、首选根因排序、混叠对照。
