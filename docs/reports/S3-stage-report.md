# S3 阶段报告 — 主实验：两版组批真的分开之后

- 报告日期：2026-12-09
- 阶段：S3（11 天计划中的 D4）
- 门禁：**G3 通过**，tag `g3`（提交 `ae2c258`）
- 对应计划：`PLAN.md` §4 / §5 S3 十项 / §6 矩阵 / §7 口径
- 决策记录：`docs/adr/0004-s3-batch-target-and-token-budget.md`（D-18~D-21）；`conf/g3.yaml`（判据预注册）
- 交付物索引：`results/s3_curves.html`、`results/s3_table.csv`、`results/s3_g3.json`、`results/s3_gpu_align.json`

> 本文只记录**已经测到的东西**。拿不到的量写进 §8，不估算、不补 0。
> 每个数字都能追到某个 run 的 `summary.json`、库里的某一行，或某个脚本产物。

---

## 1. 一句话结论

S2 留下的"两版是同一台机器"被拆开了：在 **mixed 负载 / 3.0 rps / short 类**上，
fcfs 的 P95 TTFT **2,204 ms**、budget **1,768 ms**，差 **+24.7%**、CI 不重叠、两版都平稳
——**G3 通过**。机制是 fcfs 的混合批偶尔把批内 token 顶到 2,424（预算 2,048 咬不住它），
prefill p95 到 670 ms，同批的 short 请求被这段 prefill 拖住；budget 把批内 token 卡在 1,414，
prefill p95 只有 425 ms，尾部轻一半，再经排队放大成 24.7%。

**但这个结论比计划里期望的弱**，三件事必须一起读：

1. 12 组主矩阵**没有一组真正饱和**（吞吐恰等于到达率、零丢弃），曲线只画到拐点之前；
   拐点靠补测档 3.4 定性（fcfs 6,052 / budget 2,055），而 3.4 是临界点、**非平稳**。
2. `batch_target=8` 基本没咬住：批大小只有 1.06→1.41。差异来自**偶发大批**，不是稳态批大小。
3. 同一配置（3.0/fcfs）pilot 给 3,471 ms、正式跑给 2,204 ms（差 57%）。单 run 内的
   block bootstrap **不覆盖 run 间方差**，所以 24.7% 相对 20% 的余量很薄。

## 2. S3 要回答的问题与答案

| 问题 | 答案 | 证据 |
|---|---|---|
| 两版能分开吗 | 能，但只在 mixed 的 short 类、且要接近饱和 | §4.3，+24.7% |
| 为什么只有 short 分开 | short 被同批长请求的 prefill 拖住；long 自身 prefill 就长，两版都受它支配 | §4.4 |
| 拐点在哪 | **3.0–3.4 rps 之间**；fcfs 先塌（3.0→3.4 涨 2.7 倍），budget 只涨 16% | §4.2 |
| token 预算真的成为约束了吗 | 只咬住最大的那批：fcfs 批内 token p95 2,424 > 2,048，budget 恒 ≤1,414 | §4.4 |
| 攒批的代价是什么 | 容量从 S2 的 5.9 掉到 2.97（fcfs）：批是锁步波，等槽=等整波跑完，有效并发 8.8/15 | §4.1 |
| 批次记录与 GPU 对得上吗 | 对得上，但链条是两段拼的（服务 ledger↔step 由 S2 证，step↔GPU 由本阶段证） | §4.5 |

## 3. 交付物

### 3.1 代码

| 路径 | 变化 |
|---|---|
| `src/p1/service/batcher.py` | **新增 `batch_target`**（攒批）；`_collect` 拆成"自由槽位"与"攒批"两条路径；`_gather_candidates` 抽出 |
| `src/p1/service/config.py` | 新增 `batch_target` / `token_budget` 两个策略参数 |
| `src/p1/service/app.py` | 预算从引擎闸门**解耦**（`cfg.token_budget or max_num_batched_tokens`），并断言 ≤ 闸门 |
| `src/p1/run.py` | manifest 两个新键 + 预注册闸门 + 透传 + 账本留档 + **显存旁路采样** |
| `scripts/s2_verify_batcher.py` | 自检 50 → **63 项**（batch_target 7、预算解耦 4） |

### 3.2 配置（预注册，跑之前 commit）

| 路径 | 内容 |
|---|---|
| `conf/g3.yaml` | G3 判据、CI 口径、三档选点规则与两次修正、`excluded_conditions` |
| `conf/runs/m-{short,mixed}-{fcfs,budget}-r{1,2,3}-s101.yaml` | 12 份主矩阵（`scripts/s3_make_manifests.py` 生成） |
| `conf/runs/m-mixed-{fcfs,budget}-r4-s101.yaml` | 2 份补测档（3.4 rps，只补曲线右端） |
| `conf/runs/s3-pilot-*.yaml` | 10 份 pilot（容量探针 v1/v2、mid、high、3.0/3.2 二分点） |

### 3.3 脚本

| 脚本 | 作用 | 复跑能验证什么 |
|---|---|---|
| `scripts/s3_g3.py` | 平稳性 + 循环块 bootstrap + 判定 | 逐条件 P95 差与 CI；读 `conf/g3.yaml` 的排除项 |
| `scripts/s3_curves.py` | 自包含 SVG 图 + 数表 | 不依赖 matplotlib；输出 `results/s3_curves.html`、`s3_table.csv` |
| `scripts/s3_make_manifests.py` | 12 份 manifest 生成器 | 参数一致，避免手抖 |
| `scripts/s3_gpu_step_align.py` | NVTX + nsys 的批↔GPU 对齐 | 批窗口 99.2% 被 kernel 覆盖 |
| `scripts/s3_gpu_timeline.py` | **失败路径留档** + `kernels_from_report()` | 记录三条采不到服务进程的路 |

## 4. 实测结果

### 4.1 pilot：先修缺陷，再定档（10 组）

**v1 的容量探针抓出了我自己的实现缺陷**。第一版是"先等 `batch_target` 个空槽、再装箱"：
fcfs 装 8 等 8 恰好一致，但 budget 装 2.43 条也要等 8 个槽，每轮白等 5.6 个。

| mixed 10 rps 30 s | 批大小 | prefill p50 | 有效并发 | 容量 |
|---|---|---|---|---|
| fcfs v1 | 6.52 | 1,084 ms | 8.21 | 2.92 rps |
| budget v1 | 2.43 | 417 ms | **8.40（峰值仅 12）** | 2.92 rps |
| fcfs v2（修后） | 6.32 | 1,176 ms | 8.78 | 2.97 rps |
| budget v2（修后） | 2.46 | 416 ms | **12.94** | **3.50 rps** |

改成"等本批实际用到的槽数"后，budget 的并发回到 12.94、容量 2.92→3.50；fcfs 作为对照臂
几乎不动（2.92→2.97）。**v1 两版容量与延迟完全相同（p95 39.7 s vs 37.7 s，差 5%）**，
这正是 S2 在 12 rps 踩过的坑：过载点上 20 s 的 queue_wait 把一切差异都淹了。

**定档**：low=1.2（0.4×容量）、mid=min(0.8×cap_budget, 0.9×cap_fcfs)=2.67、
high=「fcfs 仍平稳的最大到达率」——二分得 3.0（3.2 的 rho 0.323、3.4 的 0.324 越线被排除）。

### 4.2 主矩阵：12 组 + 2 补测

P95 TTFT（ms），n 为窗口内样本：

| 负载 | 到达率 | fcfs short | budget short | 差 | fcfs long | budget long |
|---|---|---|---|---|---|---|
| mixed | 1.20 | 375 | 404 | −7.2% | 548 | 556 |
| mixed | 2.67 | 1,682 | 1,658 | +1.4% | 1,553 | 1,455 |
| mixed | **3.00** | **2,204** | **1,768** | **+24.7%** | 2,214 | 2,292 |
| mixed | 3.40（补测） | 6,052 | 2,055 | +194.5% | 6,334 | 4,445 |
| short | 1.20 | 263 | 257 | +2.0% | — | — |
| short | 2.67 | 213 | 228 | −6.7% | — | — |
| short | 3.00 | 215 | 216 | −0.4% | — | — |

吞吐（首到达→末完成）：1.17 / 2.65 / 2.90 rps（3.4 档 3.30），**14 组全部 100% success、零丢弃**
——即所有组的吞吐都等于到达率，没有一组真正饱和。输出 75 / 170 / 186 tok/s；
峰值显存 21,310–22,106 MiB（`nvidia-smi` 200 ms 旁路采样，KV 钉死 20,992 token 后无压力）。

**short 负载全程 ~215 ms**：它的 prefill 只有 mixed 的 1/3、容量更高，三档都远未到拐点。
这本身是"长短分开"要说明的事——同一到达率下 mixed 已经塌了，short 还没开始拐。

### 4.3 G3 判定

| 条件 | fcfs p95 [95%CI] | budget p95 [95%CI] | 差 | CI 不重叠 | 平稳（rho） |
|---|---|---|---|---|---|
| 3.0 / mixed / short | 2,204 [1,937, 2,324] | 1,768 [1,462, 1,896] | **+24.7%** | 是 | 0.091 / 0.120 |
| 3.0 / mixed / long | 2,214 [1,774, 2,449] | 2,292 [1,840, 2,559] | −3.4% | 否 | 0.017 / 0.047 |

**G3 PASS**（3.0 rps / mixed / short）。其余 8 个 (到达率×类) 条件都不满足，如实记录。

**3.4 档被预注册排除**：补测跑出 fcfs rho 0.104（脚本会判它平稳并给 +194.5%），
但同配置同 seed 的 pilot 是 0.324。两次结论相反，说明该点的 P95 不可复现——
`stationarity_check` 是单次抽样判据、会随机通过，所以靠 `conf/g3.yaml::excluded_conditions`
排除，而不是"这次通过了就用"。3.4 只作曲线右端与拐点的定性证据。

### 4.4 机制：为什么只有 short 分开

| 3.0 rps / mixed | fcfs | budget |
|---|---|---|
| 批大小均值 / fill | 1.41 / 0.094 | 1.30 / 0.087 |
| 批内 token p95 | **2,424**（> 预算 2,048） | **1,414**（恒 ≤ 预算） |
| short prefill p50 / p95 | 125 / **670 ms** | 125 / **425 ms** |
| long prefill p50 / p95 | 275 / 765 ms | 271 / 366 ms |
| short queue_wait p50 | 135 ms | 150 ms |

批大小几乎一样（1.41 vs 1.30），差异不在"批多大"，在**批里偶尔混进什么**：fcfs 偶尔凑到
3–4 条含长请求的批，prefill 到 670 ms，同一批的 short 请求跟着等这段 prefill；token 预算把
批内 token 卡在 2,048，这个尾巴被砍掉近一半。long 类不受影响——它自己的 prefill 就有 275 ms，
两版都被它支配，所以 long 的差是 −3.4%（不分开）。

### 4.5 批次记录与 GPU 时间线

服务路径采不到 GPU：`--cuda-trace-scope=system-wide` 在 WSL 非 root/paranoid=2 下直接 Fail；
默认 `process-tree` 跟不进 vLLM spawn 的 `EngineCore`（报告里 53 条 RUNTIME、0 条 KERNEL）；
`VLLM_ENABLE_V1_MULTIPROCESSING=0` 对 AsyncLLM 不生效；nsys 2026.1.3 没有 `--attach-pid`。

改用**离线单进程 + NVTX 区间**（区间与 kernel 同一时间基准，不用猜时钟原点）：

| batch | 我方区间 | GPU 窗口 | 引擎 step | 起跑滞后 | 收尾滞后 |
|---|---|---|---|---|---|
| 0 | 334.7 ms | 332.4 ms | 309.8 ms | 1.43 ms | 0.84 ms |
| 1–5 | 315.9–317.9 ms | 313.5–315.7 ms | 314.3–316.5 ms | 1.13–1.26 ms | 0.87–1.15 ms |

**批窗口 99.2% 被 GPU kernel 覆盖**；1–5 批引擎 step 与 GPU 窗口差 **≤1.0 ms**
（batch0 含首次调用的 KV 分配与首次 launch，差 22.6 ms）。

链条是两段拼的，不能只说后半句：

- 服务 `ledger.submit` == 引擎同一 step —— S2 已证（1,203 批 `scheduled_ts` 逐位相等）；
- 引擎同一 step == GPU 一次连续 prefill —— 本表。

## 5. 验收

| 项 | 结果 |
|---|---|
| `make accept RUN_ID=<每个 m-*>` | **14/14 全 10/10 PASS** |
| `scripts/s2_check_boundary.py --run-id <每个 m-*>` | **14/14 PASS**（仍在飞的批记"判不了"，不算 FAIL） |
| `make test` | 72/72 |
| 组批器自检 | 63/63（S2 的 50 + 新增 13） |
| `scripts/s3_g3.py --prefix m-` | G3 PASS（1/8 条件，3.4 为参考） |
| `make replay` | **REPLAY OK**（`m-mixed-fcfs-r3-s101`，`887bd52…`，266 条） |

## 6. 决策记录

| # | 决策 | 一句话理由 | 详见 |
|---|---|---|---|
| **D-18** | 加 `batch_target`，等槽数 = 本批实际装下的条数 | 空槽一个个释放，不等就只能发 1–3 条；但等多了会白等（v1 的教训） | ADR 0004 §2 |
| **D-19** | token 预算从引擎闸门解耦到组批器 | 原实现预算恒等于 16,384，等于没有预算；降引擎闸门又会同时约束 fcfs、破 G2 | ADR 0004 §3 |
| **D-20** | CI = 单 run 内循环块 bootstrap，块长 = 一个批周期 | 单 seed 矩阵没有跨 run 样本；iid 会把区间做窄 | ADR 0004 §4 |
| **D-21** | run 90 s，discard = ceil(15/λ) | 60 s 在 1.2 rps 档只剩约 48 条，P95 抖 | ADR 0004 §5 |
| — | mid 取 min(0.8×cap_budget, 0.9×cap_fcfs) | 两条规则在容量只差 18% 时打架，取 min 并记录冲突 | `conf/g3.yaml` |
| — | high 改为"fcfs 仍平稳的最大到达率" | 原规则 1.15×容量必然落在发散区，与 G3 的平稳性要求冲突 | `conf/g3.yaml` |
| — | 3.4 预注册排除 | 同配置两次运行平稳性结论相反，P95 不可复现 | `conf/g3.yaml` |

## 7. 踩过的坑与修法

| # | 现象 | 根因 | 修法 |
|---|---|---|---|
| 1 | budget 装 2.43 条也等 8 个槽，两版容量都塌到 2.92 | `need = batch_target`，与实际装箱结果无关 | 改成 `need = len(chosen)` |
| 2 | 3.4 档 rho 0.104 判"平稳"、给 PASS | `stationarity_check` 是单次抽样，会随机通过 | 预注册 `excluded_conditions`，脚本读配置排除 |
| 3 | G3 规则 mid 落在 fcfs 的 94% 容量 | 两版容量只差 18%，"两版都平稳"与"budget 明显排队"不能同时满足 | 取 min，冲突写进 `conf/g3.yaml` |
| 4 | `nsys` 报告 0 条 kernel | 引擎在 spawn 子进程里；system-wide 在 WSL 非 root 下不可用 | 离线单进程 + NVTX（§4.5） |
| 5 | NVTX 区间读不到（`textId` 为 NULL） | 标签在 `text` 列 | 改取 `text` |
| 6 | `s3_curves.py` KeyError: 'n' | `by_class[cls]` 里没有 `n`，样本数在 `ttft_ms.n` | 改取值路径 |
| 7 | shell 里 `$r` 变空 | Git Bash → wsl.exe 中间层吃变量（S2 陷阱 10 再现） | 写字面路径 |
| 8 | 编辑 `wait_ready` 时把签名与首行拼成一行 | 替换串少了一个换行 | 读回文件确认后重写 |

## 8. known_gaps（S3 结束时仍未做到 / 有口径限制）

1. **12 组都没饱和**：吞吐恰等于到达率、零丢弃。拐点只能靠 3.4 补测档定性，而它是临界点。
   "转折点"因此是**区间**（3.0–3.4），不是一个可复现的读数。
2. **`batch_target=8` 基本没咬住**：批 1.06–1.41。原因是队列太短（queue_wait p50 84–195 ms），
   攒批只在尾部偶发。策略差异来自偶发大批，不是稳态批大小。
3. **run 间方差没有被 CI 覆盖**：同配置同 seed，pilot 3.0/fcfs 3,471 ms vs 正式 2,204 ms（差 57%）。
   单 run 内 block bootstrap 只反映抽样噪声。**+24.7% 相对 20% 的余量很薄**，
   要稳住需要每条件补 seed（`--seed 102/103`），本阶段没做。
4. **short 负载三档都未到拐点**（全程 ~215 ms），它的容量在 3.0 右侧，未测到。
5. **long 类不分开**（−3.4%）：两版都被长请求自身的 prefill 支配。
6. **GPU 对齐走的是离线单进程**：服务路径的 EngineCore 子进程采不到（§4.5 四条路都试过），
   链条靠 S2 的 step↔ledger 补齐。离线路径无 HTTP/SSE，绝对延迟不可与主矩阵比。
7. **峰值显存只有采样**：200 ms 一次，能看趋势，不能归因到单请求/单批。
8. **容量不是常数**：10 rps 过载探针给 2.97，3.4 rps 实测能撑 3.30——同一系统在不同队列深度下
   批大小不同（6.32 vs 2.23），效率也不同。报容量必须带负载条件。
9. **服务与负载器同机、未绑核**（继承 S1/S2）。

## 9. 复现方式

```bash
cd /mnt/d/AIOps

# 1) 纯 CPU 自检（约 3 分钟）
make test                                              # 72 项
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_verify_batcher.py   # 63 项

# 2) G3 判定与曲线（读库，不占 GPU）
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_g3.py --prefix m-
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_curves.py

# 3) 单组验收
make accept RUN_ID=m-mixed-fcfs-r3-s101
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s2_check_boundary.py --run-id m-mixed-fcfs-r3-s101

# 4) GPU 对齐（约 1 分钟，需要 GPU）
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_gpu_step_align.py

# 5) 重跑一组（run_id 已占，必须换 manifest 换 id）
make run MANIFEST=conf/runs/m-mixed-fcfs-r3-s101.yaml   # 会因 run_id 重复被拒
```

## 10. 对后续阶段的影响

| 阶段 | S3 留给它的东西 |
|---|---|
| S4 | "是否排队"看**服务侧** `queue_wait`（p50 84–195 ms），不是引擎侧；过载点的 TTFT 会被队列涨落主导，阈值规则的窗口要短于涨落周期 |
| S5 | 混叠对齐必须同口径；本阶段的 24.7% 余量薄，混叠实验若也要 CI 不重叠，必须先解决 run 间方差 |
| S6 | 处置"长请求单独排队"有现成落点：`_pack` 的跳过 + 老化；预算参数已可逐 run 预注册 |
| S7 | holdout 要覆盖 mixed 的 3.0 与 3.4 两档，否则"拐点在 3.0–3.4"无法外推验证 |
| S8 | §4.2 的主表与 §4.5 的对齐表可直接做图；§4.1 的"v1 缺陷"是又一个真实误诊素材 |

## 11. 下一步

S4 故障与规则。开工前要注意：S3 的结论强度受"没饱和 + run 间方差"限制，
S4 的阈值规则如果建立在"P95 TTFT 稳定"的假设上，会重复同样的坑——建议 S4 的判据
优先用**分项计数**（rejected/timeout/still_queued）与**服务侧 queue_wait**，而不是只看 P95。
