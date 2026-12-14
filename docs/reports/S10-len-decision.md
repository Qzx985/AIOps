# S10 决策记录：len 选 A + arrival 第二 pilot（2026-12-14 23:38）

## 1. len = A（用户 2026-12-14 拍板）

- **判据**：`isolate_long` 的效果只判 **short prefill p95 ≤300 ms**；
  不再要求 `after ttft < fault ttft`。
- **报告口径**：G6/G7 的 len 若过，只能写 **“机制层通过”**；
  必须同时列 `after ttft`，并明确写 **“交互 TTFT 未恢复，部分 seed 更差”**。
  禁止写“隔离恢复了交互响应速度”或“SLO 通过”。
- **不改 v4 历史**：`conf/s10_v2.yaml` 不原地改；v5 新写 `conf/s10_v3.yaml`，
  len 的 `require_ttft_direction` 置 false，并加 `report_ttft: true`。
- **不能拿 A 给 912–922 翻案**：那批 h-len 已验证 TTFT 586→704；
  v5 仍需新 seed 重新评估机制层。

## 2. arrival 第二 pilot（6 组，跑前定档）

第一 pilot 结论：基座 10 槽 + 阶跃 3.2/3.35 四组全部未成立
（基线 283–319 ms、故障 281–427 ms，门槛 425–479）。
第二 pilot 把**基座槽降到 8**，让动作 8→15 有更大容量跳变：

| run_id | 基座 | 阶跃 |
|---|---|---|
| a-arrival-r30b8-s971/972/973 | 1.7 rps / 8 槽 | 3.0 rps @21 s |
| a-arrival-r32b8-s971/972/973 | 1.7 rps / 8 槽 | 3.2 rps @21 s |

动作：8→15 @51 s；撤销 15→8 @81 s。
资格（3 seed）：
1. 基线 p95 ≤300 ms；
2. 故障 p95 ≥ max(350, 1.5×基线)；
3. 处置后 p95 ≤ 基线×1.15；
4. 撤销 confirmed 且 undo ≥0.90×after。

选择：每档至少 **2/3** 资格成立；两档都成立取**低阶跃 3.0**。
若两档都 <2/3，不写 v5；下一轮改 9 槽或 `batch_target=6` 再 pilot。

## 3. 数据边界

- 6 组为 pilot，不进 v5 G6/G7；seed 971–973 只用于选档。
- 跑完产出 `docs/tables/s10_arrival2.csv` 与 `S10-arrival2-results.md`。
