-- ============================================================================
-- Phase 2B Task 1: chatbi_meta 多数据源、脱敏与通用 RLS 元数据扩展（幂等迁移）
--
-- 说明：
--   1. 新增 meta_datasource，并写入默认 PostgreSQL 数据源 ds_default_pg；
--      encrypted_password 由 init_seed / apply_phase2b_migration 调用
--      app.security.crypto.encrypt_secret 使用 MASTER_ENCRYPTION_KEY 加密后覆盖，
--      本脚本中仅插入空占位以保证外键校验可通过；
--   2. meta_data_object 绑定 datasource_id（默认 ds_default_pg）；
--   3. meta_field_pool 新增 masking_rule / unmask_roles；
--   4. meta_rls_rule 新增 rule_name / value_type / allow_bypass_roles / status；
--   5. query_audit_log 新增 session_id / turn_index / intent_type / datasource_id / cache_hit；
--   6. 严禁写入任何 MySQL 信用风险域元数据，留待 Task 6 零代码接入验证。
-- 所有语句均可重复执行（IF NOT EXISTS / ON CONFLICT）。
-- ============================================================================

-- 1. 多数据源配置表 -----------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_datasource (
    ds_id               VARCHAR(64) PRIMARY KEY,
    ds_name             TEXT NOT NULL,
    dialect             VARCHAR(32) NOT NULL DEFAULT 'postgres'
        CHECK (dialect IN ('postgres', 'mysql', 'clickhouse')),
    host                TEXT NOT NULL,
    port                INTEGER NOT NULL,
    database_name       TEXT NOT NULL,
    username            TEXT NOT NULL,
    encrypted_password  TEXT NOT NULL,
    extra_params_json   JSONB NOT NULL DEFAULT '{}'::JSONB,
    is_default          BOOLEAN NOT NULL DEFAULT FALSE,
    status              VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 默认数据源占位（密文由 Python 侧 Fernet 加解密工具写入）
INSERT INTO meta_datasource (
    ds_id, ds_name, dialect, host, port, database_name, username,
    encrypted_password, extra_params_json, is_default, status
) VALUES (
    'ds_default_pg',
    '默认数据仓库 PostgreSQL',
    'postgres',
    '127.0.0.1',
    5432,
    'chatbi_warehouse',
    'wh_readonly',
    '',
    '{}'::JSONB,
    TRUE,
    'ACTIVE'
)
ON CONFLICT (ds_id) DO NOTHING;

-- 2. 数据对象绑定物理数据源 ---------------------------------------------------
ALTER TABLE meta_data_object
    ADD COLUMN IF NOT EXISTS datasource_id VARCHAR(64) NOT NULL DEFAULT 'ds_default_pg'
        REFERENCES meta_datasource (ds_id);

CREATE INDEX IF NOT EXISTS idx_meta_data_object_datasource
    ON meta_data_object (datasource_id);

-- 3. 语义字段敏感列脱敏配置 -----------------------------------------------------
ALTER TABLE meta_field_pool
    ADD COLUMN IF NOT EXISTS masking_rule VARCHAR(32) NOT NULL DEFAULT 'NONE'
        CHECK (masking_rule IN ('NONE', 'PHONE', 'ID_CARD', 'NAME', 'EMAIL', 'HASH')),
    ADD COLUMN IF NOT EXISTS unmask_roles TEXT[] NOT NULL DEFAULT '{}';

-- 4. 通用 RLS 规则扩展 --------------------------------------------------------
ALTER TABLE meta_rls_rule
    ADD COLUMN IF NOT EXISTS rule_name VARCHAR(128) NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS value_type VARCHAR(16) NOT NULL DEFAULT 'STRING'
        CHECK (value_type IN ('STRING', 'NUMBER')),
    ADD COLUMN IF NOT EXISTS allow_bypass_roles TEXT[] NOT NULL DEFAULT ARRAY['ADMIN']::TEXT[],
    ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
    ADD COLUMN IF NOT EXISTS user_attr_key VARCHAR(64);

UPDATE meta_rls_rule
SET rule_name = policy_name
WHERE rule_name IS NULL OR rule_name = '';

-- 存量规则关联 JWT attributes 键，并将旧占位符统一迁移为 :allowed_values
UPDATE meta_rls_rule
SET user_attr_key = CASE policy_key
    WHEN 'rls_fund_manager' THEN 'allowed_manager_ids'
    WHEN 'rls_desk' THEN 'allowed_desk_ids'
    WHEN 'rls_dept' THEN 'allowed_dept_codes'
    ELSE user_attr_key
END
WHERE user_attr_key IS NULL OR user_attr_key = '';

UPDATE meta_rls_rule
SET filter_expr = replace(
    replace(filter_expr, ':allowed_desk_ids', ':allowed_values'),
    ':allowed_ids', ':allowed_values'
)
WHERE filter_expr LIKE '%:allowed%';

-- 5. 审计日志多轮会话与缓存字段扩展 -------------------------------------------
ALTER TABLE query_audit_log
    ADD COLUMN IF NOT EXISTS session_id VARCHAR(64),
    ADD COLUMN IF NOT EXISTS turn_index INTEGER,
    ADD COLUMN IF NOT EXISTS intent_type VARCHAR(32),
    ADD COLUMN IF NOT EXISTS datasource_id VARCHAR(64) DEFAULT 'ds_default_pg',
    ADD COLUMN IF NOT EXISTS cache_hit BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS idx_audit_session
    ON query_audit_log (session_id, turn_index);
