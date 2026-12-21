-- ============================================================================
-- Phase 6B Task 1: RAG 多版本向量索引与离线评测治理表（幂等迁移）
--
-- 说明：
--   1. 新增 rag_index_version（向量索引版本表）；
--   2. 新增 rag_eval_run / rag_eval_item（召回离线评测批次与明细）；
--   3. 所有语句均可重复执行（IF NOT EXISTS），不破坏既有数据。
-- ============================================================================

-- 1. 向量索引版本表 -----------------------------------------------------------
CREATE TABLE IF NOT EXISTS rag_index_version (
    version_id       VARCHAR(64) PRIMARY KEY,
    es_index_name    VARCHAR(128) UNIQUE NOT NULL,
    embedding_model  VARCHAR(256) NOT NULL,
    embedding_dim    INT NOT NULL DEFAULT 512,
    bm25_weight      FLOAT DEFAULT 0.4,
    vector_weight    FLOAT DEFAULT 0.6,
    rrf_k            INT DEFAULT 60,
    doc_count        INT DEFAULT 0,
    status           VARCHAR(24) DEFAULT 'BUILDING'
        CHECK (status IN ('BUILDING', 'READY', 'FAILED', 'ARCHIVED')),
    is_active        BOOLEAN DEFAULT FALSE,
    is_best          BOOLEAN DEFAULT FALSE,
    metrics_json     JSONB DEFAULT '{}'::JSONB,
    notes            TEXT,
    created_by       VARCHAR(64),
    created_at       TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rag_index_version_status
    ON rag_index_version (status, created_at DESC);

-- 2. 召回离线评测批次表 -------------------------------------------------------
CREATE TABLE IF NOT EXISTS rag_eval_run (
    eval_id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    version_id      VARCHAR(64) REFERENCES rag_index_version (version_id) ON DELETE SET NULL,
    dataset_tag     VARCHAR(64) DEFAULT 'ALL',
    total_queries   INT DEFAULT 0,
    recall_at_5     FLOAT DEFAULT 0,
    recall_at_10    FLOAT DEFAULT 0,
    mrr             FLOAT DEFAULT 0,
    ndcg_at_10      FLOAT DEFAULT 0,
    avg_latency_ms  FLOAT DEFAULT 0,
    triggered_by    VARCHAR(64),
    created_at      TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rag_eval_run_version
    ON rag_eval_run (version_id, created_at DESC);

-- 3. 召回离线评测明细表 -------------------------------------------------------
CREATE TABLE IF NOT EXISTS rag_eval_item (
    item_id                BIGSERIAL PRIMARY KEY,
    eval_id                UUID REFERENCES rag_eval_run (eval_id) ON DELETE CASCADE,
    case_id                UUID,
    question               TEXT,
    expected_pool_ids      TEXT[],
    recalled_pool_ids      TEXT[],
    hit_at_5               BOOLEAN DEFAULT FALSE,
    hit_at_10              BOOLEAN DEFAULT FALSE,
    reciprocal_rank        FLOAT DEFAULT 0,
    channel_breakdown_json JSONB DEFAULT '{}'::JSONB
);

CREATE INDEX IF NOT EXISTS idx_rag_eval_item_run
    ON rag_eval_item (eval_id, item_id);
