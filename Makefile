# Makefile — 一条命令起停（PLAN §8）
#
# 约定：
#   - 所有目标都在 WSL 里跑，虚拟环境用 ~/.venvs/p1（ADR 0001 D-2：venv 在 ext4）
#   - `make run` 前面强制过 guard-conf（AGENT.md B.11）
#   - 没实现的阶段直接报错退出，不假装成功

PYTHON ?= $(HOME)/.venvs/p1/bin/python
MANIFEST ?=
RUN_ID ?=
export PYTHONPATH := src

.DEFAULT_GOAL := help

.PHONY: help env serve run replay accept test clean inject diag eval report figs s9

FAULT ?=
SEED ?=
WRITE ?=

help:
	@echo "make env                       装环境（幂等，逐步硬门禁）"
	@echo "make serve                     只起服务（前台，调试用）"
	@echo "make run MANIFEST=conf/runs/x.yaml   起服务 -> warmup -> 发车 -> 落库 -> 停服务"
	@echo "make replay MANIFEST=conf/runs/x.yaml  只重建序列并比对 hash（不占 GPU）"
	@echo "make accept [RUN_ID=x]           G1 判据验收（默认最近一次完成的 run）"
	@echo "make test                       纯 CPU 自检（12 个脚本，288 项）"
	@echo "make inject FAULT=f-len SEED=101 [WRITE=1]  生成注入计划（默认 dry-run）"
	@echo "make diag [RUN_ID=x] [WRITE=1]  按 15 s 窗跑阈值规则（默认只看不写）"
	@echo "make eval [PREFIX=a-conc]       holdout 打分（默认 h-*；返回 1 = 分数 FAIL）"
	@echo "make report                     重画 6 张图 + 导出逐事件表/调查记录"
	@echo "make s9                         验收补充：逐窗分类/请求上下文/批次原因/复合事件/显存图（只读）"
	@echo "make clean                      清理可重建的缓存（不动观测库）"

# ---------------------------------------------------------------- 闸门
# conf/ 有任何未提交或未跟踪改动就不许开跑：
# 未入库的 manifest 等于没有预注册物证，跑出来的数字不可追溯。
guard-conf:
	@git diff --quiet -- conf/ || { echo "conf/ 有未提交改动，拒绝开跑（AGENT.md B.11）"; exit 1; }
	@test -z "$$(git status --porcelain -- conf/)" || { \
		echo "conf/ 有未跟踪文件，拒绝开跑（manifest 必须先 commit）："; \
		git status --porcelain -- conf/; exit 1; }

# ---------------------------------------------------------------- 环境与运行
env:
	bash scripts/s0_bootstrap.sh

CONFIG ?= conf/service/default.yaml

serve:
	$(PYTHON) -m p1.service.app --config $(CONFIG)

run: guard-conf
	@test -n "$(MANIFEST)" || { echo "用法: make run MANIFEST=conf/runs/<run_id>.yaml"; exit 1; }
	$(PYTHON) -m p1.run --manifest $(MANIFEST)

replay:
	@test -n "$(MANIFEST)" || { echo "用法: make replay MANIFEST=conf/runs/<run_id>.yaml"; exit 1; }
	$(PYTHON) -m p1.run --manifest $(MANIFEST) --replay

accept:
	$(PYTHON) scripts/s1_accept.py $(if $(RUN_ID),--run-id $(RUN_ID),)

# ---------------------------------------------------------------- 自检
test:
	$(PYTHON) scripts/s1_verify_schema.py
	$(PYTHON) scripts/s1_verify_writer.py
	$(PYTHON) scripts/s1_verify_loadgen.py
	$(PYTHON) scripts/s4_verify_inject.py
	$(PYTHON) scripts/s4_verify_diag.py
	$(PYTHON) scripts/s5_verify_attrib.py
	$(PYTHON) scripts/s5_verify_rank.py
	$(PYTHON) scripts/s6_verify_ledger.py
	$(PYTHON) scripts/s6_verify_propose.py
	$(PYTHON) scripts/s6_verify_plan.py
	$(PYTHON) scripts/s6_verify_judge.py
	$(PYTHON) eval/s7_score.py --selftest

# ---------------------------------------------------------------- 清理
# 只删可重建的东西。观测库和 results/ 是实验记录，删了就没有第二次，
# 所以不放在这里——要删请自己 rm，别让一条 make 命令顺手带走。
clean:
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
	rm -f artifacts/obs/*.db-wal artifacts/obs/*.db-shm
	@echo "已清理缓存；观测库与 results/ 未动"

# ---------------------------------------------------------------- 未实现
# ---------------------------------------------------------------- 评测（S7 / G7）
# 打分器只读：不写库、不改 conf。默认只看 holdout（前缀 h-）；
# 想复判历史 run 就给 PREFIX（如 PREFIX=a-conc）或直接用 eval/s7_score.py --run-id。
PREFIX ?=
eval:
	$(PYTHON) eval/s7_score.py $(if $(PREFIX),--prefix $(PREFIX),)

# ---------------------------------------------------------------- 注入 / 诊断 / 报告
# 三个都只是薄封装：真正的实现留在 scripts/ 下，命令里不放逻辑，
# 免得"make 版"和"直接跑脚本"两条路越走越远。
# 默认 dry-run / 只看不写：写库与写 conf 必须显式 WRITE=1（AGENT.md B.5/B.15）。
inject:
	@test -n "$(FAULT)" || { echo "用法: make inject FAULT={f-arrival|f-len|f-conc} SEED=101 [WRITE=1]"; exit 1; }
	@test -n "$(SEED)" || { echo "还缺 SEED=，例如 SEED=104"; exit 1; }
	$(PYTHON) scripts/inject_fault.py --fault $(FAULT) --seed $(SEED) $(if $(WRITE),--write,)

diag:
	$(PYTHON) scripts/s4_diagnose.py $(if $(RUN_ID),--run-id $(RUN_ID),--baseline) $(if $(WRITE),--write,)

# 总报告在 docs/reports/ 里维护；根目录的 报告.md 是提交用的副本，
# 图路径要从 ../figs/ 改成 docs/figs/（根目录下没有 ../figs）。两处不许各改各的。
report:
	# S11 终版：只同步报告，不再用当前库重画 S8 图/重导 S8 表（库已含 S10 pilot，会冲掉冻结口径）
	@cp docs/reports/S11-final-report.md 报告.md
	@sed -i 's|](\.\./figs/|](docs/figs/|g' 报告.md
	@echo "已同步 报告.md ← S11-final-report（6 处图路径改为 docs/figs/）"

figs:
	$(PYTHON) scripts/s8_figs.py

# ---------------------------------------------------------------- 验收补充（S9）
# 全部只读 p1.db / results / artifacts，不写库、不改 conf；产出 docs/tables/s9_*.csv
# 与 docs/figs/fig7_memory.png。逐项对应任务书要求，见 docs/reports/S9-acceptance.md。
s9:
	$(PYTHON) scripts/s9_acceptance.py
	$(PYTHON) scripts/s9_composite_events.py
	$(PYTHON) scripts/s9_composite_events.py --selftest
	$(PYTHON) scripts/s9_alignment.py
	$(PYTHON) scripts/s9_fig_memory.py
	@echo "验收补充已生成：docs/tables/s9_*.csv、docs/figs/fig7_memory.png"

# ---------------------------------------------------------------- S10 评分（v4，只读原始 requests）
# 与 make eval（S7 旧 holdout 2/4 FAIL）分开：G6/G7 均为 NOT_MEASURED、对齐 FAIL 是实测结论。
# 前导 - 让 make 不因"分数未过"中止，退出码由各打分器在输出里报告。
s10:
	-$(PYTHON) eval/s10_score.py --set g6
	-$(PYTHON) eval/s10_score.py --set g7
	-$(PYTHON) eval/s10_align.py
