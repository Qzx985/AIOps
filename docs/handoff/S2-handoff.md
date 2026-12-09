# S2 交接单 — 组批两版（FCFS / token 预算）

> 面向"另一个会话、零上下文"的接手说明。读这份 + `PLAN.md` §4/§5/§6 + `AGENT.md` 就能开工。
> 写于 2026-12-09。S1 已过 G1：tag `g1` → 提交 `552716d`，`main` 在其后一个纯文档提交 `d0557dd`。

---

## 0. 一句话现状

服务能流式出字、五段计时真实落 SQLite、负载器同 seed 可重放、`make run/replay/accept` 一条命令跑完 n-s101（212 条全成功，p95 211.5 ms，`client_lag` p99 1.171 ms）。

**但服务层还没有组批**：`policy=passthrough`，每条请求各自 `engine.generate()`，批次边界由引擎的 continuous batching 决定。S2 的全部工作就是把这个权力拿回服务层（PLAN D6）。

## 1. 接手先跑三条命令（约 2 分钟，不占 GPU）

```bash
cd /mnt/d/AIOps
make test                                    # 72 项 CPU 自检，应全 PASS
make replay MANIFEST=conf/runs/n-s101.yaml   # 应 REPLAY OK，hash 46ce2dd7…
make accept                                  # 应 G1 PASS（10/10）
```

任何一条不过，先修环境，别往下写代码。

## 2. 不许重开的决定

| 来源 | 内容 |
|---|---|
| `docs/adr/0001` D-1~D-13 | 环境、容量、时钟、token 预算第二道闸（D-11） |
| `docs/adr/0002` D-14 | 稳态窗口 `workload.discard_start_s`，延迟统计取 `[load_t0+discard, ∞)` |
| `docs/adr/0002` D-15 | `client_lag` 自旋窗口 10 ms（小于 7 ms 的过冲量就无效） |
| `AGENT.md` B 节 | 指标只在 `src/p1/metrics/timing.py`；SQL 不写派生列/视图；`done` 事件必须带五个原始 ns |
| schema | `runs.policy` 只认 `passthrough / fcfs / budget`；`requests.batch_id` 已建复合外键 |

改任何一条都要先改文档再 commit，且不许在跑完数据后回改与本轮结论相关的条款。

## 3. 交付物（PLAN §5 S2 六项）

1. 准入队列（`max_wait` 定时器 + token 预算两道闸）
2. FCFS 组批器
3. token 预算组批器（装箱 + 防长请求饿死）
4. barrier 提交到 vLLM
5. batch ledger 落库
6. 批次边界对齐验证脚本

**G2 判据**：我们记的批次边界与引擎侧实际执行一致，用 `request_id` 对齐验证（不是只看自己的日志）。

## 4. 代码在哪、改哪里

| 位置 | 现状 | S2 要做什么 |
|---|---|---|
| `src/p1/service/app.py::_dispatch_loop` | 从 `admit_q` 取一条就丢给引擎（第 110 行起） | 换成"准入队列 + 组批器"；五段打点位置不动 |
| `src/p1/service/engine.py::EngineService.stream`（第 57 行） | 逐条 `engine.generate()` | 增加批量入口：一次 `add_request` 整批，再逐条读 collector |
| `src/p1/observe/schema.sql::batches` | 已建表，字段齐 | 直接写，无需改 schema |
| `src/p1/observe/db.py::ObsDB.insert_batches` | 已实现，参数是行元组 | 直接用 |
| `src/p1/run.py::summarise` | 按 `prompt_class` 分块 | 需按 `policy` 分组（两版对比） |
| `conf/runs/` | 只有 `n-s101.yaml` | 按 §6 命名加 `m-short-fcfs-r1-s101` 等 |

`batches` 表已有列：`run_id / batch_id / policy / formed_ns / submit_ns / n_seqs / sum_prompt_tokens / max_prompt_tokens / min_prompt_tokens / max_wait_ms / oldest_request_id / notes`。
`requests.batch_id` 有 `(run_id, batch_id)` 复合外键指向 `batches`，**写入顺序必须是先 batches 后 requests**（否则外键失败）。

## 5. barrier 怎么落（已查实的 API，别再猜）

- `vllm.engine.async_llm_engine.AsyncLLMEngine` 在 0.34 里**只是 `vllm.v1.engine.async_llm.AsyncLLM` 的别名**；
- `AsyncLLM.add_request(request_id, prompt, params, prompt_text=...) -> RequestOutputCollector`，内部只做输入处理 + 入队，**不等出 token**；
- 所以 barrier 的形状是：

```python
# 同一 tick 内把整批塞进 EngineCore 输入队列，之后才逐条读输出
collectors = await asyncio.gather(*[
    engine.add_request(rid, prompt_ids, sp, prompt_text=text)
    for rid, prompt_ids, sp, text in batch
])
# 读：await collector.get()，阻塞到下一个 RequestOutput
```

**先验证再信任**：写个 10 行探针，一批 15 条 add 完，看引擎侧 `scheduled_ts` 是否落在同一 step（极差 < 2 ms）、与我们记的 `submit_ns` 差是否 < 5 ms。这就是 G2 判据的原型，先跑通它再写组批器。

## 6. 陷阱清单（S1 已经踩过，别再来一遍）

1. **关停只能用 SIGINT 打主进程**。`killpg(SIGTERM)` 会直接打死 EngineCore，`AsyncLLM.output_handler` 抛 `EngineDeadError`，日志里留假故障。`p1.run.stop_service` 已修好，别改回去。
2. **`done` 事件必须带五个原始 ns**（`arrived/enqueued/processing_start/first_token/finish`）。`writer.request_row` 缺字段会直接抛 `KeyError`——这是故意的，别在 writer 里加默认值绕过。
3. **整批写库必须一个事务**。半截写入会让 B.9 的分母（提交数）失真，后面所有率都不对。
4. **一个 run_id 只能跑一次**（DB 直接拒）。改参数 = 新 run_id。
5. **`make run` 会拒绝脏 conf**：包括未跟踪文件。新 manifest 必须先 commit 再跑。
6. **判"是否排队"看 `engine.queue_wait`，不看 TTFT**。3.75 rps 那次就是"排了 77.7 ms 但 TTFT 没坏"。
7. **组批会改变冷启动形态**。D-14 的 5 s 是从 passthrough 标定出来的；组批后必须重新标定 `discard_start_s`，并按 run 写进 manifest。
8. **桌面显存漂移会让服务起不来**（实测桌面涨到 3.7 GB 时 KV 池只剩 0.22 GiB）。跑批前先 `nvidia-smi`；S3 前必须用 `--kv-cache-memory` 钉死。
9. **WSL 里中文输出在 Git Bash 会花屏**：重定向到文件再读，别怀疑编码。
10. **FastAPI 注解坑**：模块顶部有 `from __future__ import annotations` 时，`Request` 必须在**模块级**导入，否则被当成查询参数，请求全 422。

## 7. 建议顺序（每步都能单独验收）

1. **只做准入队列 + barrier 提交**（policy 先叫 `fcfs`），目标是把"边界对齐探针"跑出数；
2. 补 FCFS 的 `max_wait` 定时器（等满或超时就闭批）；
3. 做 token 预算版（装箱 + 防饿死），两版都过同一个探针；
4. `batch ledger` 落库 + 两版对比 run（`m-short-{fcfs,budget}-r1-s101`），出批次填充率与等待时间表。

每步收工：`make test` 全绿 + 更新 PLAN §5/§9 + 在 `s2` 分支 commit（**不许直接落 main**）。

## 8. 需要人拍板的四件事（开工前问，别自己定）

| 问题 | 建议起点 | 为什么必须预注册 |
|---|---|---|
| `max_wait` 默认值 | 50 ms | 它直接决定"等待"与"填充"的权衡，跑完再调就是事后拟合 |
| 长请求防饿死策略 | 老化计数（等超过 N 个批就强制入批） | 不同策略会改变尾延迟结论 |
| S2 的 warmup 是否填满一批 | 先沿用 1 条，若冷启动堆积变大再改 | 改了要重标 `discard_start_s` |
| G2 "一致"的量化容差 | 同批 `scheduled_ts` 极差 < 2 ms，且与 `submit_ns` 差 < 5 ms | 写进 manifest 之前不许改 |

## 9. 环境与命令

```bash
# 分支：从 main 切 s2（main 当前 d0557dd）
git checkout main && git checkout -b s2

# Python：WSL 内 ~/.venvs/p1（ext4，ADR D-2）；所有脚本都要 PYTHONPATH=src
PYTHONPATH=src ~/.venvs/p1/bin/python -m p1.run --manifest conf/runs/<run_id>.yaml

# 观测库：artifacts/obs/p1.db（单库按 run_id 分区，schema v2）
# 服务日志：artifacts/logs/runs/<run_id>.service.log
# 结果三件套：results/<run_id>/{summary.json,known_gaps.json,manifest.sha256}

make run MANIFEST=conf/runs/x.yaml   # 起服务 → warmup → 发车 → 落库 → 停服务
make replay MANIFEST=...             # 只重建序列比对 hash（不占 GPU）
make accept [RUN_ID=x]               # G1 判据（新 run 也适用：它读的是库 + results）
make test                            # schema / writer / loadgen 自检
```

## 10. 完成 S2 的判定

- G2 的探针脚本能对任一 `fcfs/budget` run 输出"批次边界一致/不一致"及其偏差分布；
- `batches` 表里有真实批次行，`requests.batch_id` 全部能 join 上；
- 两版在同一到达率下的 P95 TTFT 与批内 token 离散度能并排看；
- 收尾时 `make test` + `make accept`（新 run）全绿，再谈 G2 过不过。
