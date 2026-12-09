"""【失败路径留档，别直接跑】S3 想直接采服务进程的 GPU 时间线，在本机走不通。

三条路都试过（2026-12-09）：
  - `--cuda-trace-scope=system-wide`：WSL 非 root、paranoid=2，`nsys status --environment`
    报 "CPU Profiling Environment (system-wide): Fail"，报告里 0 条 CUDA 活动；
  - 默认 `process-tree`：vLLM V1 的 EngineCore 是 spawn 出来的子进程，报告里只剩
    53 条 RUNTIME、0 条 KERNEL——CUPTI 注入没跟进去；
  - `VLLM_ENABLE_V1_MULTIPROCESSING=0`：只对离线 LLM 生效，AsyncLLM 仍起 EngineCore
    （日志里仍有 87 行 `EngineCore pid=`）；
  - `nsys profile --attach-pid`：2026.1.3 没有这个选项。

**能用的替代**见 `scripts/s3_gpu_step_align.py`（离线单进程 + NVTX 区间）。
本文件保留两个作用：① 把上面三条失败路径的现场留在代码里，避免以后重试；
② 提供 `kernels_from_report()`（nsys 报告 → kernel 时间线），被 step_align 复用。

做法（与 S0 的 `s0_gpu_align.py` 的区别：那次采的是离线 LLM，这次必须采**服务进程**，
因为批次边界在服务层的组批器里）：

  1. 用 nsys 包住 `python -m p1.service.app` 起服务；
  2. 外部用正式的 open-loop 负载器打一段短流量（默认 3.0 rps × 12 s）；
  3. SIGINT 停服务，让 nsys 落盘；
  4. 从 nsys 导出的 sqlite 里取 kernel 的 [start, end]，与客户端拿到的
     `processing_start_ns`（= 整批 submit）与 `first_token_ns` 对齐。

**这不是一次实验 run**：nsys 有开销，延迟数字不可与主矩阵比；它只产出对齐证据。
所以不起 run_id、不进观测库，产物落 artifacts/gpu_timeline/。

CUDA graph 用 `--cuda-graph-trace=graph`（不是 node）：decode 在 vLLM 里是 graph replay，
node 级会把每一步展开成上千条记录、报告上百 MB；而 prefill 是 eager 的，graph 模式下
仍然是一条条真 kernel——正好是我们要看的。

跑法（WSL 内，仓库根）：
  PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_gpu_timeline.py
  PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_gpu_timeline.py --policy budget
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

NSYS = "nsys"
OUT_DIR = REPO / "artifacts/gpu_timeline"


def port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def start_profiled_service(cfg: str, port: int, prefix: Path, cuda_scope: str,
                           uniproc: bool) -> subprocess.Popen:
    """nsys 包住服务。SIGINT 给 nsys，它会转发给子进程并在子进程退出后落盘。

    采不到 kernel 的两个原因（都实测过）：
      - `--cuda-trace-scope=system-wide`：WSL 非 root、paranoid=2 -> `nsys status
        --environment` 直接报 "CPU Profiling Environment (system-wide): Fail"，采不到东西；
      - 默认 `process-tree`：vLLM V1 的 EngineCore 是 spawn 出来的子进程，报告里只剩
        53 条 RUNTIME、0 条 KERNEL —— 注入没跟进去。
    所以用 `VLLM_ENABLE_V1_MULTIPROCESSING=0` 把引擎放回本进程（S0 就是单进程采到的）。
    **代价**：少了一次 API 进程 -> EngineCore 的 IPC 跳，绝对延迟不可与主矩阵比；
    批次语义（同一套 scheduler、同一个 step）不变。跑完必须检查批次 notes 有没有
    "pause 失败已降级"——降级了就不是 barrier，对齐证据要作废。
    """
    cmd = [
        NSYS, "profile",
        "--trace=cuda",
        f"--cuda-trace-scope={cuda_scope}",
        "--sample=none", "--cpuctxsw=none", "--cuda-memory-usage=false",
        "--cuda-graph-trace=graph",
        "--force-overwrite=true",
        "-o", str(prefix),
        sys.executable, "-m", "p1.service.app",
        "--config", cfg, "--port", str(port),
        "--max-wait-ms", "50", "--batch-target", "8",
    ]
    if "budget" in Path(cfg).name:
        cmd += ["--token-budget", "2048", "--starvation-n", "3"]
    env = {**os.environ, "PYTHONPATH": str(REPO / "src"), "PYTHONUNBUFFERED": "1"}
    if uniproc:
        env["VLLM_ENABLE_V1_MULTIPROCESSING"] = "0"
    log = (OUT_DIR / "service.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=str(REPO), env=env,
                            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    proc._log = log  # type: ignore[attr-defined]
    return proc


def wait_ready(port: int, proc: subprocess.Popen, timeout_s: float = 300.0) -> dict[str, Any]:
    import httpx

    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if proc.poll() is not None:
            raise RuntimeError(f"nsys/服务提前退出 rc={proc.returncode}，见 {OUT_DIR/'service.log'}")
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=3)
            if r.status_code == 200:
                return httpx.get(f"http://127.0.0.1:{port}/info", timeout=10).json()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
    raise RuntimeError("服务在超时内没有 ready")


def drive_load(port: int, rate: float, duration_s: float) -> list[Any]:
    """用正式负载器打一段流量（与主矩阵同一套代码，不是另写的客户端）。"""
    from p1.loadgen import open as lg
    from p1.service.config import ServiceConfig

    cfg = ServiceConfig.load(str(REPO / "conf/service/pinned-kv.yaml"))
    base = f"http://127.0.0.1:{port}"
    tok = lg.load_tokenizer(cfg.model)
    pool = lg.PromptPool.build(tok, tokenizer_id=cfg.model)
    plan = lg.build_plan(seed=101, rate=rate, duration_s=duration_s, pool=pool,
                         prompt_mix="mixed", max_tokens=64, long_ratio=0.5)
    # 预热：让 CUDA graph 与 kernel 选择先发生，否则首批会混进编译噪声
    asyncio.run(lg.warmup(base, pool, n=8, max_tokens=8))
    loop = lg.OpenLoop(base, plan, pool, run_id="s3-nsys-probe", t0_ns=lg.now_ns())
    return asyncio.run(loop.run())


def kernels_from_report(prefix: Path) -> tuple[list[tuple[int, int, str]], str]:
    """从 nsys 报告里取 kernel 时间线。返回 ([(start, end, name)], 来源说明)。"""
    rep = Path(str(prefix) + ".nsys-rep")
    if not rep.exists():
        raise RuntimeError(f"没有 nsys 报告：{rep}")

    cands = [Path(str(prefix) + ".sqlite"), Path(str(prefix))]
    for c in cands:
        if c.exists() and c.stat().st_size == 0:
            c.unlink()
    subprocess.run([NSYS, "stats", "--report", "cuda_gpu_trace", "--format", "csv", str(rep)],
                   capture_output=True, text=True, timeout=1200)
    db = next((c for c in cands if c.exists() and c.stat().st_size > 0), None)
    if db is None:
        raise RuntimeError("nsys stats 没产出含 kernel 的 sqlite")

    con = sqlite3.connect(db)
    try:
        rows = con.execute(
            "SELECT start, end, demangledName FROM CUPTI_ACTIVITY_KIND_KERNEL "
            "ORDER BY start").fetchall()
        names = dict(con.execute("SELECT id, value FROM StringIds").fetchall())
    finally:
        con.close()
    return [(int(s), int(e), names.get(n, "?")) for s, e, n in rows], str(db)


def align(results: list[Any], kernels: list[tuple[int, int, str]]) -> dict[str, Any]:
    """按 batch 对齐：整批的 [processing_start, first_token] 应恰好包住一段 prefill kernel。"""
    by_batch: dict[str, list[Any]] = {}
    for r in results:
        done = r.done or {}
        bid = done.get("batch_id")
        if r.status == "success" and bid and done.get("first_token_ns"):
            by_batch.setdefault(bid, []).append(r)
    if not by_batch:
        return {"error": "没有带 batch_id 的成功请求"}

    # 时钟域检查：CUPTI 与 perf_counter 在 Linux 上同为 CLOCK_MONOTONIC，
    # 若中位偏移大到荒谬（>1e12 ns ≈ 17 min），说明不同域，改用区间匹配。
    first_ps = min((r.done or {})["processing_start_ns"] for rs in by_batch.values() for r in rs)
    first_k = kernels[0][0]
    clock_gap = first_ps - first_k

    rows = []
    for bid, rs in by_batch.items():
        ps = min((r.done or {})["processing_start_ns"] for r in rs)
        ft = min((r.done or {})["first_token_ns"] for r in rs)
        inside = [(s, e) for s, e, _ in kernels if ps <= s <= ft]
        if not inside:
            continue
        gs, ge = min(s for s, _ in inside), max(e for _, e in inside)
        rows.append({
            "batch_id": bid, "n_seqs": len(rs),
            "gpu_kernels": len(inside),
            "start_lag_ms": round((gs - ps) / 1e6, 3),      # GPU 起跑 - 账本 submit
            "end_lag_ms": round((ge - ft) / 1e6, 3),        # GPU 收尾 - 账本 first_token
            "prefill_span_ms": round((ge - gs) / 1e6, 3),
            "ledger_prefill_ms": round((ft - ps) / 1e6, 3),
        })

    if not rows:
        return {"error": "没有任何批次在窗口内匹配到 kernel"}

    def stats(key: str) -> dict[str, Any]:
        v = sorted(r[key] for r in rows)
        return {"n": len(v), "min": v[0], "p50": v[len(v) // 2], "max": v[-1]}

    # 批间是否互不重叠（同一时刻只有一个 prefill 在跑 = 屏障干净）
    spans = sorted((r["batch_id"],) for r in rows)
    return {
        "n_batches": len(rows),
        "clock_gap_ns": clock_gap,
        "start_lag_ms": stats("start_lag_ms"),
        "end_lag_ms": stats("end_lag_ms"),
        "prefill_span_ms": stats("prefill_span_ms"),
        "ledger_prefill_ms": stats("ledger_prefill_ms"),
        "per_batch": rows[:8],
        "n_distinct": len(spans),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(REPO / "conf/service/pinned-kv.yaml"))
    ap.add_argument("--port", type=int, default=8011)
    ap.add_argument("--rate", type=float, default=3.0)
    ap.add_argument("--duration", type=float, default=12.0)
    ap.add_argument("--cuda-scope", default="process-tree",
                    choices=["process-tree", "system-wide"])
    ap.add_argument("--uniproc", action="store_true", default=True,
                    help="引擎放回本进程（WSL 非 root 下唯一能采到 kernel 的方式）")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if not port_free(args.port):
        raise SystemExit(f"端口 {args.port} 被占用")
    prefix = OUT_DIR / "s3_batch_timeline"

    proc = start_profiled_service(args.config, args.port, prefix, args.cuda_scope,
                                  args.uniproc)
    try:
        info = wait_ready(args.port, proc)
        print(f"[svc] ready，kv={info.get('kv_cache')}", flush=True)
        results = drive_load(args.port, args.rate, args.duration)
        ok = sum(1 for r in results if r.status == "success")
        print(f"[load] {ok}/{len(results)} success", flush=True)
    finally:
        # SIGINT 给 nsys：它转发给服务（走 lifespan 干净退出），然后自己落盘报告
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
        getattr(proc, "_log", None) and proc._log.close()  # type: ignore[attr-defined]

    kernels, src = kernels_from_report(prefix)
    print(f"[nsys] {len(kernels)} 个 kernel，来源 {src}", flush=True)
    out = align(results, kernels)
    out["kernels_total"] = len(kernels)
    (OUT_DIR / "align.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "per_batch"},
                     ensure_ascii=False, indent=2), flush=True)
    return 0 if "error" not in out else 1


if __name__ == "__main__":
    sys.exit(main())
