# ADR 0001 — S0 环境落地：镜像、venv 位置、attention 后端

- 日期：2026-12-08
- 状态：已生效（S0 清单 1–3）
- 相关：`AGENT.md` A.1/A.2/A.3、`PLAN.md` §3、`scripts/s0_bootstrap.sh`

## 背景

S0 前三步要在 WSL2 里拿到可用 GPU + Python 3.12 + vLLM。本机实测有几个与"标准教程"不符的现实约束，必须先做决策再动手，否则后面所有耗时口径都可能被污染。

## 实测约束

| 项 | 实测值 | 影响 |
|---|---|---|
| `github.com` | 不可达（15 s 超时，0 字节） | `uv` 官方安装脚本、`python-build-standalone` 官方下载全废 |
| `archive.ubuntu.com` | 403 | apt 装 Python 3.12 的路断掉 |
| `pypi.org` | ~1.4 MB/s | 2 GB 依赖要 25 min+ |
| `mirrors.aliyun.com/pypi` | ~6.5 MB/s | 采用 |
| `mirror.nju.edu.cn` (github-release 镜像) | 200，0.12 s | 采用 |
| WSL 根盘 | ext4，954 GB 可用 | 采用 |
| `/mnt/d` | drvfs | 不采用 |
| 桌面/WSLg 已占显存 | ~2.6 GB（总 24 GB） | `gpu_memory_utilization` 上限被压 |

## 决策

### D-1 全部依赖走国内镜像

`uv` 从阿里云 PyPI 取 wheel 手工落地（`~/.local/bin/uv`），Python 3.12 走 `UV_PYTHON_INSTALL_MIRROR` 指向 NJU 的 python-build-standalone 镜像，pip 依赖走 `UV_DEFAULT_INDEX`。

后果：**离线可复现性依赖镜像存活**。已在 `facts.json` 记下镜像地址；`make env` 必须把这些地址写进脚本，不许硬编码 pypi.org。

### D-2 venv 放 ext4（`$HOME/.venvs/p1`），不放仓库内的 `/mnt/d/AIOps/.venv`

理由按重要性排序：

1. `/mnt/d` 是 drvfs，`chmod` 与软链语义不完整，venv 里的 `bin/python` 链接与可执行位不可靠。
2. drvfs 小文件 IO 慢。`tokenizers` 加载词表和 Python 冷启动 import 都走这条路，会直接抬高三项后续要单列的量：tokenize 单条耗时、服务启动、`client_lag` 的本底噪声。
3. AGENT.md 红线之一是把 CPU tokenize 瓶颈误当成 GPU 排队；在 drvfs 上这个误判概率显著变高。

代价：venv 不在仓库里，换机器要重跑 `scripts/s0_bootstrap.sh`。已通过 `VENV_DIR` 环境变量留了覆盖口，`make env` 会固定使用该路径。

### D-3 FlashInfer 内核缺失不补

启动时会有告警：`FlashInfer kernels are disabled: flashinfer-cubin is not installed and nvcc/ninja missing`。

查 vLLM 0.34 的 `vllm/platforms/cuda.py::_get_backend_priorities`：sm_86（非 MLA、非 sm100）的优先级是

```
FLASH_ATTN > FLASHINFER > TRITON_ATTN > FLEX_ATTENTION
```

且 `vllm.vllm_flash_attn.flash_attn_varlen_func` 随 vllm wheel 自带、可正常导入。所以 **sm_86 上不会落到 FlashInfer**，该告警对本次实验无影响。

补充理由：若强行 `vllm download-kernels` 拉 cubin，反而会让 attention 后端在"编译版 FlashInfer"和"自带 FlashAttention"之间漂移，而 attention 实现直接改变 prefill 段耗时——这正是本实验要测的量。**保持默认、记录实际后端**比补齐内核更安全。

风险：换到 sm90+ 的机器时该结论失效，必须重新确认后端。

### D-4 `gpu_memory_utilization` 起点定 0.85，且不许用默认 0.9

`0.9 × 24576 = 22118 MiB`，而桌面已占 ~2.6 GB，实际空闲约 21700 MiB。vLLM 0.34 在 `vllm/v1/worker/utils.py::request_memory` 里按

```
requested_memory = ceil(init_snapshot.total_memory * gpu_memory_utilization)
```

计算，基数取的是**总显存**（24 GiB），然后再和 `free_memory` 比对。所以默认 0.9 会在启动时因 `free < requested` 直接抛 ValueError，而不是等到 OOM。

0.85 × 24576 = 20890 MiB，留 ~3.6 GB 给桌面，是安全起点。

另注：`torch.cuda.mem_get_info()` 在 WSL/WDDM 下报的空闲（23074 MiB）比 `nvidia-smi`（21714 MiB）高约 1.3 GB，**显存判断一律以 `nvidia-smi` 为准**，不拿 torch 的口径做依据。

### D-5 模型权重下载必须关掉 Xet 传输

首次 `hf download Qwen/Qwen3-8B` 跑到 30 min、12 GB 时报：

```
RuntimeError: Task error: File reconstruction error: CAS Client Error:
error sending request for url (https://us.aws.cdn.hf.co/xorbs/default/...)
```

HF 现在默认走 Xet 内容寻址存储，其 CAS 落在 `us.aws.cdn.hf.co`，本机连不通。而普通 LFS 的 `resolve` 端点实测 8.5 MB/s 正常。

处理：`HF_HUB_DISABLE_XET=1 hf download ...` 续传，已完成的 4 个分片被跳过，剩 4 GB 用 5m42s 补齐（约 12 MB/s）。

后果：**所有拉模型的地方都要带 `HF_HUB_DISABLE_XET=1`**，包括以后 `make env`。不然后台表现为"跑到一半莫名失败"，而不是"连不上"。

### D-6 必须装 C 编译器，否则 vLLM 根本起不来

首次单条生成直接失败，报错链是 vLLM → EngineCore → `torch.compile`：

```
torch._inductor.exc.InductorError: RuntimeError: Failed to find C compiler.
Please specify via CC environment variable or set triton.knobs.build.impl.
```

vLLM 0.34 默认 `compilation_config.mode = VLLM_COMPILE`（inductor 后端），inductor 生成的 C++ 代码要本机编译器。而 Ubuntu 26.04 WSL 镜像里 **一个 C 编译器都没有**（`gcc`/`cc`/`clang`/`make` 全部缺失，只有 `ld`）。

修复：
1. `archive.ubuntu.com` / `security.ubuntu.com` 在本机 403 → 把 `/etc/apt/sources.list.d/ubuntu.sources` 的 URI 换成 `mirrors.aliyun.com`（原文件备份为 `.bak`）。
2. `apt-get install build-essential` → gcc/g++ 15.2.0、make 4.4.1。

注意两个次生影响：
- 首次启动多花 **11.7 s** 做 torch.compile（缓存落在 `~/.cache/vllm/torch_compile_cache/`，二次加载复用）。
- 编译器换了（gcc 15）可能让 inductor 产物不同 → 若以后重装工具链，必须视为"环境变更"，不许与旧 run 混比（同 AGENT.md A.3 的精神）。

### D-7 峰值显存只能取 nvidia-smi，不能取 torch 计数

vLLM V1 把引擎放在独立 `EngineCore` 进程，主进程里 `torch.cuda.memory_allocated()` 恒为 **0.0 MiB**。第一次跑出来的 facts 里这个字段是 0，不是测量失败，是架构决定的。所有显存结论一律用 `nvidia-smi`（与 D-4 同一条口径）。

### D-8 引擎时间戳有两个时钟域，混算会得到 -1.79e12 ms

第一版双路对齐跑出来的 `ttft` 第二路是 `-1796701942717.53` ms。原因是 vLLM `RequestStateStats` 里：

| 字段 | 时钟 |
|---|---|
| `queued_ts` / `scheduled_ts` / `first_token_ts` / `last_token_ts` | `time.monotonic()`，与本进程 `perf_counter_ns()` **同域**（同机同 CLOCK_MONOTONIC），可直接相减 |
| `arrival_time` | **wall clock（epoch 秒）**，量级 ~1.79e9 |

减了 `arrival_time` 就得到 -1.79e9 秒。这正是 AGENT.md B.6 说的"跨进程时钟偏移单列，不许混进耗时差值"。

修法（已落在 `src/p1/metrics/timing.py`）：
- 段级量只用 monotonic 四个点；
- 引擎侧 ttft = `first_token_ts` − **我们的 arrived**（同域），而不是减 `arrival_time`；
- `engine_points()` 把 `arrival_wallclock_s` 单独拎出来并标注"不同域"，不参与任何减法；
- 验收脚本加了一条硬断言：两路 `first_token` 差必须 < 50 ms，否则判定"又把 wall clock 混进来了"。真混了会差 ~1.8e9 ms，一眼可辨。

### D-9 缓存开关会改变 KV 池容量（26,624 → 32,256）

关掉 `enable_prefix_caching` 与 `enable_chunked_prefill` 后，同一 util 0.85 下 KV 池从 416 blocks（26,624 token）涨到 **504 blocks（32,256 token）**，+21%。

原因：两个开关都会额外占显存（prefix cache 的 block 池、chunked prefill 的额外 workspace 与更大的激活峰值），关掉后省下的显存全进了 KV 池。

后果：**任何 KV 容量数字都必须带配置前提**，否则跨 run 不可比。`max_num_seqs` 也随之从 13 改为 15（32,256/2048）。

### D-10 首个请求有 10–70 ms 的一次性开销

服务启动后的第一条请求，我方 `queue_wait` 明显偏高：三次测得 69.7 ms / 10.8 ms / 10.3 ms，之后所有请求稳定在 0.06–0.10 ms。引擎侧 `queued→scheduled` 始终 ≈0.01 ms，所以这段延迟发生在**我方服务进程**（首次生成路径的懒初始化），不是引擎排队。

处理：验收脚本固定先发一条 warmup 请求并单独记录；S3 每个 run 开始时也必须发 warmup 并把它剔出统计，否则低到达率窗口里它会被算进 P95。

### D-11 关掉 chunked prefill 后，`max_num_batched_tokens` 成了第二道闸

vLLM 0.34 里（`vllm/engine/arg_utils.py` 3228–3238）：

- 默认 `max_num_batched_tokens = 2048`（`SchedulerConfig.DEFAULT_MAX_NUM_BATCHED_TOKENS`）；
- 当 `enable_chunked_prefill=False` 且未显式给值时，取 `max(max_model_len, 2048)` —— 我们 `max_model_len=2048`，所以**实际就是 2048**。

含义：**单步最多调度 2048 个 token**。因为 chunked prefill 关了，一个请求的 prefill 必须整段落在同一个 step 里。

后果（直接打脸 D6）：

```
目标 batch = 15 条 × 200 token = 3000 token > 2048
-> 引擎只会在第一步 prefill 约 10 条，剩下 5 条排到第二步
-> "整批同时提交 = 整批同时 prefill" 不成立
-> G2 的"批次边界与引擎侧执行一致"必然验证失败
```

所以 **token 预算不是 S2 的可选项，是 S0 必须给出的数**：批内 `sum(prompt_tokens)` 必须 ≤ `max_num_batched_tokens`，而这个值要和 KV 池抢显存：

- 关掉 chunked prefill 让 KV 从 26,624 涨到 32,256 的部分原因，正是引擎按 `max_num_batched_tokens=2048` 分配的激活/临时 buffer 变小了；
- 把 token 预算抬上去，这块显存会被吃回去，KV 池相应缩小。

**待测**：在 `util=0.85`、`max_num_seqs=15` 下，把 `max_num_batched_tokens` 从 2048 逐步抬高（4096 / 8192 / 目标 batch 总量），记录每次的激活峰值、KV token 数、是否 OOM，取"能装下目标 batch 且留得住桌面显存"的值。这就是 PLAN §3 的"token 预算上限"。

**扫描结果（2026-12-08，`util=0.85`、`max_num_seqs=15`、缓存开关全关、批量 15×200 tok、长输入 1114 tok）**

| token 预算 | KV 池 token | 单 step 最大同批条数 | 峰值显存 | 最低空闲 | 长输入 1114 tok |
|---|---|---|---|---|---|
| 2,048 | 32,256 | **10**（拆成 1+10+4） | 23,535 MiB | 788 MiB | OK 255 ms |
| 4,096 | 32,256 | **14**（1+14） | 23,625 MiB | 698 MiB | OK 254 ms |
| 8,192 | 28,672 | 14 | 23,121 MiB | 1,202 MiB | OK 254 ms |
| 16,384 | 20,992 | 14 | 23,141 MiB | 1,182 MiB | OK 256 ms |

读法与结论：

1. **2048 确实不够**：15 条 200-token 的批被拆成 1 + 10 + 4，同 step 最多 10 条。原判断成立。
2. 那张表里"永远有一个落单的 1"是**客户端逐条 `add_request` 造成的**，不是引擎拆批——所以判定改用 `first_token_ts` 聚类，而不是 `scheduled_ts` 离散度（后者会把提交延迟误读成拆批）。
3. **取 16384 的理由不是吞吐，是"让约束回到物理层"**：预算 4096 时 15×1000 token 的批只能进 4 条，这个 4 是我们配的预算造成的假象，会和"KV 装不下"混在一起，S3 的转折点就解释不清了。16384 下 15×1000 能进 15 条，卡它的是 KV 20,992 与 `max_num_seqs=15`，都是物理/架构约束。
4. **KV 池同一预算下会漂移**：预算 4096 两次跑分别得到 27,136 与 32,256（差 16%）。这是 extensible KV cache 按"预热+cudagraph 后实测空闲显存"定容的结果，桌面占用一变它就变。**S3 之前必须用显式 `--kv-cache-memory` 钉死**，否则"批上限"本身成了观测量。
5. 长输入不会顶爆：1114 token 单条在任何预算下都正常，prefill 254–256 ms，峰值显存与短输入几乎相同（23.4 vs 23.5 GiB）。chunked prefill 关闭在这个长度上没有显存问题。

### D-12 GPU 事件对齐：nsys 从 NVIDIA 仓库装，窗口用 Profiler API 卡

**装法**：Ubuntu multiverse 只有 `nsight-systems 2023.4`，那个版本认不了 CUDA 13（本机 runtime 13.0）。改用 NVIDIA 的 WSL 仓库：

```
https://developer.download.nvidia.com/compute/cuda/repos/wsl-ubuntu/x86_64/
  nsight-systems-2026.1.3_2026.1.3.425-1_amd64.deb   (421 MB, 13 MB/s, 32 s)
```

**为什么不直接 profile 服务**：`cudaProfilerStart/Stop` 必须在被采集的进程内调用，服务是另一个进程，客户端调不到。所以用离线 `LLM`（配置从 `conf/service/default.yaml` 读，引擎与服务的完全一致）跑两条 case：

| case | max_tokens | 目的 |
|---|---|---|
| `prefill_only` | 1 | 窗口内只有 prefill，直接对 prefill 段 |
| `decode64` | 64 | 窗口内 prefill + 64 步 decode，对合计 |

服务路径本身的计时一致性另由 `s0_verify_service.py` 的双路（我方 vs `RequestStateStats`）验证，两者互补，不互相替代。

**必须加 `--cuda-graph-trace=node`**：vLLM 的 decode 走 CUDA graph，不加这个只有一次 "graph launch" 记录，拿不到 kernel 级时间线。

**结果（2026-12-08，两次独立运行）**

| case | 我方窗口 | 引擎窗口 | **GPU span** | Δ vs 我方 | Δ vs 引擎 | 内核数 | GPU 忙占比 |
|---|---|---|---|---|---|---|---|
| prefill_only | 66.06 ms | 63.96 ms | **62.65 ms** | **−3.42 ms** | −1.32 ms | 418 | 95.9% |
| decode64 | 1583.98 ms | 1581.60 ms | **1580.44 ms** | **−3.54 ms** | −1.16 ms | 30,974 | 98.2% |

第一次手工解析的结果是 −3.08 / −3.16 ms，与上表同量级，结论稳定。**最大偏差 3.54 ms < 5 ms，G0 的 GPU 事件口径达成。**

两段差额可解释且方向一致：

```
我方窗口 - GPU span ≈ 3.5 ms   CPU 提交 + 结果回传 + 一次 sync
引擎窗口 - GPU span ≈ 1.2 ms   引擎内部调度到首个 kernel 真正开跑
```

**踩的两个坑**（都在 `scripts/s0_gpu_align.py` 里注释了）：

1. `nsys stats --format csv` 会先把 `Generating SQLite file ...` 这类进度行打到 stdout，`csv.DictReader` 会把它当表头——第一版 100% 解析失败。改读 sqlite。
2. `nsys export -o <prefix>` 的落盘命名不统一：有时写 `<prefix>.sqlite`，有时写无扩展名的 `<prefix>`；而且同名 0 字节 db 不会被覆盖，导致后续 `stats` 静默复用空库。处理方式：先探测哪个候选文件真有 `CUPTI_ACTIVITY_KIND_KERNEL`，没有就删掉 0 字节残留再让 `stats` 重新生成。

**口径说明（写报告时要带上）**：nsys 的 node 级 graph 追踪本身有开销，所以 decode64 的绝对时长（1.58 s）比不做追踪时（约 1.54 s）略长。但三个量在同一 run 内测出，偏差结论不受影响。

### D-13 三档到达率标定：容量拐点 3.5~3.75 rps

七档 20 s 窗口（200 tok 输入 / 64 tok 输出、种子 101、服务只起一次、档间冷却 5 s）：

| 到达率 rps | 提交 | 成功 | TTFT p95 | 引擎排队 p95 | client_lag p99 |
|---|---|---|---|---|---|
| 0.5 | 8 | 8 | 120.7 ms | 0.02 ms | 5.30 ms |
| 1.0 | 19 | 19 | 151.0 ms | 0.02 ms | 2.69 ms |
| 2.0 | 39 | 39 | 217.2 ms | 0.02 ms | 2.29 ms |
| 3.0 | 53 | 53 | 185.8 ms | 0.01 ms | 1.60 ms |
| **3.5** | 66 | 66 | **201.9 ms** | **0.01 ms** | 2.28 ms |
| **3.75** | 75 | 75 | 200.9 ms | **77.7 ms** | 2.20 ms |
| **4.0** | 83 | 83 | **563.2 ms** | **425.8 ms** | 2.15 ms |

三个读法：

1. **拐点极陡**：3.5 → 3.75 rps 之间引擎排队从 0.01 ms 跳到 77.7 ms，中间态不存在。所以"mid 档"不能定义为"排 10~50 ms 的档"（那种档没有），只能定义为**排队出现前的最高档**。
2. **3.75 排队但 TTFT 没坏**：排队 77.7 ms 而 TTFT p95 仍是 200.9 ms，与 3.5 持平。原因是积压的请求被批在一起处理，单请求的 prefill 摊薄了。**只看 TTFT 会漏掉这一刻的排队**——这正是 S4/S5 要靠 `engine.queue_wait` 而非 TTFT 来判"是否已排队"的理由。
3. **4.0 才真正过载**：TTFT 563 ms（2.8 倍）、排队 425.8 ms。所以 high 档取 4.0，3.75 记为容量边界证据。

定档与 SLO：

```
low  = 0.5 rps   轻载基线
mid  = 3.5 rps   排队出现前的最高档（健康上限）
high = 4.0 rps   过载（TTFT >= 1.5x mid 且排队 > 50 ms）
SLO  = 250 ms    = mid 的 TTFT p95 (201.9) x 1.2 向上取整到 10 ms
```

`client_lag`：3.5 / 4.0 rps 下 p99 = 2.12 / 1.98 ms，**在 G1 的 5 ms 之内**。0.5 rps 那一档出现过 5.30 ms 的单点，那是 `asyncio.sleep` 的唤醒抖动（8 个样本里 1 个，p99 就等于 max），不是服务延迟。S1 若在低到达率窗口跑 `client_lag` 检查，应使用 ≥30 s 窗口累积样本，或把调度改成"sleep 到 t-1 ms 再自旋"，否则会被单点抖动误判。

**负载器自身的一个 bug**（已修）：第一版"先抽泊松间隔再判窗口"，导致短窗口里一条都发不出去——预热阶段直接发了 0 条请求。改成首条在 t0 立即发，之后按间隔推进。

## 落地证据

- 脚本：`scripts/s0_bootstrap.sh`（幂等，逐步硬门禁；已含 STEP 2b 编译器检查）
- 单条生成：`scripts/s0_single_generation.py`，产物 `artifacts/logs/s0_gen_20261208-113740/`（gitignore）
- 服务验收：`scripts/s0_verify_service.py`，产物 `artifacts/logs/s0_svc4/`（PASS）
- token 预算扫描：`scripts/s0_sweep_token_budget.py`，产物 `artifacts/logs/s0_budget_sweep2/sweep.json`
- GPU 对齐：`scripts/s0_gpu_align.py`，产物 `artifacts/logs/s0_gpu_align3/align.json`（PASS）
- 到达率标定：`scripts/s0_calibrate_arrival.py`，产物 `artifacts/logs/s0_calibration2/`（calibration.json + 每档 records）
- 原始输出：`artifacts/logs/s0_20261208-103801/facts.json`（gitignore，不随仓库走，关键值已回填 `PLAN.md` §3）
- 版本锁定：Python 3.12.16 / uv 0.13.10 / vLLM 0.34.0 / torch 2.14.0+cu130 / CUDA runtime 13.0 / driver 621.24 / gcc 15.2.0

### 单条生成实测（2026-12-08，`max_model_len=2048`, `util=0.85`, `max_num_seqs=32`）

| 项 | 值 |
|---|---|
| 启动到可用 | 40.1 s（其中 torch.compile 11.7 s，权重加载 7.4 s） |
| attention 后端 | `FLASH_ATTN`（候选 `[FLASH_ATTN, FLASHINFER, TRITON_ATTN, FLEX_ATTENTION]` 中选第一个可用的） |
| 设备空闲（启动时） | 22.68 / 24.0 GiB |
| 权重占用 | 15.27–15.32 GiB |
| 峰值激活 | 1.27 GiB |
| CUDAGraph | 0.13 GiB |
| KV 池 | 3.81 GiB = **26,624 token**（416 blocks × 64）；2048 上下文下并发上限 13.00x |
| 峰值显存（nvidia-smi） | 加载后 23,121 MiB → 生成后 23,414 MiB / 24,576 |
| 单条延迟 | 短 11 tok → 64 tok 用 1.40 s；长 384 tok → 64 tok 用 1.49 s |

### 服务与五段计时实测（2026-12-08，`conf/service/default.yaml`，3 次连续运行一致）

| 项 | 值 |
|---|---|
| 启动到 ready | 首个进程 45 s，之后 22 s / 32 s（torch.compile 缓存命中，`startup_seconds` 17.5 s） |
| KV 池 | **32,256 token**（504 × 64）—— 关掉两个缓存开关后的容量 |
| 双路对齐（段级，我方−引擎） | prefill Δ 1.5–1.7 ms；ttft Δ 0.8–0.9 ms；decode_span Δ −0.1~−0.2 ms |
| 双路对齐（逐点，ms） | enqueued −0.8、processing_start −0.7、first_token +0.8、finish +0.6 |
| tokenize（单列） | 11 tok / 201 tok / 16 tok → 0.225 / 0.618 / 0.198 ms |
| 单流 decode 速率 | ≈42.2 tok/s |
| 首请求额外开销 | warmup 的 `queue_wait` 10.3 ms，其后稳定 0.07 ms（D-10） |

> 逐点差 <1 ms 证明两路同域且观测开销可忽略；段级 prefill 差 ~1.6 ms 来自"我方 processing_start 早于引擎 scheduled_ts"，属正常链路延迟，不是计时错误。

> 版本一旦变了就是新的实验组（AGENT.md A.3），不许与旧 run 混比。
