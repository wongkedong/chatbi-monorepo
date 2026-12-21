-- ============================================================================
-- Phase 6A Task 2: 会话治理持久化与语义字段预留扩展（幂等迁移）
--
-- 说明：
--   1. 新增 chat_session 会话持久化表，并扩展归档 / 置顶 / 软删除 /
--      轮次数 / 首轮问题等治理列（兼容已存在的 chat_session 表）；
--   2. 为 Task 3 预留 meta_field_pool 语义字段归属与注释列；
--   3. 所有语句均可重复执行（IF NOT EXISTS），不破坏既有数据。
-- ============================================================================

-- 1. 会话持久化与治理表 --------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_session (
    session_id          VARCHAR(64) PRIMARY KEY,
    user_id             VARCHAR(128) NOT NULL,
    title               TEXT NOT NULL DEFAULT '新对话',
    active_dsl          JSONB,
    active_question     TEXT,
    active_turn_index   INTEGER,
    turns               JSONB NOT NULL DEFAULT '[]'::JSONB,
    is_archived         BOOLEAN NOT NULL DEFAULT FALSE,
    archived_at         TIMESTAMP,
    is_pinned           BOOLEAN NOT NULL DEFAULT FALSE,
    deleted_at          TIMESTAMP,
    turn_count          INT NOT NULL DEFAULT 0,
    first_question      TEXT,
    created_at          TIMESTAMP NOT NULL DEFAULT now(),
    updated_at          TIMESTAMP NOT NULL DEFAULT now()
);

ALTER TABLE chat_session
    ADD COLUMN IF NOT EXISTS is_archived BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS is_pinned BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS turn_count INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS first_question TEXT;

CREATE INDEX IF NOT EXISTS idx_chat_session_user_order
    ON chat_session (user_id, is_pinned DESC, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_chat_session_user_status
    ON chat_session (user_id, is_archived, deleted_at);

-- 2. 为 Task 3 预留语义字段归属 / 注释列 ---------------------------------------
ALTER TABLE meta_field_pool
    ADD COLUMN IF NOT EXISTS scope_type VARCHAR(16) NOT NULL DEFAULT 'SHARED_POOL',
    ADD COLUMN IF NOT EXISTS owner_object_id VARCHAR(64),
    ADD COLUMN IF NOT EXISTS column_comment TEXT NOT NULL DEFAULT '';
