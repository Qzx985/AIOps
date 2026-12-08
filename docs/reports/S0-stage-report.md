# S0 阶段报告 — 环境、计时与容量标定

- 报告日期：2026-12-08
- 阶段：S0（11 天计划中的 D1）
- 门禁：**G0 通过**，tag `g0`（commit `191996b`）
- 对应计划：`PLAN.md` §3 / §4 / §5 清单 1–10
- 决策记录：`docs/adr/0001-s0-environment.md`（D-1 ~ D-13）

> 本文只记录**已经测到的东西**。拿不到的量写在 §8 `known_gaps`，不估算、不补 0。
> 报告里的每个数字都能追到 `artifacts/logs/s0_*` 下的原始产物或某个 commit。

---

## 1. 一句话结论

在 RTX 3090 / WSL2 上搭起了可流式输出的推理服务，五段计时与 GPU 实际执行的偏差 **最大 3.54 ms（门槛 5 ms）**，全部容量参数实测反推完毕；服务在 200 token 输入 + 64 token 输出下的**容量拐点在 3.5~3.75 rps 之间**，预注册的短请求 SLO 定为 **P95 TTFT ≤ 250 ms**。

## 2. S0 要回答的问题与答案

| 问题 | 答案 | 证据 |
|---|---|---|
| 这张卡在 WSL 里能用吗 | 能。cc 8.6 / 24576 MiB，桌面常占 ~2.6 GB | `nvidia-smi`，`facts.json` |
| Python 3.12 + vLLM 能跑吗 | 能。3.12.16 / vLLM 0.34.0 / torch 2.14.0+cu130 | `s0_bootstrap.sh` |
| 显存怎么分配 | `util=0.85`，权重 15.32 GiB，KV 池 20,992 token，峰值 23,414 MiB | `s0_single_generation.py` + `s0_sweep_token_budget.py` |
| 五段计时准不准 | 准。对引擎内部时间戳逐点差 <1 ms；对 GPU 内核时间线差 3.4~3.5 ms | `s0_verify_service.py`、`s0_gpu_align.py` |
| 多少到达率会排队 | 3.5 rps 不排（0.01 ms），3.75 rps 首现（77.7 ms），4.0 rps 过载（425.8 ms） | `s0_calibrate_arrival.py` |

## 3. 交付物

### 3.1 代码

| 路径 | 作用 |
|---|---|
| `src/p1/service/app.py` | FastAPI + SSE：`/healthz` `/info` `/generate`；准入队列 + dispatcher（S2 换成 barrier 组批器） |
| `src/p1/service/engine.py` | `AsyncLLM` 封装；服务内 tokenize 后交 ids，CPU 时间完整归我方 |
| `src/p1/service/config.py` | 读 `conf/service/*.yaml`，未知键直接报错（防拼错静默） |
| `src/p1/metrics/timing.py` | **指标唯一定义处**：五段、派生量、引擎侧换算、逐点对齐（AGENT.md B.8） |
| `src/p1/loadgen/minimal.py` | 最小 open-loop 负载器（泊松、固定 seed、预 tokenize、不等前一条） |

### 3.2 配置

| 路径 | 内容 |
|---|---|
| `conf/service/default.yaml` | 服务与引擎全部参数，每项带来源说明 |
| `conf/slo.yaml` | **v1 预注册**：SLO / 告警阈值 / 混叠对照容差（AGENT.md B.10） |

### 3.3 脚本（均可复跑）

| 脚本 | 复跑能验证什么 |
|---|---|
| `scripts/s0_bootstrap.sh` | GPU → venv → vLLM → 平台自检，逐步硬门禁、幂等 |
| `scripts/verify_model.py` | 分片大小对账、safetensors 头、index 映射、tokenizer 实转 |
| `scripts/s0_single_generation.py` | 单条生成 + KV 池 + 峰值显存 |
| `scripts/s0_sweep_token_budget.py` | token 预算 vs KV vs 单批可同 step 条数 |
| `scripts/s0_verify_service.py` | SSE 六项验收（含 warmup 与时钟域断言） |
| `scripts/s0_gpu_align.py` | nsys 采集 + 三个窗口对齐 |
| `scripts/s0_calibrate_arrival.py` | 逐档压测 + 分档 + SLO 建议（支持 `--from-json` 重算） |

## 4. 实测结果

### 4.1 环境

```
GPU          NVIDIA GeForce RTX 3090, 24576 MiB, cc 8.6, driver 621.24
桌面/WSLg    常占 ~2.6 GB（与 WSL 共享显存，算参数时必须扣掉）
Python       3.12.16（uv 0.13.10 从南京大学镜像拉 standalone）
vLLM         0.34.0    torch 2.14.0+cu130    CUDA runtime 13.0
gcc          15.2.0（vLLM 默认走 torch.compile/inductor，必须有编译器）
nsys         2026.1.3.425（GPU 事件对齐用）
attention    后端实测 FLASH_ATTN（候选里选第一个可用的）
```

网络现实（影响可复现性，已写进 ADR D-1）：`github.com` 不可达、`archive.ubuntu.com` 403、`pypi.org` 约 1.4 MB/s。依赖走阿里云 PyPI（6.5 MB/s）、Python 走南大镜像、nsys 走 NVIDIA wsl 仓库（13 MB/s）。

### 4.2 模型

```
Qwen3-8B, revision b968826d9c46dd6066d109eabc6255188de91218
16,381,516,776 B = 15.26 GiB, 5 分片（逐片 size 与 HF 元数据精确一致）
结构：36 层 / hidden 4096 / 32 attn heads / 8 kv heads / head_dim 128 / vocab 151936
```

**每 token KV = 2 × 36 × 8 × 128 × 2 B = 144.0 KiB**（bf16）。这条推翻了 `AGENT.md` A.4 原先"≈128 KiB"的粗估（差 12.5%），已按实测更正。

### 4.3 显存与容量（最终 conf 下）

| 项 | 值 |
|---|---|
| `gpu_memory_utilization` | 0.85（请求 20.4 GiB；默认 0.9 会因 free < requested 启动即报错） |
| `max_model_len` | 2048 |
| `max_num_batched_tokens` | 16,384 |
| `max_num_seqs` | 15 |
| KV 池 | **20,992 token**（328 blocks × 64） |
| 峰值显存 | 23,414 MiB / 24,576（`nvidia-smi`；torch 计数不可用，见 known_gaps） |

批大小由两个闸共同决定：

```
batch = min(max_num_seqs, KV_tokens / 批内平均token, max_num_batched_tokens / 批内平均token)
      -> 200 tok: 15 条   1000 tok: 15 条   2048 tok: 8 条
```

token 预算取 16384 的理由不是吞吐，而是**让约束来自物理层**：预算 4096 时 15×1000 的批只能进 4 条，那个 4 是我们配的旋钮造成的假象，会和"KV 装不下"混在一起，S3 的转折点就解释不清。

### 4.4 计时精度（G0 的两条硬指标）

**双路 CPU 对齐**（我方 `perf_counter_ns` vs 引擎 `RequestStateStats`），服务路径三次连跑一致：

| 段 | 我方 − 引擎 |
|---|---|
| prefill | 1.5 ~ 1.7 ms |
| ttft | 0.8 ~ 0.9 ms |
| 逐点（enqueued / ps / first_token / finish） | −0.9 / −0.8 / +0.8 / +0.6 ms |

**GPU 事件对齐**（nsys，CUDA Profiler API 卡窗口，`--cuda-graph-trace=node`）：

| case | 我方窗口 | 引擎窗口 | GPU span | Δ vs 我方 |
|---|---|---|---|---|
| prefill_only（1 token） | 66.06 ms | 63.96 ms | **62.65 ms** | **−3.42 ms** |
| decode64（64 token） | 1583.98 ms | 1581.60 ms | **1580.44 ms** | **−3.54 ms** |

两段差额可解释：我方 − GPU ≈ 3.5 ms 是 CPU 提交 + 结果回传 + sync；引擎 − GPU ≈ 1.2 ms 是引擎调度到首个 kernel 开跑。GPU 忙占比 95.9% / 98.2%，窗口内没有空洞。

### 4.5 容量标定（三档到达率）

200 tok 输入 / 64 tok 输出、seed 101、七档各 20 s、服务只起一次：

| rps | 提交 | 成功 | TTFT p95 | 引擎排队 p95 | client_lag p99 |
|---|---|---|---|---|---|
| 0.5 | 8 | 8 | 120.7 ms | 0.02 ms | 5.30 ms |
| 1.0 | 19 | 19 | 151.0 ms | 0.02 ms | 2.69 ms |
| 2.0 | 39 | 39 | 217.2 ms | 0.02 ms | 2.29 ms |
| 3.0 | 53 | 53 | 185.8 ms | 0.01 ms | 1.60 ms |
| **3.5** | 66 | 66 | **201.9 ms** | 0.01 ms | 2.28 ms |
| **3.75** | 75 | 75 | 200.9 ms | **77.7 ms** | 2.20 ms |
| **4.0** | 83 | 83 | **563.2 ms** | **425.8 ms** | 2.15 ms |

三点结论：

1. **拐点极陡**：3.5 → 3.75 rps 排队从 0.01 跳到 77.7 ms，中间态不存在。所以 mid 档只能定义为"排队出现前的最高档"。
2. **3.75 已在排队，TTFT 却没坏**（200.9 vs 201.9），因为积压被批在一起处理、prefill 摊薄了。**这直接决定 S4/S5 的判据：看 `engine.queue_wait`，不能只看 TTFT。**
3. 4.0 才是真过载，且成功率仍是 1.0（只慢不拒），说明"成功率"这个指标对过载不敏感，S3 必须同时报 TTFT 与排队。

## 5. 预注册的 SLO

| 项 | 值 | 推导 |
|---|---|---|
| 短请求 P95 TTFT | **250 ms** | mid 档（3.5 rps）实测 201.9 × 1.2，向上取整到 10 ms |
| 可用性 | 0.995 | 分母 = 提交数，rejected / timeout 单列 |
| 告警：TTFT p95 | > 250 ms / 30 s | 与 SLO 同源 |
| 告警：引擎排队 p95 | > 50 ms / 30 s | 我方准入队列 S0 直通（0.05 ms），无判别力 |
| 告警：错误率 | > 0.01 / 30 s | 分母 = 提交数 |
| 混叠对照容差 | 10% | S5 两组 P95 对齐用，跑数据前写死 |

判别力自检：3.5 与 3.75 都通过（201 / 200），只有 4.0 违约（563）——正好卡在真实退化点，不早也不晚。

## 6. 决策记录（详见 ADR 0001）

| # | 决策 | 一句话理由 |
|---|---|---|
| D-1 | 依赖全走国内镜像 | github / apt 不可达 |
| D-2 | venv 放 ext4，不放 `/mnt/d` | drvfs 的 chmod/软链不可靠，且小文件 IO 会污染 tokenize 耗时 |
| D-3 | FlashInfer 缺失不补 | sm_86 后端优先级里 FLASH_ATTN 在前，补了反而让 prefill 路径漂移 |
| D-4 | `util` 起点 0.85 | 基数取总显存，0.9 会启动即报错 |
| D-5 | 拉模型必须 `HF_HUB_DISABLE_XET=1` | Xet 的 CAS CDN 连不通，会跑到一半崩 |
| D-6 | 必须装 C 编译器 | inductor 要有本机编译器，镜像里一个都没有 |
| D-7 | 峰值显存只取 `nvidia-smi` | 引擎在独立进程，主进程 torch 计数恒 0 |
| D-8 | 引擎时间戳两个时钟域，不许混算 | 混算 ttft 得 −1.79e12 ms |
| D-9 | 缓存开关会改 KV 池（26,624 → 32,256 → 20,992） | 报数必须带配置前提 |
| D-10 | 首请求有 10–70 ms 一次性开销 | 每 run 必须 warmup 并剔除 |
| D-11 | `max_num_batched_tokens` 是第二道闸 | 2048 时装不下 15×200 的批 |
| D-12 | nsys 装 NVIDIA 仓库版 + Profiler API 卡窗口 | Ubuntu 源自带版本认不了 CUDA 13 |
| D-13 | 三档到达率与 SLO 推导 | 见 §4.5 / §5 |

**为什么关掉 prefix caching 与 chunked prefill**（这两条会影响报告结论的解释范围，单独说明）：

- `prefix caching` 让 prefill 变成"历史的函数"：命中前缀就跳过。而负载器要用固定 prompt 池重放，命中率会随 run 漂移，制造"服务越跑越快"的假趋势。
- `chunked prefill` 把一次 prefill 切成多块并与别的请求的 decode 混批，`first_token − processing_start` 就不再是"这批的 prefill"，也与 barrier 组批的"整批同时 prefill"前提冲突。

代价必须写明：**这两个开关在生产里默认开启，关掉意味着本项目的负载不是线上原样**。这是为归因可控做的取舍，属 validity threat，终稿要如实写，不许包装成"这就是生产配置"。

## 7. 踩过的坑与修法

| 现象 | 根因 | 修法 | 证据 |
|---|---|---|---|
| vLLM 起不来：`Failed to find C compiler` | Ubuntu 26.04 WSL 镜像无任何 C 编译器 | apt 换阿里云源 + `build-essential` | D-6 |
| 下载 30 min 后崩 `CAS Client Error` | HF 默认 Xet，CAS CDN 不可达 | `HF_HUB_DISABLE_XET=1` 续传 | D-5 |
| 第二路 ttft = −1.79e12 ms | `arrival_time` 是 wall clock，其余是 monotonic | 引擎侧 ttft 用"我方 arrived + 引擎 first_token"；加时钟域断言 | D-8 |
| `nsys stats --format csv` 解析 100% 失败 | 进度行混进 stdout 被当表头 | 改读 sqlite | D-12 |
| sqlite 时有时无、0 字节不覆盖 | `nsys export` 落盘命名不统一 | 先探测真库再回退重新生成 | D-12 |
| 扫描脚本卡 10 min、CPU 95% | `_mk_prompt` while 循环每次只涨 ~12 token | 改解析式计算重复次数（py-spy 定位） | commit `a75f3a0` |
| 负载器预热发 0 条 | 先抽间隔再判窗口，短窗口全被跳过 | 首条在 t0 立即发 | D-13 |
| `Thread.join` 报 TypeError | 属性 `_stop` 覆盖了 `Thread._stop()` | 改名 `_halt` | 同上 |

## 8. known_gaps（S0 结束时仍未做到 / 有口径限制）

1. **GPU 对齐用的是离线引擎，不是服务进程。** `cudaProfilerStart` 必须在被采集进程内调用，服务在另一进程够不到。因此 GPU 对齐在"同配置的离线 LLM"上做，服务路径的对齐由双路 CPU 验证覆盖。两者互补，但不是同一件事。
2. **nsys 的 node 级 graph 追踪有开销。** decode64 的绝对时长（1.58 s）比不追踪时（约 1.54 s）略长。三个量在同一 run 内测得，偏差结论不受影响，但绝对值不能直接引用到这个 case 之外。
3. **KV 池不是常量。** 同一预算两次跑差 16%（27,136 vs 32,256），因为 extensible KV cache 按"预热+cudagraph 后实测空闲显存"定容。**S3 之前必须用显式 `--kv-cache-memory` 钉死**，否则"批上限"本身成了观测量。
4. **标定是 exploratory，单 seed、样本偏小。** 最低档只有 8 条样本，"p99"实际等于 max；0.5 rps 出现的 5.30 ms `client_lag` 是 `asyncio.sleep` 唤醒抖动，不是服务延迟。2.0 档的 p95（217）高于 3.0 档（186）也是样本噪声。**这些数不构成实验数据**，只用于定档与定 SLO。
5. **只用短输入标定。** 长输入（1114 tok）只验过单条不 OOM（prefill 254–256 ms），没有做过长短混合的到达率标定。
6. **`torch.cuda` 显存计数在本项目不可用**（引擎在 EngineCore 独立进程，主进程恒 0）。所有显存数字来自 `nvidia-smi` 采样，500 ms 粒度，瞬时峰值可能被漏采。
7. **零散口径偏离**：本阶段所有测量都在桌面/WSLg 占用约 2.6 GB 的状态下做，若用户关掉浏览器等，显存与容量都会变，需重新实测。

## 9. 复现方式

```bash
# 环境（幂等，逐步硬门禁）
bash scripts/s0_bootstrap.sh

# 模型完整性
~/.venvs/p1/bin/python scripts/verify_model.py ~/models/Qwen3-8B

# 服务验收（SSE + 五段 + 双路对齐）
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s0_verify_service.py

# GPU 事件对齐（需要 nsys）
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s0_gpu_align.py

# 三档到达率标定（含 SLO 建议）
PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s0_calibrate_arrival.py
```

## 10. 对后续阶段的影响

| 阶段 | 受影响的地方 |
|---|---|
| S1 | `client_lag` 检查要在 ≥30 s 窗口做；落库必须存五段原始 ns，派生量现算 |
| S2 | 组批器必须同时过 KV 与 token 预算两道闸，且 token 预算要显式给、不能吃默认 2048 |
| S3 | 开跑前用 `--kv-cache-memory` 钉死 KV；每 run 开头发 warmup 并剔除；报 TTFT 时必须同时报 `engine.queue_wait`，否则 3.75 rps 那种"排了但 TTFT 没坏"的状态会被漏掉 |
| S4/S5 | 判"是否排队"以 `engine.queue_wait` 为主，TTFT 为从；阈值已预注册在 `conf/slo.yaml` |
| 终稿 | §6 的"关闭两个缓存开关"必须写进 validity threat，不许当成生产配置描述 |

## 11. 下一步

S1（正常闭环）：`src/p1/observe/schema.sql`（7 张表）、SQLite writer、正式 open-loop 负载器（同 seed 序列 hash 校验）、`make run / replay / accept`、`client_lag` 分布检查。

门禁 G1：同 seed 重放序列 hash 一致；`client_lag` P99 < 5 ms；一条命令起停。
