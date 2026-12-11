# 附录 E　完整调查记录（三个事件）

> 由 `scripts/s8_export.py` 现算生成。每个案例按任务书要求给：**原始输入 → 工具查询 → 支持判断的记录 → 执行的操作 → 最终状态**。
>
> 查询用只读 SQL，全部可复制重跑；`load_t0_ns` 取自 `runs`，时间一律换成相对秒。

## 案例 1　`f-conc-s102`：记录不足的误诊：首报落在 w4，主证据已过期

**为什么选它**：这是 G5 唯一的「证据不足」案例。事件本身是真事件（并发上限确实下调了），但诊断给出的根因是空的——要看清楚是**哪一条记录缺了**。

### 1. 原始输入

- manifest：`conf/runs/f-conc-s102.yaml`，sha256 `1265c6a159863be7…`，git `fc4cc822`，git_dirty=0
- 关键字段（**诊断程序读不到带 `start_s` 的相位**，那等于 onset）：

```yaml
run_id: f-conc-s102
policy: fcfs
seed: 102
  prompt_mix: short
  arrival_rate_rps: 2.67
  duration_s: 90.0
  max_tokens: 64
  long_ratio: 0.0
  discard_start_s: 6.0
  max_wait_ms: 50
  batch_target: 8
```

- 真值（只在 `eval/ground_truth/f-conc-s102.json`）：`fault_class=f-conc`，`fault_onset_s=45.0`，`window_s=15.0`
- 注入形状：`{"phases": [{"start_s": 0.0, "arrival_rate_rps": 2.67, "prompt_mix": "short"}], "config_changes": [{"at_s": 45.0, "key": "max_num_seqs", "value": 8}]}`

### 2. 工具查询（只读 SQL，可复制重跑）

**本 run 的事件头行**

```sql
select count(*) from incidents where run_id='f-conc-s102' and merged_into is null
```

`count(*)=2`

**本 run 的请求计数与失败分列**

```sql
select count(*) n, sum(status='success') ok, sum(status='rejected') rej, sum(status='timeout') tmo, sum(status='client_overflow') ovf from requests where run_id='f-conc-s102'
```

`n=231, ok=231, rej=0, tmo=0, ovf=0`

**事件列表（窗末相对秒）**

```sql
select incident_id, rule_name, window_end_ns, observed_value, threshold, merged_into from incidents where run_id='f-conc-s102' order by window_end_ns
```

- `w004` service_queue_wait_p95_high w_end=81.0s 观测=434.0 阈值=200 并入=—
- `w004` short_ttft_p95_breach w_end=81.0s 观测=516.1 阈值=350 并入=—

### 3. 支持判断的记录

- 事件 `w004` / 规则 `service_queue_wait_p95_high`：`primary_cause=None`，conf=None
  - ranked 前 3：`arrival_surge=0.20`；`concurrency_limit_drop=0.20`；`batch_tail_effect=0.20`
  - 首选根因起作用的 term：`len_flat`=0.0；`config_flat`=True
- 事件 `w004` / 规则 `short_ttft_p95_breach`：`primary_cause=None`，conf=None
  - ranked 前 3：`arrival_surge=0.20`；`concurrency_limit_drop=0.20`；`batch_tail_effect=0.20`
  - 首选根因起作用的 term：`len_flat`=0.0；`config_flat`=True

### 4. 执行的操作

无（该 run 不是处置组）

### 5. 最终状态

- 请求终态：success=231
- 事件：头行 2 个，其中根因为空 2 条——**这就是「证据不足」的落点**：事件判对了，归因给不出首选根因。

## 案例 2　`a-conc-s103`：一条完整的处置链：提案 → 人工批准 → 执行 → 观察 → 撤销

**为什么选它**：全项目唯一一条走完 `apply → observed → undo → observed` 的链，G6 的四段数据就出自这里。

### 1. 原始输入

- manifest：`conf/runs/a-conc-s103.yaml`，sha256 `ae48e1ae90d51bc8…`，git `385f1465`，git_dirty=0
- 关键字段（**诊断程序读不到带 `start_s` 的相位**，那等于 onset）：

```yaml
run_id: a-conc-s103
policy: fcfs
seed: 103
  prompt_mix: short
  arrival_rate_rps: 2.67
  duration_s: 111
  max_tokens: 64
  long_ratio: 0.0
  discard_start_s: 6
  max_wait_ms: 50
  batch_target: 8
```

- 真值（只在 `eval/ground_truth/a-conc-s103.json`）：`fault_class=a-conc`，`fault_onset_s=21.0`，`window_s=15.0`
- 注入形状：`{"phases": [{"start_s": 0.0, "arrival_rate_rps": 2.67, "prompt_mix": "short"}], "config_changes": [{"at_s": 21.0, "key": "max_num_seqs", "value": 8}]}`

### 2. 工具查询（只读 SQL，可复制重跑）

**本 run 的事件头行**

```sql
select count(*) from incidents where run_id='a-conc-s103' and merged_into is null
```

`count(*)=4`

**本 run 的请求计数与失败分列**

```sql
select count(*) n, sum(status='success') ok, sum(status='rejected') rej, sum(status='timeout') tmo, sum(status='client_overflow') ovf from requests where run_id='a-conc-s103'
```

`n=324, ok=324, rej=0, tmo=0, ovf=0`

**事件列表（窗末相对秒）**

```sql
select incident_id, rule_name, window_end_ns, observed_value, threshold, merged_into from incidents where run_id='a-conc-s103' order by window_end_ns
```

- `w001` service_queue_wait_p95_high w_end=36.0s 观测=516.4 阈值=200 并入=—
- `w001` short_ttft_p95_breach w_end=36.0s 观测=612.2 阈值=350 并入=—
- `w002` service_queue_wait_p95_high w_end=51.0s 观测=1348.1 阈值=200 并入=w001
- `w002` short_ttft_p95_breach w_end=51.0s 观测=1597.9 阈值=350 并入=w001
- `w005` service_queue_wait_p95_high w_end=96.0s 观测=1206.8 阈值=200 并入=—
- `w005` short_ttft_p95_breach w_end=96.0s 观测=1369.0 阈值=350 并入=—
- `w006` service_queue_wait_p95_high w_end=111.0s 观测=943.8 阈值=200 并入=w005
- `w006` short_ttft_p95_breach w_end=111.0s 观测=1080.9 阈值=350 并入=w005

### 3. 支持判断的记录

**该 run 有 `incidents`、没有 `diagnoses`**：事件检测跑了，归因没跑。S6/S7 的判据只用事件级越线窗，不需要首选根因——「空表不等于没错，等于没判过」在这里的具体含义就是这一句。

### 4. 执行的操作

| action_id | seq | 动作 | 状态 | actor | t s | 撤销自 | 结果 |
|---|---|---|---|---|---|---|---|
| `a-conc-s103|apply` | 0 | restore_config | proposed | agent:s6 | 运行前 | — | `{}` |
| `a-conc-s103|undo` | 0 | restore_config | proposed | agent:s6 | 运行前 | — | `{}` |
| `a-conc-s103|apply` | 1 | restore_config | approved | human:Qzx985 | 运行前 | — | `{}` |
| `a-conc-s103|undo` | 1 | restore_config | approved | human:Qzx985 | 运行前 | — | `{}` |
| `a-conc-s103|apply` | 2 | restore_config | executed | agent:s6 | 51.0 | — | `{}` |
| `a-conc-s103|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | — | `{}` |
| `a-conc-s103|apply` | 3 | restore_config | observed | agent:s6 | 81.0 | — | `{"p95_baseline_ms": 224.2, "p95_fault_ms": 1171.4, "p95_after_ms": 232.4}` |
| `a-conc-s103|apply` | 4 | restore_config | undone | agent:s6 | 81.0 | undo | `{}` |
| `a-conc-s103|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | — | `{"p95_baseline_ms": 224.2, "p95_fault_ms": 1171.4, "p95_after_ms": 1212.7}` |

> `|undo` 那几行的 `verdict` 是**整体判定**（含效果那条），不是撤销那一项的判定；撤销段的实测 p95 见 §5。这是 S7 记下的日志歧义（账本字段没错）。

### 5. 最终状态

- 请求终态：success=324
- 事件：头行 4 个，其中根因为空 0 条。

## 案例 3　`h-arrival-s901`：holdout 挂掉的那一组：动作成立、撤销成立、效果不成立

**为什么选它**：G7 是被这一组单独挂掉的（effect 偏 24.8%）。调查记录要能让人自己复核这个 24.8%。

### 1. 原始输入

- manifest：`conf/runs/h-arrival-s901.yaml`，sha256 `6bcd6fd6167575ed…`，git `a24320df`，git_dirty=0
- 关键字段（**诊断程序读不到带 `start_s` 的相位**，那等于 onset）：

```yaml
run_id: h-arrival-s901
policy: fcfs
seed: 901
  prompt_mix: short
  arrival_rate_rps: 1.7
  duration_s: 111
  max_tokens: 64
  long_ratio: 0
  discard_start_s: 6
  max_wait_ms: 50
  batch_target: 8
judgement_spec_version: 2
```

- 真值（只在 `eval/ground_truth/h-arrival-s901.json`）：`fault_class=a-arrival`，`fault_onset_s=21.0`，`window_s=15.0`
- 注入形状：`{"phases": [{"start_s": 0.0, "arrival_rate_rps": 1.7, "prompt_mix": "short"}, {"start_s": 21.0, "arrival_rate_rps": 3.5, "prompt_mix": "short"}], "config_changes": [{"at_s": 0.5, "key": "max_num_seqs", "value": 10}]}`

### 2. 工具查询（只读 SQL，可复制重跑）

**本 run 的事件头行**

```sql
select count(*) from incidents where run_id='h-arrival-s901' and merged_into is null
```

`count(*)=4`

**本 run 的请求计数与失败分列**

```sql
select count(*) n, sum(status='success') ok, sum(status='rejected') rej, sum(status='timeout') tmo, sum(status='client_overflow') ovf from requests where run_id='h-arrival-s901'
```

`n=343, ok=343, rej=0, tmo=0, ovf=0`

**事件列表（窗末相对秒）**

```sql
select incident_id, rule_name, window_end_ns, observed_value, threshold, merged_into from incidents where run_id='h-arrival-s901' order by window_end_ns
```

- `w002` service_queue_wait_p95_high w_end=51.0s 观测=955.4 阈值=200 并入=—
- `w002` short_ttft_p95_breach w_end=51.0s 观测=1114.8 阈值=350 并入=—
- `w005` service_queue_wait_p95_high w_end=96.0s 观测=893.0 阈值=200 并入=—
- `w005` short_ttft_p95_breach w_end=96.0s 观测=1081.2 阈值=350 并入=—
- `w006` service_queue_wait_p95_high w_end=111.0s 观测=503.4 阈值=200 并入=w005
- `w006` short_ttft_p95_breach w_end=111.0s 观测=638.4 阈值=350 并入=w005

### 3. 支持判断的记录

**该 run 有 `incidents`、没有 `diagnoses`**：事件检测跑了，归因没跑。S6/S7 的判据只用事件级越线窗，不需要首选根因——「空表不等于没错，等于没判过」在这里的具体含义就是这一句。

### 4. 执行的操作

| action_id | seq | 动作 | 状态 | actor | t s | 撤销自 | 结果 |
|---|---|---|---|---|---|---|---|
| `h-arrival-s901|apply` | 0 | resize_capacity | proposed | agent:s6 | 运行前 | — | `{}` |
| `h-arrival-s901|undo` | 0 | restore_config | proposed | agent:s6 | 运行前 | — | `{}` |
| `h-arrival-s901|apply` | 1 | resize_capacity | approved | human:Qzx985 | 运行前 | — | `{}` |
| `h-arrival-s901|undo` | 1 | restore_config | approved | human:Qzx985 | 运行前 | — | `{}` |
| `h-arrival-s901|apply` | 2 | resize_capacity | executed | agent:s6 | 51.0 | — | `{}` |
| `h-arrival-s901|undo` | 2 | restore_config | executed | agent:s6 | 81.0 | — | `{}` |
| `h-arrival-s901|apply` | 3 | resize_capacity | observed | agent:s6 | 81.0 | — | `{"p95_baseline_ms": 223.6, "p95_fault_ms": 883.3, "p95_after_ms": 279.1, "verdict": "fail", "fail_mode": null, "offset_pct": 24.8}` |
| `h-arrival-s901|apply` | 4 | resize_capacity | undone | agent:s6 | 81.0 | undo | `{}` |
| `h-arrival-s901|undo` | 3 | restore_config | observed | agent:s6 | 111.0 | — | `{"p95_baseline_ms": 223.6, "p95_fault_ms": 883.3, "p95_after_ms": 279.1, "verdict": "fail", "fail_mode": null, "offset_pct": 24.8}` |

> `|undo` 那几行的 `verdict` 是**整体判定**（含效果那条），不是撤销那一项的判定；撤销段的实测 p95 见 §5。这是 S7 记下的日志歧义（账本字段没错）。

### 5. 最终状态

- 判据 v2 判定：**fail**（fail_mode=None）
  - baseline：223.6 ms（n=20）
  - fault：883.3 ms（n=104）
  - after：279.1 ms（n=96）
  - undo：638.4 ms（n=48）
  - effect：offset 24.8% （容差 15.0%）→ **fail**
- 越线窗：{'baseline': 0, 'fault': 1, 'after': 0, 'undo': 2}

---

## 复核说明

上面每个数字都能按「§2 的 SQL + §1 的 manifest 哈希」重算。若与本报告的正文有出入，**以本附录的库内值为准**，并记入 `docs/reports/S8-corrections.md`。
