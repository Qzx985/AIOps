# 附录 B　各程序可读字段（注入 / 诊断 / 评测）

> 任务书要求"标明故障注入程序、诊断程序和评测程序各能读取哪些字段"。
> 一句话：**三份程序读三份不同的东西**，边界由「文件位置 + 断言 + 负向测试」三层保证，
> 不是靠自觉。对应 `AGENT.md` B.12（根因标签只供评测）与 D-27。

---

## §1 一张表

| 程序 | 入口 | 能读 | 明确不能读 | 一旦读错的后果 |
|---|---|---|---|---|
| **注入** | `scripts/inject_fault.py` | `conf/slo_v3.yaml::injection`（类别 → "相位/配置变更" 的翻译表）；已提交的 manifest 模板 | 无（它是唯一能同时看到两边的程序） | 类别一旦写进 manifest，诊断等于在读答案 |
| **负载器 / 服务 / 组批器** | `src/p1/loadgen/open.py`、`src/p1/service/app.py`、`src/p1/service/batcher.py` | manifest 的 `workload`（**含 `phases`**） | `eval/ground_truth/` | 相位是"换载"，执行侧本来就必须知道；读真值则会按类别改行为 |
| **诊断** | `src/p1/diag/rules.py`、`attrib.py`、`rank.py` | `requests`、`batches`、`config_changes`、`incidents`、`runs` 的 6 列：`run_id / policy / duration_s / discard_start_s / load_t0_ns / prompt_mix / arrival_rate_rps` | ① `runs` 的 manifest `phases`（`start_s` 就是 onset）② `eval/ground_truth/` 任何内容 ③ `run_id` 的字符串前缀用于分支 | ①② 等于直接读答案；③ 见 §3 的残余泄漏 |
| **智能体** | `src/p1/agent/{instruct,propose,gate,execute}.py` | `diagnoses`（首选根因 + 置信度 + ranked）、`incidents`、`actions` | `eval/ground_truth/` | 提案会"恰好"总是对，G6 的实验就没意义了 |
| **评测** | `eval/s4_mttd.py`、`eval/s5_score.py`、`eval/s7_score.py` | 全库 + `eval/ground_truth/` | —（它是唯一被允许 join 真值的） | 只读，不写库、不改 conf；`s7_score.py` 没有 `--write` 参数 |

**同一份数据，两种可见性**：`config_changes` 表对诊断可见（真实运维里改配置本来就看得见），
而"这次改动属于哪类故障"只写在 `eval/ground_truth/`。这是 D-27 的核心：
**把"发生了什么"和"这是哪类故障"分开存**。

---

## §2 被明确排除的字段

| 字段 | 为什么不给诊断 |
|---|---|
| `manifest.workload.phases[1].start_s` | 它**就是** `fault_onset_s`。给了它，MTTD 恒为 0 |
| `manifest.workload.phases[1].prompt_mix` | `f-len` 的类别指纹（mixed 就是故障态） |
| `ground_truth.fault_class` | 类别标签本身 |
| `ground_truth.injected.config_changes[].at_s` | 与 `phases.start_s` 同源 |
| `runs.arrival_rate_rps` | 只给**基座**值（如 2.67），相位值（→6.0）不给；否则"到达率涨了"是抄答案 |
| `incidents.fault_onset_ns` | 该列**不存在**。`incidents` 里只有 `window_start/end_ns` 与 `detected_at_ns` |

---

## §3 强制机制（不是靠约定）

| 机制 | 位置 | 验证 |
|---|---|---|
| 标签只写进 `eval/ground_truth/` | `scripts/inject_fault.py::write_manifest` / `write_truth` 分成两个函数，manifest 侧 `notes` 只写"第 N 秒负载/配置发生变化" | `make test` 里的 `s4_verify_inject.py` 25 项，含 `assert_no_label_leak` |
| **负向测试** | `scripts/s4_verify_inject.py` 故意往 manifest 里塞一处类别文本，检测器必须抓到 | "负向测试：故意写入类别后检测器能抓到（断言不是摆设）" |
| 诊断的可读表写死在 conf | `conf/s5.yaml::attribution.readable_tables / readable_runs_columns / forbidden_inputs` | `s5_verify_attrib.py` 23 项 |
| 判据程序无写入口 | `eval/s7_score.py` 只有 `--json` / `--selftest` / `--run-id` / `--prefix`，**没有 `--write`** | `s6_rejudge.py` 同样"永不提供 `--write`" |

---

## §4 残余泄漏：`run_id` 的前缀（未消除，如实记）

`f-arrival-s101` 这个名字本身就点明类别，而 `runs.run_id` 必然被诊断读到。PLAN §6 的命名规则不能改，
holdout 的 `-s901` 有同类问题。缓解只有两条：诊断代码**不得据前缀分支**（人工审查 + 代码里没有这条路径），
S5 的误诊评估按 `case-<sha1(run_id)[:8]>` 盲化（`conf/s5.yaml::evaluation.attribution.blinding`）。

**这条没消除，只被削弱。** 本报告 §7 缺口里应当带着它。
