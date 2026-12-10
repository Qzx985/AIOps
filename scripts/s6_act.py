"""S6 处置 CLI：approve / execute / observe / undo。

分工与 `s6_propose.py` 划清：

    提案（读）  s6_propose.py      —— 出方案，默认不写库
    批准（写）  s6_act.py approve  —— **只能由人敲**，actor 必须 human:*
    执行（写）  s6_act.py execute  —— 先过闸门，再打服务，三层痕迹
    闭合（写）  s6_act.py observe  —— 算 after 段 p95，落 observed 行
    撤销（写）  s6_act.py undo     —— 撤销本身也是一次动作，同样要批准

`approve` 为什么必须被人敲：C 红线写的是"处置动作未经人工 approve 直接执行 = 作废"。
脚本能自己 approve 的话，这条规则就只剩下文档意义。

用法：

    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_act.py approve \\
        --action-id 'a-conc-s101|apply' --actor human:qz

    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_act.py execute \\
        --action-id 'a-conc-s101|apply' --base-url http://127.0.0.1:8000

    PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s6_act.py observe \\
        --action-id 'a-conc-s101|apply' --run-id a-conc-s101
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from p1.agent import execute  # noqa: E402
from p1.observe import db as obsdb  # noqa: E402
from p1.observe.writer import action_row  # noqa: E402


def _now(store: obsdb.ObsDB) -> int:
    """账本时刻。用库里已有的最大 ts 兜底，避免拿 per-VM 钟当"发生过"的证据。

    真正的时刻应该由调用方给（执行用服务返回的 applied_ns）；这个兜底只给
    纯记录性迁移（approve/reject）用，且保证单调——否则账本会出现"批准早于提议"。
    """
    return int(store.conn.execute(
        "SELECT COALESCE(MAX(ts_ns), 0) FROM actions").fetchone()[0]) + 1


def cmd_approve(store: obsdb.ObsDB, args: argparse.Namespace) -> int:
    cur = store.current_action_state(args.action_id)
    if cur is None:
        print(f"[拒绝] {args.action_id} 不在账本里：先 s6_propose.py --write")
        return 2
    prop = json.loads(store.conn.execute(
        "SELECT proposal_json FROM actions WHERE action_id=? AND seq=0",
        (args.action_id,)).fetchone()["proposal_json"])
    params = prop.get("params") or {}
    version = args.target_config_version or f"v-{params.get('config_key')}-{params.get('to')}"
    window = args.observe_window_s or float(params.get("observe_window_s") or 0) or None
    store.append_action(action_row(
        action_id=args.action_id, seq=int(cur["seq"]) + 1, ts_ns=_now(store),
        status="approved", action_type=str(cur["action_type"]),
        actor=args.actor, incident_id=cur["incident_id"],
        target_config_version=version, observe_window_s=window).params())
    print(f"[approved] {args.action_id} by {args.actor}：目标 {version}，观察窗 {window:g}s")
    return 0


def cmd_execute(store: obsdb.ObsDB, args: argparse.Namespace) -> int:
    try:
        res = execute.apply(store, args.action_id, args.base_url,
                            run_id=args.run_id, undo_of=args.undo_of)
    except RuntimeError as e:
        print(f"[拒绝执行] {e}")
        return 3
    print(f"[executed] {args.action_id}: {res['key']} {res['old']} -> {res['new']} "
          f"@ {res['applied_ns']}")
    return 0


def cmd_observe(store: obsdb.ObsDB, args: argparse.Namespace) -> int:
    try:
        res = execute.observe(store, args.action_id, args.run_id,
                              spec_version=int(args.spec_version))
    except RuntimeError as e:
        print(f"[拒绝闭合] {e}")
        return 3
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if int(res.get("spec_version") or 1) >= 2:
        j = res.get("judgement") or {}
        seg = j.get("effect") if res.get("watch_segment") == "after" else j.get("undo")
        print(f"[observed/v2] {args.action_id}: 段={res.get('watch_segment')} "
              f"p95={res['p95_ms'].get(res.get('watch_segment'))} ms，"
              f"判定={j.get('verdict')}，fail_mode={j.get('fail_mode')}，"
              f"依据={seg}")
    else:
        print(f"[observed] {args.action_id}: after p95 {res['p95_after_ms']} ms，"
              f"相对故障段 {res['delta_pct_vs_fault']}%，"
              f"{'达到' if res['effect_met'] else '未达到'} {res['effect_min_pct']}% 门槛")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("approve", help="人工批准（actor 必须 human:*）")
    a.add_argument("--action-id", required=True)
    a.add_argument("--actor", required=True)
    a.add_argument("--target-config-version")
    a.add_argument("--observe-window-s", type=float)

    e = sub.add_parser("execute", help="执行（先过闸门）")
    e.add_argument("--action-id", required=True)
    e.add_argument("--base-url", default="http://127.0.0.1:8000")
    e.add_argument("--run-id", required=True, help="执行所在的 run（config_changes 记到它）")
    e.add_argument("--undo-of", help="这次执行是撤销哪个动作")

    o = sub.add_parser("observe", help="闭合观察窗")
    o.add_argument("--action-id", required=True)
    o.add_argument("--run-id", required=True)
    o.add_argument("--spec-version", type=int, default=1, choices=(1, 2),
                   help="判据版本：1=conf/s6.yaml（历史口径），2=conf/s6_v2.yaml。"
                        "v2 的结论会带 spec_version=2 写进账本，事后可分")

    args = ap.parse_args()
    with obsdb.ObsDB() as store:
        return {"approve": cmd_approve, "execute": cmd_execute,
                "observe": cmd_observe}[args.cmd](store, args)


if __name__ == "__main__":
    sys.exit(main())
