-- ============================================================================
-- src/p1/observe/schema.sql — 观测库 schema（S1）
--
-- 七张表（PLAN §7）：runs / batches / requests / config_changes / incidents
--                    / diagnoses / actions
--
-- 三条设计约束（都不是随手定的）：
--
-- 1) 只存原始量，不存派生量，也不建带公式的视图。
--    AGENT.md B.8 规定指标定义只存在一处（src/p1/metrics/timing.py）。
--    如果在库里再写一遍 queue_wait = processing_start - enqueued，
--    就有了第二处定义，迟早和 Python 那套走样。所以这里只落五个原始时间点，
--    派生量一律从库里读回原始列后由 src/p1/metrics 现算（B.7）。
--
-- 2) 时刻一律 perf_counter_ns() 的整数 ns（AGENT.md B.6）。
--    wall clock 只给人看，且只占 runs 一列，不参与任何差值；
--    引擎内时间戳（monotonic 秒）原样存进 engine_metrics_json，不换算、不与
--    wall clock 混算（ADR 0001 D-8 就是混算踩出来的 -1.79e12 ms）。
--
-- 3) actions / config_changes 是账本，只追加（AGENT.md B.15）。
--    actions 的一行 = 一次状态迁移（PK 含 seq），所以"提议→批准→执行→撤销"
--    是四行记录而不是四次 UPDATE；DELETE/UPDATE 直接用触发器挡掉。
--
-- 类型：SQLite STRICT 表（3.37+，本机 3.54.1）。写错类型直接报错，
-- 不许出现 "123" 这种字符串混进 INTEGER 列的静默事故。
--
-- 连接必须带 PRAGMA foreign_keys=ON（writer 每次连接都设，schema 文件管不到
-- 别的连接）。schema 版本记在 PRAGMA user_version，不额外占一张表。
--
-- 表顺序按外键依赖排：runs → batches → requests（requests.batch_id 指 batches）。
--
-- 修订记录：
--   v1 初版（S1 第 1 步）
--   v1 修订（S1 第 2 步）：requests.planned_ns 从 NOT NULL 放开为可空。
--     理由：warmup 探针与手工 /generate 没有"计划时刻"，NOT NULL 会逼着写 0，
--     凭空造出一个巨大的 client_lag（B.7 不许补 0）。此时尚无任何库实例被创建过，
--     因此不升 user_version——没有库会读到旧结构。
--   v1 修订（S1 第 2 步，同上）：requests.arrived_ns 放开为可空，并加
--     "success 必须有 arrived+finish" 的 CHECK；status 增加 client_overflow。
--     理由：被拒/超时/仍在排队/负载器自己丢掉的请求也要进库（B.9 分母=提交数），
--     但它们确实没有服务端时间点；负载器丢弃与服务端拒收必须在状态上分开。
--   v1 修订（S1 第 4 步）：runs.policy 的 'serial' 改名 'passthrough'。
--     理由：'serial' 会与"客户端串行发送"这条红线撞名；本意是"服务层不组批直通"。
--     仍无任何库实例被创建过，不升 user_version。
--   v2（S1 第 5 步）：runs 增 discard_start_s / load_t0_ns —— 稳态窗口规则。
--     这一版有库实例（n-s101 已落库），所以正式升版本号，并提供 v1→v2 加法迁移
--     （db.migrate：ALTER TABLE ADD COLUMN，不动既有行）。n-s101 迁移后
--     discard_start_s=0，即"该 run 没有启用丢弃窗口"，与它当时的实跑方式一致。
-- ============================================================================

PRAGMA user_version = 2;

-- ---------------------------------------------------------------- 1. runs
-- 一个 run = 一份 manifest 的一次执行（AGENT.md B.5）。
-- 存的是"这次跑的是什么"，不是"这次跑出多少"——结果全部从 requests 聚合，
-- 避免同一件事在两张表里各存一份（B.8 的同一个道理）。
CREATE TABLE IF NOT EXISTS runs (
    run_id              TEXT    PRIMARY KEY,
    -- 计时（单调钟 ns）；wall clock 单列，仅给人看
    started_ns          INTEGER NOT NULL,
    finished_ns         INTEGER,
    started_wallclock_s REAL    NOT NULL,
    -- 预注册物证：manifest 与 conf 的哈希 + 提交号（B.5 / B.11）
    manifest_path       TEXT    NOT NULL,
    manifest_sha256     TEXT    NOT NULL,
    config_sha256       TEXT    NOT NULL,
    git_commit          TEXT    NOT NULL,
    git_dirty           INTEGER NOT NULL CHECK (git_dirty IN (0, 1)),
    -- 实验变量：改任何一项 = 新 run_id
    --
    -- passthrough = 服务层不组批，逐条交给引擎（S0/S1 的状态）；
    -- fcfs / budget = S2 的两版组批器。不叫 "serial"：那会和
    -- "客户端串行发送"（AGENT.md C 红线）撞名，读报告的人会误解。
    policy              TEXT    NOT NULL CHECK (policy IN ('passthrough', 'fcfs', 'budget')),
    arrival_rate_rps    REAL    NOT NULL CHECK (arrival_rate_rps > 0),
    seed                INTEGER NOT NULL,
    prompt_mix          TEXT    NOT NULL CHECK (prompt_mix IN ('short', 'mixed', 'long')),
    duration_s          REAL    NOT NULL CHECK (duration_s > 0),
    -- 稳态窗口（v2）：开环泊松从空系统起跑，前若干秒并发会爬到 max_num_seqs
    -- 从而形成"冷启动堆积"（n-s101 实测：t≈3.2 s 的 5 条 ttft 487–700 ms，
    -- engine.queue_wait 362–559 ms）。丢多少秒必须预注册在 manifest 里，
    -- 不是跑完再截断；丢掉的请求仍留在 requests 表，只不进稳态统计。
    discard_start_s     REAL    NOT NULL DEFAULT 0 CHECK (discard_start_s >= 0),
    -- 负载器实际起跑时刻（计划 t0）。窗口 = [load_t0_ns + discard_start_s, ∞)。
    -- 不用 min(planned_ns) 反推：t0 是 run 的属性，不该从数据里猜。
    load_t0_ns          INTEGER,
    -- 环境（AGENT.md A.3：换了就是新实验组，必须留痕）
    model               TEXT    NOT NULL,
    model_revision      TEXT    NOT NULL,
    engine_version      TEXT    NOT NULL,
    dtype               TEXT    NOT NULL,
    -- 首请求的一次性开销必须剔除（ADR 0001 D-10）：warmup 单独计数，不入统计
    warmup_count        INTEGER NOT NULL DEFAULT 0 CHECK (warmup_count >= 0),
    status              TEXT    NOT NULL DEFAULT 'running'
                                CHECK (status IN ('running', 'finished', 'aborted')),
    notes               TEXT
) STRICT;

-- ---------------------------------------------------------------- 2. batches
-- 组批记录（S2 开始写，S1 只建表）。
-- 只记"我们这边怎么组的"+ 提交时刻；引擎侧实际执行情况用 request_id 对齐验证
-- （G2 要求"我们记的边界 == 引擎侧执行"，所以不能只信这张表，AGENT.md B.16）。
CREATE TABLE IF NOT EXISTS batches (
    run_id              TEXT    NOT NULL REFERENCES runs(run_id) ON DELETE RESTRICT,
    batch_id            TEXT    NOT NULL,
    policy              TEXT    NOT NULL CHECK (policy IN ('fcfs', 'budget')),
    -- 组批器闭批 → 整批同时提交引擎（barrier，PLAN D6）
    formed_ns           INTEGER NOT NULL,
    submit_ns           INTEGER NOT NULL,
    -- 批内构成：实际处理 token 数 + 离散度（AGENT.md B.17：不报静态 padding）
    n_seqs              INTEGER NOT NULL CHECK (n_seqs > 0),
    sum_prompt_tokens   INTEGER NOT NULL CHECK (sum_prompt_tokens > 0),
    max_prompt_tokens   INTEGER NOT NULL,
    min_prompt_tokens   INTEGER NOT NULL,
    -- 批内最长等待：最早一条的 enqueued → 本批 submit
    max_wait_ms         REAL,
    -- 被等的长请求（防饿死策略的证据，S2 用）
    oldest_request_id   TEXT,
    notes               TEXT,
    PRIMARY KEY (run_id, batch_id),
    CHECK (max_prompt_tokens >= min_prompt_tokens),
    CHECK (sum_prompt_tokens >= max_prompt_tokens)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_batches_run_submit ON batches(run_id, submit_ns);

-- ---------------------------------------------------------------- 3. requests
-- 一条请求一行。必填的只有 planned / arrived —— 异常路径上后面的点可能根本没有，
-- 缺就是 NULL，不补 0（B.7 "拿不到的量写进 known_gaps，不估算、不补 0"）。
CREATE TABLE IF NOT EXISTS requests (
    run_id              TEXT    NOT NULL REFERENCES runs(run_id) ON DELETE RESTRICT,
    request_id          TEXT    NOT NULL,
    -- 客户端侧（负载器）：planned 是计划时刻，sent 是实际发出时刻
    -- client_lag = sent_ns - planned_ns（G1 的 < 5 ms 就判这个）
    --
    -- planned_ns 允许 NULL：不经负载器的请求（warmup 探针、手工 /generate）
    -- 根本不存在"计划时刻"。给它们补 0 会凭空造出一个巨大的 client_lag，
    -- 所以宁可 NULL（B.7 不补 0），统计时 WHERE planned_ns IS NOT NULL。
    planned_ns          INTEGER,
    sent_ns             INTEGER,
    -- 服务端五段（S0 已对齐，CPU 侧逐点差 < 1 ms）
    --
    -- 允许 NULL 的唯一理由是"这条请求根本没到服务端"：
    -- 被拒（rejected）、客户端超时（timeout）、仍在排队（still_queued）、
    -- 以及负载器自己丢掉的（client_overflow）。这些行必须进库（B.9 分母=提交数，
    -- 失败不许从分母里剔除），但它们确实没有服务端时间点，补 0 等于造假。
    arrived_ns          INTEGER,
    enqueued_ns         INTEGER,
    processing_start_ns INTEGER,
    first_token_ns      INTEGER,
    finish_ns           INTEGER,
    -- 单列的量（tokenize 不许混进 prefill，AGENT.md C 红线）
    prompt_class        TEXT    NOT NULL CHECK (prompt_class IN ('short', 'long')),
    prompt_tokens       INTEGER,
    tokenize_ms         REAL,
    max_tokens          INTEGER NOT NULL CHECK (max_tokens > 0),
    output_tokens       INTEGER,
    finish_reason       TEXT,
    -- 归属批次（S2 落库；组批权在服务层，AGENT.md B.16）
    batch_id            TEXT,
    -- 结束状态。成功率分母 = 提交数，失败必须分列（AGENT.md B.9）
    --
    -- client_overflow 单独一类，不许并进 rejected：它是**负载器自己的在飞上限**
    -- 把请求丢掉了，不是服务端拒收。混在一起会把"测量工具撑不住"记到"服务不行"账上，
    -- 而这正好是 AGENT.md C 红线里最想避免的那类误判。
    -- 它也不进分母：请求根本没发出去，谈不上"提交"。
    status              TEXT    NOT NULL
                                CHECK (status IN ('success', 'error', 'rejected',
                                                  'timeout', 'still_queued',
                                                  'client_overflow')),
    error               TEXT,
    is_warmup           INTEGER NOT NULL DEFAULT 0 CHECK (is_warmup IN (0, 1)),
    -- 第二路（引擎 RequestStateStats）原始字段，秒 / monotonic；只做校验用
    engine_metrics_json TEXT,
    PRIMARY KEY (run_id, request_id),
    -- 只发了一半的客户端记录没有意义：没有计划时刻就谈不上 lag
    CHECK (sent_ns IS NULL OR planned_ns IS NOT NULL),
    -- 成功必须真的走完服务端：到达与结束两个点缺一不可
    CHECK (status <> 'success' OR (arrived_ns IS NOT NULL AND finish_ns IS NOT NULL)),
    FOREIGN KEY (run_id, batch_id) REFERENCES batches(run_id, batch_id)
        ON DELETE RESTRICT
) STRICT;

CREATE INDEX IF NOT EXISTS idx_requests_run_status
    ON requests(run_id, status, prompt_class);
CREATE INDEX IF NOT EXISTS idx_requests_run_arrived
    ON requests(run_id, arrived_ns);
CREATE INDEX IF NOT EXISTS idx_requests_batch
    ON requests(run_id, batch_id) WHERE batch_id IS NOT NULL;

-- ---------------------------------------------------------------- 4. config_changes
-- 生效配置的变更流水（含 S5 的"无关变更"混淆测试）。只追加。
CREATE TABLE IF NOT EXISTS config_changes (
    change_id           TEXT    PRIMARY KEY,
    run_id              TEXT    REFERENCES runs(run_id) ON DELETE RESTRICT,
    ts_ns               INTEGER NOT NULL,
    -- manifest=run 自带；action=处置动作引发；manual=人工；engine=引擎自报
    source              TEXT    NOT NULL CHECK (source IN ('manifest', 'action',
                                                           'manual', 'engine')),
    config_key          TEXT    NOT NULL,
    old_value           TEXT,
    new_value           TEXT,
    -- 变更后的配置版本（与 runs.config_sha256 / actions.target_config_version 对得上）
    config_version      TEXT    NOT NULL,
    action_id           TEXT,
    note                TEXT
) STRICT;

CREATE INDEX IF NOT EXISTS idx_config_changes_run_ts
    ON config_changes(run_id, ts_ns);

-- ---------------------------------------------------------------- 5. incidents
-- 告警事件。**只含外部可观测信息，不含根因**（PLAN §7）。
-- 根因只在 eval/ground_truth/ 下，诊断程序读不到（AGENT.md B.12）。
CREATE TABLE IF NOT EXISTS incidents (
    incident_id         TEXT    PRIMARY KEY,
    run_id              TEXT    REFERENCES runs(run_id) ON DELETE RESTRICT,
    -- 检测窗口与检测时刻：MTTD = detected_at_ns - window_end_ns
    window_start_ns     INTEGER NOT NULL,
    window_end_ns       INTEGER NOT NULL,
    detected_at_ns      INTEGER NOT NULL,
    -- 触发它的规则（S4 按 conf/slo.yaml 的预注册阈值判）
    rule_name           TEXT    NOT NULL,
    metric              TEXT    NOT NULL,
    comparator          TEXT    NOT NULL CHECK (comparator IN ('>', '>=', '<', '<=')),
    threshold           REAL    NOT NULL,
    observed_value      REAL    NOT NULL,
    severity            TEXT    NOT NULL CHECK (severity IN ('info', 'warn', 'critical')),
    -- 事件合并（S4）：同一 event_key 的连续告警并成一条
    event_key           TEXT,
    merged_into         TEXT    REFERENCES incidents(incident_id) ON DELETE RESTRICT,
    -- 受影响请求 + 采样证据，指得到 request_id（B.12 / C 红线）
    evidence_json       TEXT    NOT NULL,
    CHECK (window_end_ns >= window_start_ns),
    CHECK (detected_at_ns >= window_end_ns)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_incidents_run_window
    ON incidents(run_id, window_start_ns);
CREATE INDEX IF NOT EXISTS idx_incidents_event_key
    ON incidents(event_key) WHERE event_key IS NOT NULL;

-- ---------------------------------------------------------------- 6. diagnoses
-- 一次诊断 = 一个 incident 的候选根因排序 + 证据。
-- primary_cause 可空：允许"证据不足，排不出首位"这种诚实结论
-- （G5 明确要求有一个真实误诊或记录不足的案例，表结构不能逼着它编）。
CREATE TABLE IF NOT EXISTS diagnoses (
    diagnosis_id        TEXT    PRIMARY KEY,
    incident_id         TEXT    NOT NULL REFERENCES incidents(incident_id) ON DELETE RESTRICT,
    created_at_ns       INTEGER NOT NULL,
    -- 规则/模型版本，保证"同一份输入可复现同一个诊断"
    engine_version      TEXT    NOT NULL,
    primary_cause       TEXT,
    confidence          REAL    CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    -- [{"cause": ..., "score": ..., "evidence": {...}}, ...] 按 score 降序
    ranked_json         TEXT    NOT NULL,
    -- 必须指到 request_id / batch_id（C 红线：追不回就不许写）
    evidence_json       TEXT    NOT NULL,
    notes               TEXT
) STRICT;

CREATE INDEX IF NOT EXISTS idx_diagnoses_incident
    ON diagnoses(incident_id, created_at_ns);

-- ---------------------------------------------------------------- 7. actions
-- 处置账本。一行 = 一次状态迁移，PK 含 seq，所以只追加、不 UPDATE（B.15）。
--
-- seq=0  提议（status='proposed'，必带 proposal_json）
-- seq=1  人工 approve（status='approved'，必带 actor）
-- seq=2  执行（status='executed'，必带 target_config_version + 观察窗）
-- seq=3  观察窗结束（status='observed'，result_json 记前后对比）
-- seq=4  撤销（status='undone'，undo_of_action_id 指回原动作）
-- 当前状态 = 该 action_id 里 seq 最大的那一行。
--
-- 为什么不做成"一行一个 action + UPDATE 状态"：B.15 要求账本不删不改，
-- 而"改了配置"这件事的证据恰恰是每一次状态迁移本身。UPDATE 会把
-- "谁在什么时候批准"覆盖掉，所以拆成多行。
CREATE TABLE IF NOT EXISTS actions (
    action_id            TEXT    NOT NULL,
    seq                  INTEGER NOT NULL CHECK (seq >= 0),
    ts_ns                INTEGER NOT NULL,
    status               TEXT    NOT NULL
                                 CHECK (status IN ('proposed', 'approved', 'rejected',
                                                   'executed', 'observed', 'undone',
                                                   'failed', 'expired')),
    -- 谁做的：human:<name> / agent:<name>；approve 必须是 human（S6 人工闸门）
    actor                TEXT,
    action_type          TEXT    NOT NULL
                                 CHECK (action_type IN ('restore_config', 'isolate_long',
                                                        'resize_capacity', 'noop')),
    incident_id          TEXT    REFERENCES incidents(incident_id) ON DELETE RESTRICT,
    -- 提议三件套：影响面 / 预期收益 / 回滚方案
    proposal_json        TEXT,
    expected_effect      TEXT,
    rollback_plan        TEXT,
    -- 变更即事务四件套：目标版本 / 观察窗 / undo 指针（B.15）
    target_config_version TEXT,
    observe_window_s     REAL    CHECK (observe_window_s IS NULL OR observe_window_s > 0),
    observe_start_ns     INTEGER,
    observe_end_ns       INTEGER,
    undo_of_action_id    TEXT,
    result_json          TEXT,
    PRIMARY KEY (action_id, seq),
    -- 提议行必须自带方案，否则后面无从审核
    CHECK (status <> 'proposed' OR proposal_json IS NOT NULL),
    -- 批准必须有主体，不许"系统自动批准"
    CHECK (status <> 'approved' OR actor IS NOT NULL),
    -- 执行必须有目标配置版本，否则撤销时不知道回哪一版
    CHECK (status <> 'executed' OR target_config_version IS NOT NULL),
    -- 撤销必须指回被撤销的动作
    CHECK (status <> 'undone' OR undo_of_action_id IS NOT NULL)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_actions_incident ON actions(incident_id, ts_ns);

-- ---------------------------------------------------------------- 账本保护
-- 只追加：DELETE 与 UPDATE 一律拒绝。
-- 这不是洁癖：B.15 的"不删不改"靠口头约定迟早会被某段代码破掉，
-- 而这条约束一旦破了，处置实验的可追溯性就整个没了。
CREATE TRIGGER IF NOT EXISTS trg_actions_no_delete
BEFORE DELETE ON actions
BEGIN
    SELECT RAISE(ABORT, 'actions 是只追加账本，禁止 DELETE（AGENT.md B.15）');
END;

CREATE TRIGGER IF NOT EXISTS trg_actions_no_update
BEFORE UPDATE ON actions
BEGIN
    SELECT RAISE(ABORT, 'actions 只追加；状态迁移请插入新 seq，不许 UPDATE（AGENT.md B.15）');
END;

CREATE TRIGGER IF NOT EXISTS trg_config_changes_no_delete
BEFORE DELETE ON config_changes
BEGIN
    SELECT RAISE(ABORT, 'config_changes 是只追加流水，禁止 DELETE（AGENT.md B.15）');
END;

CREATE TRIGGER IF NOT EXISTS trg_config_changes_no_update
BEFORE UPDATE ON config_changes
BEGIN
    SELECT RAISE(ABORT, 'config_changes 是只追加流水，禁止 UPDATE（AGENT.md B.15）');
END;
