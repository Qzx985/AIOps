"""S5 协变量抽取自检（纯 CPU，不占 GPU，不碰真实观测库）。

守五件事：
  1. 预注册规格自洽：词表 4 项、权重引用的 term 都定义、未标 preregistered 的拒绝
  2. 窗切分沿用 rules 的口径：15 s 非重叠、末窗残窗不评
  3. 四类协变量的方向性：到达率阶跃 → rps_ratio 上去；并发下调 → config_lowered_recent；
     批组成变化 → batch_size_ratio；长度分布没变时 long_share_delta_pp 为 0
  4. 基线语义：w0/w1 退化为"与自身比"（比值恒 1.0），不是拿未来窗当基线
  5. 标签隔离（B.12）：`src/p1/diag/` 里不出现真值字段名，也不按 run_id 前缀分支

用**临时库**造两个合成 run（arrival 型 / conc 型），不依赖 artifacts/obs/p1.db——
一条自检要求"先跑过实验才能过"，等于没写。
"""

from __future__ import annotations

import ast
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.diag import attrib  # noqa: E402
from p1.diag import rules as dg  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import config_change_row, request_row  # noqa: E402

_ok = 0
_fail = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok, _fail
    if cond:
        _ok += 1
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        _fail += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def expect_raise(name: str, fn, exc: tuple[type[BaseException], ...]) -> None:
    try:
        fn()
    except exc as e:
        check(name, True, f"{type(e).__name__}: {str(e)[:70]}")
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了非预期异常 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


# ============================================================================
# 合成 run
# ============================================================================

T0 = 10**15
DISCARD = 6.0
DUR = 90.0
SPAN = 15 * 10**9
BASE_PER_WIN = 40          # 40 / 15 s = 2.67 rps
OVL_PER_WIN = 90           # 90 / 15 s = 6.0 rps
PREFILL_MS = 200


def insert_run(store: obsdb.ObsDB, run_id: str) -> None:
    store.start_run(obsdb.RunSpec(
        run_id=run_id, policy="fcfs", arrival_rate_rps=2.67, seed=101,
        prompt_mix="short", duration_s=DUR, manifest_path="conf/runs/x.yaml",
        manifest_sha256="0" * 64, config_sha256="0" * 64, git_commit="0" * 40,
        git_dirty=0, model="m", model_revision="r", engine_version="e",
        dtype="bfloat16", discard_start_s=DISCARD,
    ))
    store.set_load_t0(run_id, T0)


def window_bounds(w: int) -> tuple[int, int]:
    lo = T0 + int(DISCARD * 1e9) + w * SPAN
    hi = min(lo + SPAN, T0 + int(DUR * 1e9))
    return lo, hi


def make_run(store: obsdb.ObsDB, run_id: str, *, per_win, batch_size_at, queue_ms_at) -> None:
    """按窗造请求 + 批。`*_at(w)` 返回该窗的参数，便于两类合成 run 共用一份代码。"""
    batches: list[tuple] = []
    rows: list[tuple] = []
    for w in range(6):
        lo, hi = window_bounds(w)
        n = per_win(w)
        bs = batch_size_at(w)
        qms = queue_ms_at(w)
        if n <= 0:
            continue
        step = (hi - lo) / n
        pstarts: list[int] = []
        for k in range(n):
            planned = lo + int(k * step)
            arrived = planned + 1_000_000
            enq = arrived + 1_000_000
            pstart = enq + int(qms * 1e6)
            first = pstart + int(PREFILL_MS * 1e6)
            finish = first + int(200 * 1e6)
            pstarts.append(pstart)
            rows.append(request_row(
                run_id=run_id, request_id=f"{run_id}-{w:02d}-{k:04d}",
                prompt_class="short", max_tokens=64,
                planned_ns=planned, sent_ns=planned + 500_000,
                done={"arrived_ns": arrived, "enqueued_ns": enq,
                      "processing_start_ns": pstart, "first_token_ns": first,
                      "finish_ns": finish, "prompt_tokens": 202,
                      "output_tokens": 64, "tokenize_ms": 0.2,
                      "finish_reason": "length"},
                status="success",
                batch_id=f"{run_id}-b{w:02d}-{k // bs:03d}").params())
        for g in range(0, n, bs):
            grp = pstarts[g:g + bs]
            bid = f"{run_id}-b{w:02d}-{g // bs:03d}"
            batches.append((
                run_id, bid, "fcfs", grp[0] - 1_000_000, grp[0], len(grp),
                202 * len(grp), 202, 202, float(qms), None, None,
            ))
    store.insert_batches(batches)
    store.insert_requests(rows)


def build(store: obsdb.ObsDB) -> None:
    # A：到达率阶跃（w2 起 6.0 rps），并发与批组成不变
    insert_run(store, "syn-arrival")
    make_run(store, "syn-arrival",
             per_win=lambda w: BASE_PER_WIN if w < 2 else (54 if w == 5 else OVL_PER_WIN),
             batch_size_at=lambda w: 1,
             queue_ms_at=lambda w: 5 if w < 2 else 700)

    # B：到达率不变，并发上限 15→8 @45 s（落 w2），批大小随之 1→8；
    #    另插一条 token_budget 变更 @60 s（落 w3），它**不该**被当成 max_num_seqs 下调
    insert_run(store, "syn-conc")
    make_run(store, "syn-conc",
             per_win=lambda w: BASE_PER_WIN if w < 5 else 24,
             batch_size_at=lambda w: 1 if w < 2 else 8,
             queue_ms_at=lambda w: 5 if w < 2 else 600)
    store.insert_config_changes([config_change_row(
        change_id="syn-conc-cc00", run_id="syn-conc", ts_ns=T0 + int(45 * 1e9),
        source="manifest", config_key="max_num_seqs", old_value=15, new_value=8,
        config_version="syn")])
    store.insert_config_changes([config_change_row(
        change_id="syn-conc-cc01", run_id="syn-conc", ts_ns=T0 + int(60 * 1e9),
        source="manifest", config_key="token_budget", old_value=16384, new_value=1536,
        config_version="syn")])


# ============================================================================
# 自检
# ============================================================================


def main() -> int:
    spec = attrib.load_spec()
    att = spec["attribution"]
    causes = [c["key"] for c in att["cause_vocabulary"]]
    check("conf/s5.yaml 可读且 4 项根因词表", len(causes) == 4, ", ".join(causes))
    tail = next(c for c in att["cause_vocabulary"] if c["key"] == "batch_tail_effect")
    check("干扰项 batch_tail_effect 的真值类为空（它永远不是答案）",
          tail["truth_class"] == [],
          "放它是为了让「三选一」不冒充「四选一」")
    check("打分 term 全部引用了已登记的协变量",
          {t["covariate"] for t in att["scoring"]["terms"].values()}
          <= {c["key"] for c in att["covariates"]})

    with tempfile.TemporaryDirectory() as td:
        bad = Path(td) / "s5_nopre.yaml"
        bad.write_text("version: 9\nattribution:\n  cause_vocabulary: []\n", encoding="utf-8")
        expect_raise("未标 preregistered 的规格被拒绝",
                     lambda: attrib.load_spec(bad), (ValueError,))

        bad2 = Path(td) / "s5_badterm.yaml"
        spec_bad = json.loads(json.dumps(spec))
        spec_bad["attribution"]["scoring"]["weights"]["arrival_surge"]["不存在的term"] = 0.1
        bad2.write_text(json.dumps(spec_bad, ensure_ascii=False), encoding="utf-8")
        expect_raise("权重引用未定义的 term 被拒绝",
                     lambda: attrib.load_spec(bad2), (ValueError,))

        db_path = Path(td) / "t.db"
        with obsdb.ObsDB(db_path) as store:
            build(store)

            a = attrib.extract_run(store, "syn-arrival", spec)
            b = attrib.extract_run(store, "syn-conc", spec)

            check("窗切分：6 个窗、仅末窗为残窗",
                  len(a.windows) == 6 and [w.index for w in a.windows if w.partial] == [5],
                  f"{len(a.windows)} 窗，w5 长 {a.window(5).length_s:.0f}s")

            w2 = a.window(2)
            check("arrival 型：w2 的 rps_ratio >= 1.25（6.0/2.67≈2.25）",
                  w2.cov["rps_ratio"] >= 1.25, f"rps_ratio={w2.cov['rps_ratio']:.2f}")
            check("基线退化为自身：w0/w1 的 rps_ratio 恒 1.0",
                  a.window(0).cov["rps_ratio"] == 1.0 and a.window(1).cov["rps_ratio"] == 1.0,
                  "没有更早的窗可比，与自身比（不许拿未来窗当基线）")
            check("arrival 型：长度分布没变时 long_share_delta_pp = 0",
                  abs(w2.cov["long_share_delta_pp"]) < 1e-9,
                  f"delta={w2.cov['long_share_delta_pp']:.2f} pp")
            check("queue_monotonic：w0 为 None（无上一窗），w2 为 True",
                  a.window(0).cov["queue_monotonic"] is None
                  and w2.cov["queue_monotonic"] is True)
            check("arrival 型：没有配置变更 → config_lowered_recent 恒 False",
                  all(w.cov["config_lowered_recent"] is False for w in a.windows))

            c2 = b.window(2)
            check("conc 型：w2 检出 max_num_seqs 下调（45 s 落在 [36,51)）",
                  c2.cov["config_lowered_recent"] is True)
            check("conc 型：w0/w1 没有下调（变更还没发生）",
                  b.window(0).cov["config_lowered_recent"] is False
                  and b.window(1).cov["config_lowered_recent"] is False)
            check("conc 型：w4 不再认定下调（45 s 距 w4 已有 21 s > 15 s 回看）",
                  b.window(4).cov["config_lowered_recent"] is False)
            check("conc 型：批组成变化可见 batch_size_ratio >= 1.3（1→8）",
                  c2.cov["batch_size_ratio"] >= 1.3,
                  f"batch_size_ratio={c2.cov['batch_size_ratio']:.2f}")
            check("conc 型：到达率不变 → w2 的 rps_ratio ≈ 1.0",
                  abs(c2.cov["rps_ratio"] - 1.0) <= 0.15,
                  f"rps_ratio={c2.cov['rps_ratio']:.2f}")

            ch = store.conn.execute(
                "SELECT ts_ns, config_key, old_value, new_value FROM config_changes"
                " WHERE run_id='syn-conc' ORDER BY ts_ns").fetchall()
            lowered = attrib._lowered_max_seqs(ch, T0, T0 + int(90 * 1e9))
            check("token_budget 变更不被当成并发下调（口径只认 max_num_seqs）",
                  len(lowered) == 1 and str(lowered[0]["config_key"]) == "max_num_seqs")

            # 证据可追溯：每个 id 都能 join 回原表（C 红线）
            missing = []
            for w in b.windows:
                for rid in w.ids["planned_request_ids"] + w.ids["slowest_queue_ids"]:
                    if store.conn.execute(
                            "SELECT 1 FROM requests WHERE run_id=? AND request_id=?",
                            ("syn-conc", rid)).fetchone() is None:
                        missing.append(rid)
                for bid in w.ids["batch_ids"]:
                    if store.conn.execute(
                            "SELECT 1 FROM batches WHERE run_id=? AND batch_id=?",
                            ("syn-conc", bid)).fetchone() is None:
                        missing.append(bid)
            check("协变量带的 request_id / batch_id 全部可 join", not missing,
                  f"缺失 {len(missing)} 个")

            check("error_rate：全 success 时恒 0（B.9 分母=提交数）",
                  all(w.cov["error_rate"] == 0.0 for w in a.windows))

            # 同源：queue_p95 必须与 rules 的窗级算法逐值一致，不许另算一套（B.8）
            samples = dg.collect_samples(store.conn, "syn-arrival")
            lo, hi = a.window(2).start_ns, a.window(2).end_ns
            bucket = [s for pn, s in samples if lo <= pn < hi]
            ref, _n = dg.window_metric("service.queue_wait_ms.p95", bucket)
            check("queue_p95 与 rules.window_metric 逐值一致（B.8 同一定义处）",
                  ref == a.window(2).cov["queue_p95"], f"ref={ref}")

            j1 = attrib.features_to_json(attrib.extract_run(store, "syn-conc", spec))
            j2 = attrib.features_to_json(attrib.extract_run(store, "syn-conc", spec))
            check("确定性：同一份数据两次抽取逐字相同", j1 == j2)

    # ---------------------------------------------------------------- 标签隔离
    # 用 AST 只扫**代码字面量与标识符**，不扫文档字符串。
    # 理由：attrib.py 的注释里正当写着"不读 ground truth"，文本 grep 会把它判成泄漏，
    # 于是这条自检会逼着人删掉解释——那是把检查做成了噪音。真正要拦的是
    # "代码里真的出现了真值字段名 / eval/ 路径 / 类别前缀"。
    src = REPO / "src" / "p1" / "diag"
    lit_hits: dict[str, list[str]] = {}
    id_hits: dict[str, list[str]] = {}
    for p in sorted(src.glob("*.py")):
        lits, idents = _scan_code(p)
        for bad in ("root_cause", "is_holdout", "label"):
            if bad in idents or bad in lits:
                id_hits.setdefault(p.name, []).append(bad)
        for lit in lits:
            if "eval/" in lit or "ground_truth" in lit:
                lit_hits.setdefault(p.name, []).append(f"路径 {lit!r}")
            elif lit.startswith(("f-", "c-")) and len(lit) > 3:
                lit_hits.setdefault(p.name, []).append(f"类别前缀 {lit!r}")
    check("负向：src/p1/diag 的代码里没有真值字段名（B.12）", not id_hits,
          f"命中 {id_hits}" if id_hits else "root_cause / label / is_holdout 均未作为标识符出现")
    check("负向：诊断路径不引用 eval/ 目录、不出现类别前缀字面量",
          not lit_hits,
          f"命中 {lit_hits}" if lit_hits else "无 eval/ 路径、无 f-* / c-* 字面量")

    print()
    print(f"共 {_ok + _fail} 项，PASS {_ok}，FAIL {_fail}")
    return 0 if _fail == 0 else 1


def _scan_code(path: Path) -> tuple[set[str], set[str]]:
    """返回 (非文档字符串的字符串字面量, 标识符集合)。

    文档字符串单独剔除：它是对人解释"本模块不读标签"的地方，
    把它算进证据等于禁止自我说明。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                docs.add(id(body[0].value))
    lits: set[str] = set()
    idents: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docs:
                lits.add(node.value)
        elif isinstance(node, ast.Name):
            idents.add(node.id)
        elif isinstance(node, ast.Attribute):
            idents.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            idents.add(node.arg)
    return lits, idents


if __name__ == "__main__":
    sys.exit(main())
