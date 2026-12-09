"""生成 S3 主实验的 12 份 manifest（可复跑；输出照样 commit，脚本只负责别手抖）。

矩阵：2 负载 × 2 策略 × 3 到达率 = 12，seed 全 101（PLAN §6 命名）。
三档与判据见 conf/g3.yaml；参数依据见 ADR 0004。

跑法：PYTHONPATH=src ~/.venvs/p1/bin/python scripts/s3_make_manifests.py
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "conf/runs"

MODEL_REV = "b968826d9c46dd6066d109eabc6255188de91218"
MAX_SEQS = 15

# 档位 -> (到达率, 说明)
RATES = {
    1: (1.2, "欠载：两版都应远低于容量，用于曲线左段与 SLO 基线"),
    2: (2.67, "mid = min(0.8×容量_budget, 0.9×容量_fcfs)：两版都平稳"),
    3: (3.0, "high = fcfs 仍平稳的最大到达率（pilot 实测 rho=0.226；3.2 的 0.323 被排除）"
            "——G3 的判定点"),
}
LOADS = {
    "short": (0.0, "纯短输入（202 tok）。prefill 只有 mixed 的 1/3，容量更高，"
                   "预期三档内到不了它自己的拐点——这本身是'长短分开'要说明的事"),
    "mixed": (0.5, "长短各半（202 / 1010–1212 tok）"),
}
POLICIES = {
    "fcfs": ("conf/service/pinned-kv.yaml", None,
             "fcfs：按条数装批（batch_target=8），不看 token"),
    "budget": ("conf/service/pinned-kv-budget.yaml", 2048,
               "budget：批内 token 卡 2,048（引擎闸门仍 16,384，ADR 0004 D-19）"),
}


def main() -> int:
    n = 0
    for mix, (long_ratio, mix_note) in LOADS.items():
        for policy, (svc, budget, pol_note) in POLICIES.items():
            for k, (rate, rate_note) in RATES.items():
                rid = f"m-{mix}-{policy}-r{k}-s101"
                discard = math.ceil(MAX_SEQS / rate)
                pc = ["  max_wait_ms: 50", "  batch_target: 8"]
                if budget is not None:
                    pc += [f"  token_budget: {budget}", "  starvation_n: 3"]
                body = f"""# conf/runs/{rid}.yaml — S3 主实验：{mix} 负载 × {policy} × 第 {k} 档（{rate} rps）
#
# {mix_note}
# {pol_note}
# {rate_note}
#
# 预注册：本文件必须在跑之前 commit（make run 拒脏 conf）。
# 一个 run_id 只跑一次，改任何参数 = 新 run_id（AGENT.md B.5）。
# 参数依据：ADR 0004（batch_target / token_budget / 90 s / discard=ceil(15/λ)）；
#           三档与判据：conf/g3.yaml。

run_id: {rid}
policy: {policy}
seed: 101

workload:
  prompt_mix: {mix}
  arrival_rate_rps: {rate}
  duration_s: 90
  max_tokens: 64
  max_in_flight: 512
  long_ratio: {long_ratio}
  discard_start_s: {discard}      # ceil({MAX_SEQS}/{rate}) = {discard}

policy_config:
{chr(10).join(pc)}

service_config: {svc}

model_revision: {MODEL_REV}
engine: vllm 0.34.0

notes: |
  S3 主实验第 {k} 档。{rate_note}。
  统计口径：长短分列；P95 附 n；成功率分母 = 提交数。
  显存由 nvidia-smi 旁路采样（artifacts/mem/{rid}.csv），不进指标口径。
"""
                (OUT / f"{rid}.yaml").write_text(body, encoding="utf-8")
                n += 1
    print(f"生成 {n} 份 manifest 到 {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
