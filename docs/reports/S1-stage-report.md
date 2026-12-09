# S1 阶段报告 — 正常闭环：观测库、负载器与 G1

- 报告日期：2026-12-09
- 阶段：S1（11 天计划中的 D2）
- 门禁：**G1 通过**，tag `g1`（提交 `552716d`）
- 对应计划：`PLAN.md` §4 / §5 S1 八项
- 决策记录：`docs/adr/0002-s1-observation-protocol.md`（D-14 / D-15）；环境类见 `docs/adr/0001`
- 交付物索引：代码 `src/p1/{observe,loadgen,metrics,run.py}`；结果 `results/n-s101/`

> 本文只记录**已经测到的东西**。拿不到的量写在 §8 `known_gaps`，不估算、不补 0。
> 每个数字都能追到 §3.3 的某个脚本产物、库里的某一行，或某个 commit。

---

## 1. 一句话结论

搭起了"一条命令起停"的闭环：按 manifest 起服务、发 212 条可重放的泊松请求、五段原始时间戳落进 SQLite、summary 从库里重算。
同 seed 序列 hash 可复现（`46ce2dd7…`），`client_lag` P99 **1.171 ms**（门槛 5 ms），短请求 P95 TTFT **211.5 ms**（预注册 SLO 250 ms，PASS）。
**S1 暴露的三个真问题都已定量并处理**：开环冷启动堆积（3.1–3.5 s 的 5 条 487–700 ms）、`asyncio.sleep` 最多晚醒 ~7 ms 导致自旋窗口失效、关停顺序错误制造假故障日志。

## 2. S1 要回答的问题与答案

| 问题 | 答案 | 证据 |
|---|---|---|
| 观测能落库并被重算吗 | 能。213 行（212 + 1 warmup），五段零 NULL，summary 每个数都能从库里复算 | `results/n-s101/summary.json`、`artifacts/obs/p1.db` |
| 同 seed 能重放吗 | 能。重建计划 hash `46ce2dd72b992314…` 与记录逐位一致 | `make replay` |
| 客户端发得准吗 | 准。`client_lag` p50 0.037 / p99 1.171 ms，且是**自旋 10 ms** 之后的结果 | §4.3 |
| 一条命令能起停吗 | 能。`make run` 28.21 s 起服务 → 61.3 s 负载 → 停服务；关停路径另用 smoke 验证 3.3 s、0 ERROR（n-s101 当时跑的还是旧关停代码，日志留有一条假故障，见 §7） | `artifacts/logs/s1_run/run-n-s101.log`、`smoke-shutdown.service.log` |
| 统计口径对不对 | 对。分母=提交数、失败分列、warmup 剔除、窗口 kept+dropped=总数 | `make accept` 10/10 |
| 冷启动那段算不算数 | 不算稳态。它由 `max_num_seqs/λ` 决定，规则已预注册（D-14） | §4.4 |

## 3. 交付物

### 3.1 代码

| 路径 | 作用 |
|---|---|
| `src/p1/observe/schema.sql` | 7 张表，**只存原始量**；STRICT + 外键 + 状态枚举；账本只追加触发器（schema v2） |
| `src/p1/observe/db.py` | 连接（WAL / 外键 / busy_timeout）、版本闸与 v1→v2 加法迁移、整批写事务 |
| `src/p1/observe/writer.py` | provenance（commit + conf 哈希 + 脏标记）、`RunSpec` / `RequestRow`、SSE 契约校验 |
| `src/p1/loadgen/open.py` | 正式 open-loop 负载器：计划先行、泊松间隔、长短两档池、自旋到点、`client_overflow` 独立状态 |
| `src/p1/run.py` | 一条命令跑一个 run：闸门 → 起服务 → warmup → 发车 → 落库 → summary；含 `--replay` / `--resummary` |
| `src/p1/metrics/timing.py` | **指标唯一定义处**：五段、派生量、`client_lag_ms`、最近秩分位数、稳态窗口判定 |
| `Makefile` | `env / serve / run / replay / accept / test / clean`，未实现阶段直接报错 |

### 3.2 配置

| 路径 | 内容 |
|---|---|
| `conf/runs/n-s101.yaml` | 首个 run manifest：3.5 rps × 60 s、200 tok 输入 / 64 tok 输出、seed 101、`policy=passthrough` |
| `conf/service/default.yaml` | 未改（S0 定稿的引擎参数） |
| `conf/slo.yaml` | 未改（S0 v1 预注册；S1 只读它的 250 ms 做 PASS/FAIL） |

### 3.3 脚本（均可复跑）

| 脚本 | 复跑能验证什么 | 规模 |
|---|---|---|
| `scripts/s1_verify_schema.py` | 7 表 / STRICT / 外键 / 枚举 / 账本触发器 / v1→v2 迁移 | 21 项 |
| `scripts/s1_verify_writer.py` | 无损写入、从库重算、事务原子性、脏数据拦截 | 33 项 |
| `scripts/s1_verify_loadgen.py` | 池、计划确定性、泊松间隔、假服务下 30 s 实跑、入库接缝 | 18 项 |
| `scripts/s1_accept.py` | G1 判据 + 口径自洽（`make accept`） | 10 项 |
| `scripts/window_stats.py` | 同一份数据在 0/3/5/8 s 窗口下的分位数对账 | — |
| `scripts/s1_lag_probe.py` | 0.5 rps 下纯 sleep vs 自旋 1/5/10 ms 的 `client_lag` | 4×34 条 |

合计 **82 项自动判据**（72 项 CPU 自检 + 10 项 G1 验收），全部可在无 GPU 的情况下重跑（其中 G1 验收需要库里已有的 run）。

## 4. 实测结果

### 4.1 n-s101 端到端（3.5 rps × 60 s，passthrough）

```
run           n-s101        seed 101      policy passthrough
manifest sha  1581f6f2…     conf sha      6648c201…      git 3f2fe49 (dirty=0)
提交/成功      212 / 212     失败          0（无 rejected/timeout/still_queued/overflow）
服务启动       28.21 s       KV 池         20,992 token（328 blocks × 64）
负载时长       61.3 s        落库          213 行（含 1 条 warmup）
```

| 指标（212 条，n） | p50 | p95 | p99 | max |
|---|---|---|---|---|
| TTFT | 119.87 | **211.52** | 632.92 | 699.93 |
| prefill | 119.46 | 211.09 | 632.50 | 699.50 |
| 服务侧 queue_wait | 0.071 | 0.124 | — | — |
| 引擎侧 queue_wait | 0.007 | 0.015 | 495.58 | 559.12 |
| client_lag | 0.037 | 0.711 | **1.171** | 1.366 |
| decode_rate（tok/s） | 34.11 | 42.56 | 46.56 | 47.88 |

三点读法：

1. **P95 达标、P99 崩**：P99 632.9 ms 几乎全部来自 §4.4 的冷启动堆积；把 6 条 >250 ms 里的 5 条拿走，P99 就掉到 225 ms。只看 P95 会以为一切正常，只看 P99 会以为服务坏了——两者必须一起报。
2. **服务侧 queue_wait 全程 0.07 ms，引擎侧最大 559 ms**：passthrough 下等待全发生在引擎内部。这条与 S0 的结论一致，也是 S4/S5 判"是否排队"必须用 `engine.queue_wait` 的直接证据。
3. **decode_rate p50 34.1 tok/s 低于 S0 单流的 42.2**：这是并发批的预期代价（批内共享 SM），不是退化。

### 4.2 序列可复现

| 项 | 值 |
|---|---|
| 计划条数 | 212（60 s × 3.5 rps = 210，泊松抽样 +2） |
| 序列指纹定义 | `sha256(seq|offset_ns|prompt_id|prompt_tokens|max_tokens)`，**不含任何运行时状态** |
| 复现值 | `46ce2dd72b99231440ac983ad11cfa064f319eacd499f16aa0a37266b43431d1` |
| `make replay` | 与 `results/n-s101/summary.json` 的 `plan_sha256` 逐位一致 |

设计上刻意让"计划"与"执行"解耦：即使某次运行有请求被拒、超时或在飞上限打满，序列本身不变。否则 hash 校验会因为运行时状况漂移而失去意义。

### 4.3 client_lag：自旋窗口必须覆盖 sleep 的过冲量

0.5 rps × 60 s（n=34），同一服务实例、同 seed、只改自旋窗口：

| 配置 | p50 | p95 | p99 | max | >5 ms |
|---|---|---|---|---|---|
| 纯 sleep（spin=0） | 0.935 | 4.086 | 7.325 | 7.325 | 1 |
| 自旋 1 ms | 0.076 | 3.616 | 4.021 | 4.021 | 0 |
| 自旋 5 ms | 0.037 | 0.682 | 2.344 | 2.344 | 0 |
| **自旋 10 ms（默认）** | **0.039** | **0.067** | **0.074** | **0.074** | 0 |

结论不是"抖动偶发"，而是：`asyncio.sleep` 在空闲事件循环里**晚醒最多约 7 ms**。自旋窗口小于这个过冲量时，醒来就已经迟到，**自旋完全无效**（1 ms 组 p99 仍有 4.02 ms）；窗口提到 10 ms 后残余只剩 74 µs。详见 ADR 0002 D-15。

3.5 rps 复核（n=103，假服务）：p50 0.051 / p95 0.905 / p99 1.482 / max 5.397 ms——P99 达标，但**出现过一条 5.4 ms**：高到达率下事件循环忙于 SSE 读取时，定时器回调本身会被推迟，再大的 spin 也救不回来。所以 G1 判 P99 而不是 max，且两者都要报。

### 4.4 冷启动堆积与稳态窗口

6 条超过 250 ms 的请求里有 5 条挤在 t≈3.1–3.5 s：

| t（相对起跑） | ttft | prefill | 服务侧 queue_wait | 引擎侧 queue_wait |
|---|---|---|---|---|
| 3.12 s | 487.2 | 486.9 | 0.044 | 362.5 |
| 3.19 s | 632.9 | 632.5 | 0.070 | 495.6 |
| 3.32 s | 699.9 | 699.5 | 0.077 | 529.0 |
| 3.45 s | 567.6 | 567.2 | 0.068 | 398.2 |
| 3.45 s | 667.7 | 667.4 | 0.046 | 559.1 |

归因：开环泊松从**空系统**起跑，每条请求端到端约 1.8 s，前 3 s 累计到达约 10 条而几乎没有完成的，并发迅速顶到 `max_num_seqs=15`（稳态并发只有 λW≈6.3）。第 16 条起在引擎里排队。理论上限 `cap/λ = 15/3.5 = 4.3 s`，与实测吻合。

第 6 条（t=36.84 s，253.7 ms）是另一回事：`engine.queue_wait` 仅 0.011 ms，属单次 prefill 偏慢，与冷启动无关。

**规则**（ADR 0002 D-14，已写进 PLAN §7）：manifest 的 `workload.discard_start_s` 预注册丢弃时长，延迟统计取 `[load_t0 + discard, ∞)`，计数类指标不变，丢弃段照常留在库里并单独报。同一份数据只换窗口：

| discard | kept | p95 | p99 | >250 ms | 丢弃段 p50 / max |
|---|---|---|---|---|---|
| 0 s（n-s101 实际口径） | 212 | 211.5 | 632.9 | 6 | — |
| 3 s | 195 | 214.3 | **667.7** | 6 | 119.6 / 202.7 |
| 5 s（mid 档取值） | 187 | **186.3** | **225.1** | **1** | 145.6 / 699.9 |
| 8 s | 179 | 188.1 | 225.1 | 1 | 143.8 / 699.9 |

**3 s 反而更差**：丢掉的 17 条都是快的，5 条慢的还在窗口内。这条是"N 只由 cap/λ 推、不按结果挑"的自证。5 s 之后曲线不再变化，说明堆积确实结束。

### 4.5 落库与口径自洽

| 检查 | 结果 |
|---|---|
| 五个原始 ns 逐位相等（写入→读回） | 通过（writer 自检） |
| success 行五段 NULL 数 | 0 / 212 |
| warmup | 1 行、`is_warmup=1`、默认查询不可见、`runs.warmup_count=1` |
| 成功率分母 | 212 = 212（`client_overflow` 0，不并入 success 也不剔除） |
| 窗口对账 | kept 212 + dropped 0 = 212 |
| summary 可复现 | `--resummary` 重算后关键数字一字未变（仅新增 `window` 块） |

## 5. G1 判据与验收

`make accept`（`scripts/s1_accept.py`）十条，全部从库与产物读取：

| # | 判据 | 结果 |
|---|---|---|
| 1 | 一条命令起停（run 有起止、status=finished） | PASS，94.8 s |
| 2 | 跑时仓库干净（git_dirty=0） | PASS，`3f2fe49` |
| 3 | `results/<run_id>/` 三件套齐 | PASS |
| 4 | manifest 哈希：库内 == 记录 | PASS，`1581f6f2…` |
| 5 | **G1-1** 同 seed 重建 hash == 记录值 | PASS，`46ce2dd7…` |
| 6 | **G1-2** `client_lag` P99 < 5 ms | PASS，1.171 ms（n=212） |
| 7 | warmup 单独标记且不入统计 | PASS |
| 8 | 成功率分母 = 提交数 | PASS |
| 9 | success 五段齐全 | PASS，缺 0 |
| 10 | 窗口 kept + dropped == 总数 | PASS |

**G1 通过**，`s1` 以 `--ff-only` 合入 `main`，tag `g1` 指向门禁提交 `552716d`（其后仅一个文档提交 `d0557dd`，tag 未移动）。

## 6. 决策记录

| # | 决策 | 一句话理由 | 详见 |
|---|---|---|---|
| D-14 | 稳态窗口 `discard_start_s`，mid 档 5 s | 冷启动堆积由 cap/λ 决定，不是稳态；丢弃段留库、单独报 | ADR 0002 |
| D-15 | `client_lag` 自旋窗口 10 ms | sleep 过冲 ~7 ms，小于它的自旋毫无作用 | ADR 0002 |
| — | `runs.policy` 的 `serial` 改名 `passthrough` | "serial" 与"客户端串行发送"红线撞名 | schema v2 修订记录 |
| — | `client_overflow` 独立状态 | 负载器自己丢的请求 ≠ 服务端拒收，且不进分母 | schema 注释 |
| — | `planned_ns` / `arrived_ns` 允许 NULL | warmup 无计划时刻、失败请求无服务端时间点；补 0 就是造假 | schema 注释 |
| — | schema v2 + 加法迁移 | 窗口规则必须可从库复算；反向（库比代码新）一律拒绝 | `db.migrate` |
| — | 历史 summary 用 `--resummary` 重算，不重跑 | 派生文件可重算，原始行不动；重算前后要报差异 | `p1.run.resummary` |

## 7. 踩过的坑与修法

| 现象 | 根因 | 修法 | 证据 |
|---|---|---|---|
| 关停时日志出现 `EngineDeadError` | `killpg(SIGTERM)` 直接打死 EngineCore，主进程 `output_handler` 抛错 | 先 `SIGINT` 主进程走 lifespan 的 `engine.shutdown()`，超时才退化 | 26.2 s 启动 / 3.3 s 停止 / 0 ERROR |
| 验收脚本 103 条全 422 | 顶部 `from __future__ import annotations` + 函数内 `import Request`，FastAPI 把 `request` 当查询参数 | `Request` 必须模块级导入 | `s1_verify_loadgen.py` 注释 |
| 服务起不来，KV 只剩 0.22 GiB | 桌面/WSLg 占用从 1.3 GB 涨到 3.7 GB | 重试即好；跑批前先看 `nvidia-smi` | 当次 `grep` 输出（该日志已被同路径的成功重试覆盖，数字不复现在盘上——如实标注） |
| `make accept` 首次失败（窗口对账） | n-s101 的 summary 生成于窗口规则之前，无 `window` 块 | 加 `--resummary` 从库重算，数字不变 | 提交 `552716d` |
| `'2000'` 能写进 INTEGER 列 | STRICT 只拒绝**无损转换失败**的值 | 测试改用 `'abc'`；写库侧不能指望 STRICT 挡数字字符串 | `s1_verify_schema.py` |
| 列序与 dataclass 顺序不一致 | `params()` 按列名取值，顺序无关，但少列/多列会静默丢数据 | 测试同时查"集合相等"和"params 逐列对得上" | `s1_verify_writer.py` |
| 跑完一个 run 后仓库变"脏"，下一个 run 被拒 | provenance 把未跟踪的 `summary.json` 算作脏 | 脏 = **已跟踪文件**改动；`conf/` 的未跟踪文件另由 guard-conf 挡 | `writer.provenance` 注释 |

## 8. known_gaps（S1 结束时仍未做到 / 有口径限制）

1. **n-s101 不是实验数据**：`policy=passthrough`、单 seed、单次运行，只用于验证闭环。批量为空（`batches` 表 0 行）。
2. **服务与负载器同机、未绑核**。两者抢 CPU 与内存带宽，`client_lag` 与吞吐都受影响（PLAN §10 风险，S1 未处理）。
3. **KV 池未钉死**：仍靠 `gpu_memory_utilization` 反推，run 之间会漂移（ADR D-9/D-13）。S3 前必须用 `--kv-cache-memory` 固定，否则"批上限"本身是观测量。
4. **所有容量数字带桌面占用前提**：本阶段实测时桌面/WSLg 约 1.3–3.7 GB 波动，同一配置曾因占用升高直接起不来。数字不可脱离该前提引用。
5. **`client_lag` 的 max 不可控**：高到达率下事件循环被 I/O 占满时，定时器回调会被推迟，实测出现过单条 5.4 ms（P99 仍达标）。G1 判 P99，max 只作参考。
6. **窗口规则只在 passthrough 下标定**：组批会改变冷启动形态，S2 必须重新标定 `discard_start_s`，不能沿用 5 s。
7. **n-s101 的 `discard_start_s=0`**：它跑在规则之前，summary 仍按全量统计（p95 211.5 / p99 632.9）。这是如实记录，不做事后改写。
8. **在飞上限 64 未被触碰**：n-s101 的 `client_overflow=0`，过载下该路径尚未实测。
9. **未做 CPU 侧热点分析**：tokenize 已单列（S0 结论），但负载器自身的调度开销没有单独归因。

## 9. 复现方式

```bash
cd /mnt/d/AIOps

# 1) 纯 CPU 自检（约 2 分钟）
make test                                   # 21 + 33 + 18 = 72 项

# 2) 序列可复现（不占 GPU）
make replay MANIFEST=conf/runs/n-s101.yaml  # 应输出 REPLAY OK

# 3) G1 判据（读库与产物，不占 GPU）
make accept                                 # 应输出 G1 PASS（10/10）

# 4) 重跑一次端到端（需要 GPU，约 2 分钟；run_id 已存在会被拒）
make run MANIFEST=conf/runs/n-s101.yaml

# 5) 窗口对账 / 低到达率 client_lag 探针
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/window_stats.py --run-id n-s101 --discard 5
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s1_lag_probe.py --only spin10
```

## 10. 对后续阶段的影响

| 阶段 | S1 留给它的东西 |
|---|---|
| S2 | `batches` 表与 `requests.batch_id` 已建；barrier 的落点已查实（`AsyncLLM.add_request` → `RequestOutputCollector`）；组批后必须重标 `discard_start_s`；warmup 可能要从 1 条改成填满一批 |
| S3 | 每 run 必须报 `engine.queue_wait`（否则"排了但 TTFT 没坏"会被漏掉）；KV 必须钉死；12 组 manifest 要带 `discard_start_s` |
| S4 | 服务日志里不能再出现假故障（关停已修）；告警判据以 `engine.queue_wait` 为主 |
| S5 | 混叠两组对齐时，必须用同一窗口口径，否则 P95 差值是窗口造成的 |
| S8 | `make run/replay/accept` 三件套可直接写进 README；`results/<run_id>/` 三件套是逐事件表的原料 |

## 11. 下一步

S2（组批两版）。交接单：`docs/handoff/S2-handoff.md`——含已锁定约束、barrier 落点、10 条陷阱、4 个待拍板问题与建议顺序。
