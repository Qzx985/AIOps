# S10 故障强度 pilot 计划（2026-12-14，跑前预注册）

> 目的：为下一轮 v5 freeze **选档**，不构成 G6/G7 评估数据，不进任何门禁分母。
> 本轮 15 组：conc 6 + arrival 4 + burst 5。全部 `--spec-version 4` 或纯对照，
> 跑完只出"档位是否可用"，不改 v4 判据、不改 912–922 的任何结论。

## 0. 为什么必须先 pilot

S10 v4 的 912–922 已证明：

- conc 2.67 下 2/3 故障成立（s913 fault 250.7 < 350；s916 263.7）；
- arrival 3.5 处置后残差 15.6–38.3%（`max_num_seqs` 已顶 15）；
- burst 4.6 在新 seed 池化 1155.5 vs 829.3（32.9%），旧 3 seed 的 16.3% 不可迁移。

因此下一轮不能直接换 seed；先扫强度。

## 1. 15 组清单

### 1.1 conc（6 组，短负载 + 恢复配置）

| run_id | 基座 rps | 故障 | 动作 |
|---|---|---|---|
| a-conc-r267-s961 / s962 | 2.67 | cap 15→8 @21 s | 8→15 @51 s；15→8 @81 s |
| a-conc-r300-s961 / s962 | 3.0 | 同上 | 同上 |
| a-conc-r320-s961 / s962 | 3.2 | 同上 | 同上 |

要求：基线 p95 ≤300 ms；故障 p95 ≥ max(350, 1.5×基线)；处置后 ≤ 基线×1.15；
撤销 confirmed 且 undo ≥0.90×after。

### 1.2 arrival（4 组，基座 1.7 + 扩容）

| run_id | 基座 → 阶跃 | 动作 |
|---|---|---|
| a-arrival-r32-s963 / s964 | 1.7 → 3.2 rps @21 s | cap 10→15 @51 s；15→10 @81 s |
| a-arrival-r335-s963 / s964 | 1.7 → 3.35 rps @21 s | 同上 |

同一条 eligibility；两档都测，选能 2/2 回基线的**最低**阶跃。

### 1.3 burst 强度（5 组，90 s、onset 45、seed 969）

| run_id | 到达率阶跃 |
|---|---|
| s5-pilot-c-burst42-s969 | 2.67 → 4.2 |
| s5-pilot-c-burst43-s969 | 2.67 → 4.3 |
| s5-pilot-c-burst44-s969 | 2.67 → 4.4 |
| s5-pilot-c-burst45-s969 | 2.67 → 4.5 |
| c-conc-s969（对照臂） | 2.67 不变，cap 15→8 @45 s |

口径：故障段整窗 w2–w4 的 short.ttft p95；与 `c-conc-s969` 比
`|Δ|/mean`，逐窗 n 一并报。目标 ≤10%，若不可达，报可达最小 |Δ| 与理由。
5 组只用同一 seed，**不宣称跨 seed 可迁移**；只用于选 burst 档。

## 2. 选择规则（跑前写死）

1. conc：在三档中选**满足 2/2 seed eligibility** 的最低基座率；
   若多档满足，取故障余量 `fault/max(350,1.5×base)` 中位数最大者。
2. arrival：选满足 2/2 eligibility 的最低阶跃（3.2 优先于 3.35）。
3. burst：选与 c-conc-s969 的 |Δ| 最小档；若最小仍 >25%，写"需扩扫描区间"，
   不得直接拿 4.6 进 v5。
4. 任一档只有 1/2 seed 成立 → 该档记 `unstable`，不进 v5 主档。
5. **pilot 数据不进 G6/G7**；912–922 也不因 pilot 结果重判。

## 3. 数据边界

- 10 个处置 pilot（conc/arrival）需要 approved 的 apply/undo；
- 5 个 burst/conc 对照无动作、无 observe；
- pilot 真值照常写在 `eval/ground_truth/`，但 v5 的 `data_split` 会显式排除；
- 跑完产出 `docs/tables/s10_pilot_results.csv` 与 `S10-pilot-results.md`，
  只给下一轮 freeze 用。
