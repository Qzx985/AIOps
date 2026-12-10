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

.PHONY: help env serve run replay accept test clean inject diag eval report

help:
	@echo "make env                       装环境（幂等，逐步硬门禁）"
	@echo "make serve                     只起服务（前台，调试用）"
	@echo "make run MANIFEST=conf/runs/x.yaml   起服务 -> warmup -> 发车 -> 落库 -> 停服务"
	@echo "make replay MANIFEST=conf/runs/x.yaml  只重建序列并比对 hash（不占 GPU）"
	@echo "make accept [RUN_ID=x]           G1 判据验收（默认最近一次完成的 run）"
	@echo "make test                      纯 CPU 自检（schema / writer / loadgen）"
	@echo "make clean                     清理可重建的缓存（不动观测库）"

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

serve:
	$(PYTHON) -m p1.service.app --config conf/service/default.yaml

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

inject diag report:
	@echo "$@ 属于 S4/S5/S7/S8，尚未实现" && exit 1
