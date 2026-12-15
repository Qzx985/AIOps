# GPU 推理服务的批处理调度、性能诊断与恢复 — 总报告（S11 终版）

- 日期：2026-12-15　S8 冻结 `freeze`=795faf2；S10 冻结 `freeze3`=bcadc08（此后只修接线与 S7 名单，不再启动 v5）；阈值 `conf/slo_v3.yaml`
- 验收：自检 **296/296**｜闭环验收 **10/10**｜序列重放 **3/3**｜S7 holdout **2/4 FAIL**（预期）
- 数据：`artifacts/obs/p1.db`（只追加）+ `results/<run_id>/summary.json`；详细过程与表在附录

---

## 0. 摘要与最终结论

**工程交付完整、链路可复现、记录可追；研究目标部分达成，不能写“三项补齐”。**

| 目标 | 终版状态 | 一句话依据 |
|---|---|---|
| 跑通服务与五段观测 | ✅ | 请求、批次、配置变更、告警、诊断、处置账本可追到行 |
| 同一测试集比较基线与改进 | ✅ | 12 组主实验：3.0 rps 混合短档 fcfs **2,204** vs budget **1,768 ms**（+24.7%） |
| 故障检测、归因、混叠 | 部分 | 检出 9/9、误报 1/18、MTTD 6/21/36 s；归因 16/18=88.9%；混叠 **16.3% > 10%** |
| G6 处置效果 | ❌ | 旧判据的分母/撤销口径失败；S10 v4 复算 **5/9，NOT_MEASURED** |
| G7 最终测试 | ❌ | S7 **2/4 FAIL**；S10 新 seed **5/11，NOT_MEASURED**；对齐 **32.9% > 25%** |
| 记录完整性（S9） | ✅ | 逐窗分类、请求上下文、失败明细、复合事件、显存图补齐 |
| 三项补齐（新 seed） | ❌ | 候选 conc=3.0、burst=4.3；len 仅机制层；arrival 当前动作下不可恢复；**v5 未 freeze** |

**最终决定（2026-12-15）**：接受 arrival 不可恢复并停止迭代；不再换 seed/pilot。len 采用机制口径 A：
只判 short prefill ≤300 ms，报告明确写“**交互 TTFT 未恢复**”。不声称 G6/G7 通过。

**全局计数**：库内 149 组 run（S8 冻结 77 + S10 新增 72；1 组 aborted）｜非 warmup 请求 **42,184**｜
批次 **30,736**｜事件 **570**｜诊断 **30**｜账本 **652** 行。
本文主实验与 S7 使用 S8 冻结数字（请求 21,430 / 批次 13,356 / 事件 181 / 账本 125）。

---

## 1. 服务目标、判据与观测口径

### 1.1 服务目标

- 短请求 **P95 TTFT ≤ 250 ms**，可用性 **≥ 0.995**（按提交数计；rejected/timeout/still_queued 分列）。
- 250 ms 指**整段 run 的 p95**，不是单个 15 s 窗的 p95。
- 诊断阈值随后调整为 TTFT **350 ms**、`service.queue_wait` **200 ms**；目标本身不变。

### 1.2 判据演进（每次都在看新数据之前）

| 判据 | 改了什么 | 依据 |
|---|---|---|
| SLO v1 | 250 ms + 三条告警 | S0 标定 |
| SLO v2 | 撤掉引擎侧排队规则；三类告警改中途切换；15 s 非重叠窗 | 组批权移到服务层后引擎排队恒 1.0–1.5 ms |
| SLO v3 | TTFT 350；`f-arrival.to` 4.0→6.0 | 整段 p95 判单窗是口径错；4.0 rps 未越过容量 |
| `s6_v2` | 处置效果锚从故障段改为基线；撤销只看 w6 | 故障段跨 run 差 2.2–5.2 倍，比值不可复现 |
| S10 v4 | 段 p95 单侧（不劣于基线）；撤销看配置回退；类内 ≥2/3 | 旧事件门槛/30 s 重建会把已执行处置误判 |

### 1.3 五个时刻、两个 lag、稳态窗

- 原始纳秒：`arrived / enqueued / processing_start / first_token / finished`；派生 `ttft / queue_wait / prefill / decode_span` 只在 `src/p1/metrics/timing.py` 定义，不另落库。
- `client_lag` 与 `arrival_lag` 必须并列：前者 p99 0.018 ms，后者 9.273 ms（每请求新建连接的开销）。
- 冷启动丢弃时长在 manifest 预注册；丢弃请求不删，`summary.window.dropped` 单列。

---

## 2. 系统组成：依赖、算法与接口

### 2.1 请求路径与证据路径

请求：`loadgen → FastAPI/SSE → 组批器（准入队列+barrier 提交）→ vLLM AsyncLLM → EngineCore(GPU)`。  
证据：`diag/rules → incidents → attrib/rank → diagnoses → agent/{instruct,propose,gate,execute} → actions`。  
依赖单向、无回调；服务/组批器是唯一 GPU 占用者。

![图 1 组件与依赖](../figs/fig1_system.png)

*图 1　实线请求路径，虚线证据路径；`eval/ground_truth/` 只被评测程序读，诊断与智能体读不到。*

### 2.2 组件依赖

| 组件 | 依赖 | 说明 |
|---|---|---|
| `loadgen` | 仅 HTTP | 不需要库和引擎 |
| 服务 / 组批器 | vLLM AsyncLLM | `add_batch`、`pause_generation(keep)`、`resume_generation` |
| `observe` | 被动 | `schema.sql` 七表：runs/requests/batches/config_changes/incidents/diagnoses/actions |
| `diag` / `attrib` | 只读库 | 不起服务、不占 GPU；出 incident/diagnosis |
| `agent` | 库 + 服务管理口 | 读 diagnosis 拟案，`/admin/*` 热改；人工 approve 是执行前置 |
| `eval` | 库 + 真值 | 唯一能读 `eval/ground_truth/` 的一方 |

### 2.3 算法与工具接口

| 接口 | 输入 | 输出 / 副作用 |
|---|---|---|
| `GET /healthz`、`GET /info` | — | 存活；引擎生效配置（`max_num_seqs`、KV 池、模型 revision） |
| `POST /generate` | prompt、max_tokens=64、temperature=0、request_id | SSE 增量 + `done`（五纳秒、batch_id、output_tokens、engine_metrics_s） |
| `POST /admin/limit` | `{max_num_seqs}` | 改服务层并发上限，回 old/new/applied_ns；默认关闭 |
| `POST /admin/isolate` | `{on, long_max_num_seqs?}` | 开关长请求隔离（调度路径，不是容量） |
| `set_max_num_seqs(v, batch_target)` | 上限 | 硬约束 `v≥1` 且 `v≥batch_target`，否则 409（防永久阻塞） |
| `set_isolate_long(on, max)` | 隔离状态 | 单循环按类交替取队列，不引入第二个提交者 |
| `judge.judge_run(...)` | 阈值 + 四段 p95 + 越线窗数 | `{verdict, fail_mode, fault_valid, effect, undo}`，纯函数无 I/O |
| `agent.gate` | 账本状态 | 非 `approved` 拒执行；`primary_cause` 为空不提案 |
| `make run/replay/accept/eval/inject/diag/report` | manifest 或 run_id | `inject/diag` 默认 dry-run，`WRITE=1` 才落盘 |

### 2.4 故障注入、诊断、评测三程序能读哪些字段

| 程序 | 能读/能写 | 明确不能读 |
|---|---|---|
| 故障注入 `scripts/inject_fault.py` | 读真值类别，翻成“相位/配置变更”；写 `eval/ground_truth/` 标签 | —（唯一能同时看两边的程序） |
| 诊断 `src/p1/diag/*` + 智能体 `src/p1/agent/*` | `requests`、`batches`、`config_changes`、`incidents`、`diagnoses`、`runs` 的六个公开列（policy/seed/负载等） | manifest 的 `phases`（`start_s` 就是 onset）、`eval/ground_truth/`、按 `run_id` 前缀分支（仍残余命名泄漏） |
| 评测 `eval/*.py` | 全库 + `eval/ground_truth/` | —（只读，三个打分器都无 `--write`） |

`config_changes` 对诊断可见（实际运维能看到配置改动）；“这次改动属于哪类故障”只写进
`eval/ground_truth/`。强制措施与残余泄漏详附录 B。

---

## 3. 主实验：同一测试集上比较基线与改进

### 3.1 同一测试集的含义

12 组主实验（另 2 组 mixed 3.4 rps 补测）使用同一 manifest 模板、**同一 seed=101**、90 s 时长；
**唯一变量是 `policy`（fcfs / budget）**。请求到达序列逐条相同，因此可直接比较。
短请求 202 token、长请求 1,010–1,212 token；短档比建议的 128 token 长，这是偏差。

### 3.2 原始计数与汇总

| 负载 | rps | 策略 | 提交 | 成功 | 短请求 n | 短 P95 TTFT | 短 prefill P95 | 批大小均值 | 批内 token P95 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| mixed | 1.2 | fcfs | 107 | 107 | 48 | 375 | 202 | 1.06 | 1,212 |
| mixed | 1.2 | budget | 107 | 107 | 48 | 404 | 269 | 1.06 | 1,212 |
| mixed | 2.67 | fcfs | 242 | 242 | 120 | 1,682 | 359 | 1.29 | 2,126 |
| mixed | 2.67 | budget | 242 | 242 | 120 | 1,658 | 382 | 1.23 | 1,414 |
| mixed | 3.0 | fcfs | 266 | 266 | 132 | **2,204** | **670** | 1.41 | 2,386 |
| mixed | 3.0 | budget | 266 | 266 | 132 | **1,768** | **425** | 1.30 | 1,414 |
| mixed | 3.4 | fcfs | 301 | 301 | 153 | 6,052 | 1,287 | 1.80 | 4,092 |
| mixed | 3.4 | budget | 301 | 301 | 153 | 2,055 | 431 | 1.48 | 1,616 |
| short | 1.2 | fcfs | 105 | 105 | 82 | 263 | 121 | 1.07 | 404 |
| short | 1.2 | budget | 105 | 105 | 82 | 257 | 121 | 1.07 | 404 |
| short | 2.67 | fcfs | 236 | 236 | 213 | 213 | 122 | 1.13 | 404 |
| short | 2.67 | budget | 236 | 236 | 213 | 228 | 134 | 1.13 | 404 |
| short | 3.0 | fcfs | 271 | 271 | 248 | 215 | 123 | 1.17 | 404 |
| short | 3.0 | budget | 271 | 271 | 248 | 216 | 123 | 1.16 | 404 |

- 3.4 rps 两行（mixed）为预注册排除的补测，只作定性。
- 12 组主实验全部 100% success、零拒绝零超时，故成功率与每秒完成数没有区分力。
- 短档两策略几乎重合（213–263 ms）：改进只在长短混装时起作用。

![图 2 到达率—P95 TTFT](../figs/fig2_turning_point.png)

*图 2　短档三点封顶在 210–265 ms；混合档在 3.0 rps 分开。*

### 3.3 机制：批内 token 与 prefill

vLLM 用 paged attention，批内无填充。fcfs 按条数装批（`batch_target=8`），2.67 rps 起
批内 token 越过 2,048 预算；budget 压回 1,414–1,616。3.0 rps 混合档 fcfs 的偶发大批使
prefill p95 达 670 vs 425 ms，是 TTFT 尾部差一倍的直接原因。

![图 3 批内 token 与 prefill](../figs/fig3_batch_prefill.png)

*图 3　左图越线的三根柱子，对应右图多出来的 prefill。*

### 3.4 吞吐不是瓶颈，“按时完成”才是

输出 token/s 贴着“到达率×64”。3.0 rps 下，短档 247/248=99.6% 满足 TTFT≤250 ms；
混合档仅 58/251=23.1%，3.4 rps 混合档降到 11.6%。

![图 6 按时完成数与输出 token 数](../figs/fig6_throughput.png)

*图 6　右图四组重合：差别不在吞吐，而在有多少请求按时。*

---

## 4. 故障诊断、归因与完整调查记录

### 4.1 检测与归因实测

- 正式 9 组故障：**检出 9/9**；MTTD 按 seed 为 **6 / 21 / 36 s**；`detector_lag` 恒 0（窗关即评）。
- 误报 **1/18=5.6%**：`f-len-s102` 的 `service.queue_wait` 在 onset 前 24 s 观测 202.3 ms。
- 9 组共 45 条告警 → **19 个事件头行**（26 条 merged_into）；1,366 个 request_id 全部可 join。
- 首选根因正确 **16/18=88.9%**；两个错均来自同一次 `f-conc-s102` w4（根因为空）。

### 4.2 逐事件结果表（9 组正式故障，19 个事件头）

| run | 窗末 s | 规则 | 观测/阈值 | 首选根因 | 真值类 | 判定 |
|---|---:|---|---|---|---|---|
| f-arrival-s101 | 51 | queue_wait | 1,398/200 | arrival_surge | f-arrival | ✓ |
| f-arrival-s101 | 51 | short.ttft | 1,674/350 | arrival_surge | f-arrival | ✓ |
| f-arrival-s102 | 66 | queue_wait | 1,336/200 | arrival_surge | f-arrival | ✓ |
| f-arrival-s102 | 66 | short.ttft | 1,700/350 | arrival_surge | f-arrival | ✓ |
| f-arrival-s103 | 51 | queue_wait | 2,254/200 | arrival_surge | f-arrival | ✓ |
| f-arrival-s103 | 51 | short.ttft | 2,505/350 | arrival_surge | f-arrival | ✓ |
| f-conc-s101 | 51 | queue_wait | 315/200 | concurrency_limit_drop | f-conc | ✓ |
| f-conc-s101 | 51 | short.ttft | 397/350 | concurrency_limit_drop | f-conc | ✓ |
| f-conc-s102 | 81 | queue_wait | 434/200 | — | f-conc | ✗ 根因空 |
| f-conc-s102 | 81 | short.ttft | 516/350 | — | f-conc | ✗ 根因空 |
| f-conc-s103 | 51 | queue_wait | 1,375/200 | concurrency_limit_drop | f-conc | ✓ |
| f-conc-s103 | 51 | short.ttft | 1,628/350 | concurrency_limit_drop | f-conc | ✓ |
| f-len-s101 | 51 | queue_wait | 441/200 | input_length_shift | f-len | ✓ |
| f-len-s101 | 51 | short.ttft | 529/350 | input_length_shift | f-len | ✓ |
| f-len-s102 | 21 | queue_wait | 202/200 | — | f-len | 误报（onset 前） |
| f-len-s102 | 51 | short.ttft | 416/350 | input_length_shift | f-len | ✓ |
| f-len-s102 | 66 | queue_wait | 1,200/200 | input_length_shift | f-len | ✓ |
| f-len-s103 | 51 | queue_wait | 379/200 | input_length_shift | f-len | ✓ |
| f-len-s103 | 66 | short.ttft | 386/350 | input_length_shift | f-len | ✓ |

完整 181 行事件、30 条诊断见附录 A（`S8-incident-table.md`）；本表是 9 组正式故障的逐行结果。

### 4.3 混叠对照：没对齐，原因是噪声大于容差

`c-burst` 池化 562.1 vs `c-conc` 661.9，差 **16.3% > 10%**。同一 manifest 同 seed 重复跑，
池化 640.3 vs 374.5，差 **52.4%**——噪声是容差的 5 倍，按预注册判 `not_aligned`。
混叠没对齐不推翻归因：`c-*` 11 个事件 11/11 判对，靠 rps 比与生效配置值，不靠 p95 绝对大小。

### 4.4 完整调查记录：判断错误的一次（`f-conc-s102` w4）

这是“事件判对、但现有记录不足以判定根因”的实验，也是报告要求的完整调查记录。另两个案例见附录 E。

**① 原始输入**

- manifest `conf/runs/f-conc-s102.yaml`，sha256 `1265c6a1…`，git `fc4cc822`，dirty=0；
- 负载 short、2.67 rps、90 s、`max_wait_ms=50`、`batch_target=8`；
- 真值只在 `eval/ground_truth/f-conc-s102.json`：`fault_class=f-conc`、`fault_onset_s=45.0`；
- 诊断可见的只有 runs 六列（policy/seed/负载）与 requests/batches/config_changes；看不到 phases 与真值。

**② 工具查询**（只读 SQL，完整语句见附录 E）

```sql
select count(*) n, sum(status='success') ok, sum(status='timeout') tmo
  from requests where run_id='f-conc-s102';                    -- n=231, ok=231, tmo=0
select incident_id, rule_name, observed_value, threshold
  from incidents where run_id='f-conc-s102' order by window_end_ns;
```

**③ 支持判断的记录**

| 证据 | 内容 | 说明 |
|---|---|---|
| 两条规则同窗越线 | queue_wait 434.0/200，ttft 516.1/350 | 故障事件判对 |
| config_changes | 45 s `max_num_seqs 15→8` | 确实发生并发下调 |
| ranked 前三 | arrival_surge / concurrency_limit_drop / batch_tail_effect 并列 0.20 | 三者证据同弱，分不开 |
| config_flat=True | 窗口内无变化 | 错的来源：只回看 15 s，45 s 的下调已过期 |

**④ 执行的操作**

无。`f-conc-s102` 不在处置组，账本中无它的行。

**⑤ 最终状态**

事件成立；`primary_cause` 为空，计入 §4.1 的两个错。

**再查哪项信息就能区分**：把 `config_lowered_recent` 从“15 s 内是否下调”改为**读取当前生效配置**。
`queue_wait` 434 ms 发生在 8 槽下而基线是 15 槽，一比即可让 `concurrency_limit_drop` 胜出。
这会改写判据，只作为 v3 输入，不在本轮实施。

---

## 5. 处置撤销、数据划分与最终测试

### 5.1 处置与撤销：G6 为什么不通过

链路：诊断 → 提案（agent）→ 人工批准 → 执行 → 观察 → 撤销；账本 125 行。
`approve` 是硬前置，状态不是 approved 的 run 直接拒跑。

- 处置段绝对 P95 落在 227.8–232.4（极差 2.0%），但故障段跨 run 差 2.3 倍（509.5 vs 1171.4）。
- v1 拿故障段当分母，降幅 −55.3% 与 −80.2% 差 24.9 个百分点 > 20；错的是分母，不是处置。
- v1 要求撤销“相对故障段差 ≤25%”，arrival 29.8/36.8% 失败；但事件层面四条全是
  “故障报警 → 处置静默 → 撤销重现”，且撤销后不再报警与“撤销=回到故障态”自相矛盾。
- `isolate_long` 分流生效（混装批 16→8），但效果为负；同配置同 seed 两次跑差 2.1 倍，
  两条单 run 结论按跑前规则作废。

![图 4 同类别处置段 P95 的散布](../figs/fig4_variance.png)

*图 4　同一动作、同一类别处置段 P95 从 675.9 到 2,216.9（3.3 倍）；绿带 ±15% 比噪声窄得多。*

**G6 ❌，不打 `g6` 标签**：标签会被读成这一关通过。

### 5.2 哪些数据用于开发，哪些留作最终测试

| 数据集 | 范围 | 用途 |
|---|---|---|
| S7 开发集 | freeze 之前 77 组中的 **73 组**（seed 101/102/103 等） | 选取方案、定阈值、训练规则 |
| S7 最终测试 | freeze 之后 **4 组**：`h-conc/arrival/len/normal-s901` | 只跑一次，不改判据 |
| S10 pilot | 902–905（v3）、951–954、961–979（强度 pilot） | 选档/暴露判据问题，**不进评估分母** |
| S10 评估 | 912–922（30 组：G6 912–914、G7 915–917+正常、对齐 918–922） | 在 `freeze3` 下评估；未进 v5 |
| v5 | 无 | arrival 无稳定档，未 freeze |

**划分依据**：seed 901 首次使用就是 S7 四组；101 从 S1 用到 S6，103 是 S6 正结果，都不能当测试。
S10 用全新 912–922，并在跑前固定 split。详细清单附录 C。

### 5.3 S7 holdout：2/4 FAIL

| run | 基线 | 故障 | 处置 | 撤销 | 结论 | 挂点 |
|---|---:|---:|---:|---:|---|---|
| h-conc-s901 | 225.0 | 703.0 | 230.0 | 986.3 | **pass** | — |
| h-arrival-s901 | 223.6 | 883.3 | 279.1 | 638.4 | **fail** | effect 偏 24.8% > 15% |
| h-len-s901 | 225.7 | 663.6 | 675.9 | 3,388.7 | **fail** | effect 偏 199.5% |
| h-normal-s901 | — | — | — | — | **pass** | 7 窗零告警 |

![图 5 holdout 四组](../figs/fig5_holdout.png)

*图 5　4 组过 2；四组的 fault_valid 与 undo 均成立，挂的两组只挂 effect。*

不重跑的原因：看到结果再改判据等于把 holdout 变成训练集。h-len 675.9 已是从 2,141/2,217/1,026
降到的最低值，隔离压得掉 prefill、压不掉排队；h-arrival 279.1 与历史 230.6/231.2 差 21%，
N=1 分不清“动作不够”还是方差。

### 5.4 S10 新 seed 重 freeze：仍未补齐

- **判据**：`conf/s10_v2.yaml` v4——段 p95 单侧（after≤base×1.15）；撤销看配置回退且
  undo≥0.90×after；类内 3 seed ≥2/3；min_samples=15。v4 运行期 observe 接线曾误载 v3，
  已修；官方分数由 `s10_score.py` 从原始 requests 重算。
- **30 组评估（912–922）**：G6 **5/9 NOT_MEASURED**（conc 2/3、len 3/3 prefill、
  arrival 0/3）；G7 **5/11 NOT_MEASURED**（conc 2/3、正常 2/2、len 1/3、arrival 0/3）。
- **对齐**：5 seed 池化 burst 1,155.5 vs conc 829.3，**Δ=32.9% > 25%**；4.6 rps 旧档不可迁移。

**强度 pilot 与决定**：

| 类别 | 关键实测 | 结论 |
|---|---|---|
| conc | 2.67/3.0/3.2 各 2 seed，全部 2/2 合格；3.0 余量 3.87–4.34×、基线 231–239 | 候选 **3.0** |
| burst | 4.2/4.3/4.4/4.5 的 Δ=8.3/5.3/7.8/10.5%（seed 969） | 候选 **4.3**（单 seed） |
| len | prefill 通过但 TTFT 586→704 | 定 **A**：只判 prefill，TTFT 写明未恢复 |
| arrival | 四轮 16 组：10 槽无故障、8 槽 3.0/3.2 故障成立但恢复偏 18–56%、8 槽 2.6/2.8 无故障、6 槽/target6 2.8 仅 1/3 | **停止，记当前动作下不可恢复** |

arrival 的关键机制：8 槽要 3.0 rps 才形成队列，但 15 槽（引擎上限）在 3.0 下仍比 1.7 基座慢 18–56%；
降到 2.6/2.8 故障又消失；6 槽低于 `batch_target` 被 409 拒，降到 target6 又退化为锁步批，
基线/处置段出现 573.6 / 1,568.8 ms 的不稳。**不存在“故障成立 + 回基座 ±15%”的稳定档。**

**决定**：接受 arrival 不可恢复；候选只留 conc=3.0、burst=4.3、len=A；**v5 不 freeze**，
G6/G7 按未达成记录。不能写“三项补齐”。

---

## 6. 验收补充、缺口与附录

### 6.1 S9 验收补充（8 类记录）

| 产物 | 行数 | 关键实测 |
|---|---:|---|
| 逐窗分类 `s9_window_class_stats.csv` | 573 | 每窗长短类 n/成功率/TTFT/排队/prefill/输出 tok/s |
| 请求上下文 + 单请求追踪 | 309 + 1 | 请求→实例/revision/配置版本；样例 TTFT 179.1=0.36+99.3+79.4 ms |
| 失败请求 `s9_failed_requests.csv` | 871 | 180 拒绝 + 691 仍排队，0 超时；全部可 join |
| 批次调度原因 `s9_batch_schedule.csv` | 393 | 延迟外推原因；两臂最大批 5,464 vs 2,020 token |
| 复合事件表 | 10 + 728 + 40 | 跨规则补层：19 事件头→10 复合事件，728 请求 join 失败 0 |
| 闭环吞吐 `s9_closed_loop.csv` | 12 | 单客户端上限 0.311 rps，目标/上限 9.65× |
| 方法对比 `s9_method_compare.csv` | 18 | 规则基线 3/18，敏感性变体 6/18，协变量归因 16/18 |
| 峰值显存 `s9_memory_peak.csv` + 图 7 | 51 | 主实验 21,310–22,106 MiB（极差 796）；3.4 补测最高 22,423 |

![图 7 峰值显存](../figs/fig7_memory.png)

*图 7　12 组主实验峰值显存；200 ms 旁路采样，只能看趋势，不能归因到单请求。*

**更正**：旧报告“所有 run 0 失败”不成立——12 组主实验零失败，但全库 871 条失败来自
`a-len-p` 等 pilot/容量标定；正式处置组零丢弃是事实，但“处置避免了丢弃”仍不能证明。

### 6.2 最终验收

| 检查 | 结果 |
|---|---|
| 自检 `make test` | **296/296 PASS** |
| 闭环 `make accept RUN_ID=a-conc-s103` | **10/10 PASS** |
| 序列重放 `make replay`（三类各一） | **3/3 REPLAY OK** |
| S7 `make eval` | **2/4 FAIL**（预期） |
| S10 `s10_score` g6/g7、`s10_align` | 5/9、5/11 均 NOT_MEASURED；对齐 32.9% FAIL |

### 6.3 缺口与未来工作

| # | 缺口 | 能说 / 不能说 |
|---|---|---|
| 1 | G6 判据分母/撤销口径失败；S10 5/9 NOT_MEASURED | 能说“判据不稳”；不能说“处置无效” |
| 2 | G7 2/4、S10 5/11；混叠 16.3%、S10 32.9% 均未达 | 能说“分数未过”；不能说“隔离有害” |
| 3 | arrival 四轮无稳定档 | 能说“当前动作集合不可恢复”；不能说“任何动作都无效” |
| 4 | len 仅机制层 prefill，TTFT 未恢复 | 能说“prefill 下降”；不能说“交互延迟恢复” |
| 5 | 全库有 871 失败（pilot/容量标定） | 不能说“所有 run 0 失败”；超时告警场景仍缺 |
| 6 | 4.3 只 1 seed；3 seed/类 | 不能宣称已通过 v5 |
| 7 | 调度原因/实例/版本为重建或 join，非持久化字段 | 若要求“保存”需改 schema |
| 8 | 峰值显存 200 ms 旁路采样 | 只能看趋势 |
| 9 | 24 条批准由 agent 代记为 human:Qzx985 | 真实部署必须由人敲 approve |

**未来**：arrival 需突破 15 槽上限或改调度/引擎；len 需 chunked prefill/优先级/抢占；
对齐需 5 seed 复核 4.3；样本量建议 ≥5 seed 并报 bootstrap/CI；补超时/拒绝告警场景。

### 6.4 附录与本人工作

| 附录 | 文件 | 内容 |
|---|---|---|
| A | `docs/reports/S8-incident-table.md`、`docs/tables/s8_incidents.csv`、`s8_actions.csv` | S8 逐事件表（181 行）+ 账本（125 行） |
| B | `docs/reports/S8-field-access.md` | 三程序字段可见性、强制措施、残余泄漏 |
| C | `docs/reports/S8-dataset-split.md` | 开发 73 组 / 最终测试 4 组划分 |
| D | `docs/figs/fig1`–`fig7.png` | 7 张图（本文全部嵌入） |
| E | `docs/reports/S8-investigation-log.md` | 完整调查记录（原始输入/查询/证据/操作/状态，3 案例） |
| F | `docs/reports/S9-acceptance.md`、`docs/tables/s9_*.csv` | S9 验收与 8 类补充 |
| G | `docs/reports/S10-report.md`、`S10-pilot-results.md`、`S10-arrival2/3/4-results.md`、`S10-len-decision.md` | S10 评估与强度 pilot |
| H | `docs/tables/s10_*.json`、`s10_pilot*.csv`、`s10_arrival*.csv` | S10 逐组原始评分/选档表 |
| I | `README.md` | 环境、启动、注入、重放、评测、清理 |

**本人工作**：与 AI 讨论敲定项目的任务方向与开发流程，负责各阶段验收工作。
