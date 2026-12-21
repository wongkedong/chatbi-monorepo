-- ============================================================================
-- Phase 8 Task 1: 双引擎契约、两段式 parse/execute 与演化追踪底座（幂等迁移）
--
-- 说明：
--   1. 扩展 ai_model_route / ai_eval_run / query_audit_log：
--      engine_mode / sc_votes / parsed_s2sql / corrected_s2sql / sc_consensus_score；
--   2. 新增 query_parse_artifact（两段式解析持久化）；
--   3. 新增 ai_memory_candidate（自动记忆回流 PENDING 收件箱）；
--   4. 扩展 ai_golden_dataset：新增 expected_s2sql 可选列；
--   5. 所有语句均可重复执行（IF NOT EXISTS），不破坏既有数据。
-- ============================================================================

-- 1. 扩展模型路由：引擎策略与自洽投票路数 --------------------------------------
ALTER TABLE ai_model_route
    ADD COLUMN IF NOT EXISTS engine_mode VARCHAR(16) NOT NULL DEFAULT 'DSL'
        CHECK (engine_mode IN ('DSL', 'S2SQL', 'AUTO')),
    ADD COLUMN IF NOT EXISTS sc_votes INTEGER NOT NULL DEFAULT 1
        CHECK (sc_votes >= 1);

-- 2. 扩展离线评测批次：三段 SQL 演化追踪与引擎配置 ------------------------------
ALTER TABLE ai_eval_run
    ADD COLUMN IF NOT EXISTS engine_mode VARCHAR(16) NOT NULL DEFAULT 'DSL'
        CHECK (engine_mode IN ('DSL', 'S2SQL', 'AUTO')),
    ADD COLUMN IF NOT EXISTS sc_votes INTEGER NOT NULL DEFAULT 1
        CHECK (sc_votes >= 1),
    ADD COLUMN IF NOT EXISTS parsed_s2sql TEXT,
    ADD COLUMN IF NOT EXISTS corrected_s2sql TEXT,
    ADD COLUMN IF NOT EXISTS sc_consensus_score DOUBLE PRECISION;

-- 3. 扩展查询审计日志：三段 SQL 演化追踪与引擎配置 ------------------------------
ALTER TABLE query_audit_log
    ADD COLUMN IF NOT EXISTS engine_mode VARCHAR(16) NOT NULL DEFAULT 'DSL'
        CHECK (engine_mode IN ('DSL', 'S2SQL', 'AUTO')),
    ADD COLUMN IF NOT EXISTS sc_votes INTEGER NOT NULL DEFAULT 1
        CHECK (sc_votes >= 1),
    ADD COLUMN IF NOT EXISTS parsed_s2sql TEXT,
    ADD COLUMN IF NOT EXISTS corrected_s2sql TEXT,
    ADD COLUMN IF NOT EXISTS sc_consensus_score DOUBLE PRECISION;

CREATE INDEX IF NOT EXISTS idx_audit_engine_mode
    ON query_audit_log (engine_mode, sc_votes, created_at DESC);

-- 4. 黄金标注集扩展：可选期望 S2SQL -------------------------------------------
ALTER TABLE ai_golden_dataset
    ADD COLUMN IF NOT EXISTS expected_s2sql TEXT;

-- 5. 两段式解析产物持久化表 ----------------------------------------------------
CREATE TABLE IF NOT EXISTS query_parse_artifact (
    parse_id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    query_id                UUID NOT NULL,
    user_id                 VARCHAR(64),
    session_id              VARCHAR(64),
    engine_mode             VARCHAR(16) NOT NULL DEFAULT 'DSL'
        CHECK (engine_mode IN ('DSL', 'S2SQL', 'AUTO')),
    question                TEXT NOT NULL DEFAULT '',
    dsl_json                JSONB,
    parsed_s2sql            TEXT,
    corrected_s2sql         TEXT,
    physical_sql            TEXT,
    caliber_card_json       JSONB,
    status                  VARCHAR(24) NOT NULL DEFAULT 'READY',
    -- execute 阶段保真执行所需附加信息（均可空，兼容仅写标准列的调用）
    sc_votes                INTEGER NOT NULL DEFAULT 1 CHECK (sc_votes >= 1),
    sc_consensus_score      DOUBLE PRECISION,
    datasource_id           VARCHAR(64) NOT NULL DEFAULT 'ds_default_pg',
    recalled_pools          JSONB,
    masking_specs           JSONB,
    columns_meta            JSONB,
    telemetry               JSONB,
    intent_type             VARCHAR(32) DEFAULT 'NEW_QUERY',
    change_notes            JSONB,
    alternative_interpretations JSONB,
    rule_corrections        JSONB NOT NULL DEFAULT '[]'::JSONB,
    rewritten_question      TEXT,
    executed_at             TIMESTAMPTZ,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE query_parse_artifact
    ADD COLUMN IF NOT EXISTS rule_corrections JSONB NOT NULL DEFAULT '[]'::JSONB;

CREATE INDEX IF NOT EXISTS idx_parse_artifact_query_id
    ON query_parse_artifact (query_id);
CREATE INDEX IF NOT EXISTS idx_parse_artifact_user
    ON query_parse_artifact (user_id, created_at DESC);

-- 6. 自动记忆回流收件箱（PENDING 审核转正） ------------------------------------
CREATE TABLE IF NOT EXISTS ai_memory_candidate (
    memory_id        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id        VARCHAR(64) DEFAULT 'dom_product',
    engine_mode      VARCHAR(16) NOT NULL DEFAULT 'DSL'
        CHECK (engine_mode IN ('DSL', 'S2SQL', 'AUTO')),
    question         TEXT NOT NULL DEFAULT '',
    schema_summary   TEXT NOT NULL DEFAULT '',
    dsl_json         JSONB,
    s2sql            TEXT,
    status           VARCHAR(16) NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')),
    source_audit_id  BIGINT,
    reviewed_by      VARCHAR(64),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_memory_candidate_status
    ON ai_memory_candidate (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_memory_candidate_question
    ON ai_memory_candidate (question);
