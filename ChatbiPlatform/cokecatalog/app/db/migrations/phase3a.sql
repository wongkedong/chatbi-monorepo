-- ============================================================================
-- Phase 3A Task 1: chatbi_meta 高阶分析业务表扩展（幂等迁移）
--
-- 说明：
--   1. 新增 5 张业务表：user_favorite_query / query_snapshot /
--      meta_subscription / subscription_run_log / im_user_binding；
--   2. 写入默认 mock_webhook 绑定关系（im_admin->admin、im_mgr_a->mgr_a、
--      im_mgr_b->mgr_b）；
--   3. 所有语句均可重复执行（IF NOT EXISTS / ON CONFLICT），不破坏既有元数据。
-- ============================================================================

-- 1. 常用问数收藏 -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_favorite_query (
    fav_id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         TEXT NOT NULL,
    fav_name        TEXT NOT NULL,
    question        TEXT NOT NULL,
    dsl_json        JSONB NOT NULL,
    chart_spec_json JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_user_favorite_query_user
    ON user_favorite_query (user_id, created_at DESC);

-- 2. 结果快照（不可篡改，默认 30 天有效） -------------------------------------
CREATE TABLE IF NOT EXISTS query_snapshot (
    snapshot_id        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_user_id      TEXT NOT NULL,
    question           TEXT NOT NULL,
    dsl_json           JSONB,
    caliber_card_json  JSONB,
    columns_json       JSONB,
    rows_json          JSONB,
    chart_spec_json    JSONB,
    summary            TEXT,
    analysis_mode      VARCHAR(32) NOT NULL DEFAULT 'SQL',
    sandbox_code       TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at         TIMESTAMPTZ NOT NULL DEFAULT (now() + INTERVAL '30 days')
);

CREATE INDEX IF NOT EXISTS idx_query_snapshot_owner
    ON query_snapshot (owner_user_id, created_at DESC);

-- 3. 定时推数订阅 -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_subscription (
    sub_id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_user_id           TEXT NOT NULL,
    owner_roles_json        JSONB NOT NULL DEFAULT '[]'::JSONB,
    owner_attrs_json        JSONB NOT NULL DEFAULT '{}'::JSONB,
    sub_name                TEXT NOT NULL,
    question                TEXT NOT NULL,
    dsl_json                JSONB,
    cron_expr               TEXT NOT NULL,
    channel_type            VARCHAR(32) NOT NULL DEFAULT 'mock_webhook',
    webhook_url_encrypted   TEXT,
    sign_secret_encrypted   TEXT,
    is_enabled              BOOLEAN NOT NULL DEFAULT TRUE,
    last_run_at             TIMESTAMPTZ,
    last_status             VARCHAR(32),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_meta_subscription_owner
    ON meta_subscription (owner_user_id, created_at DESC);

-- 4. 订阅运行日志 -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS subscription_run_log (
    run_id       BIGSERIAL PRIMARY KEY,
    sub_id       UUID NOT NULL REFERENCES meta_subscription (sub_id) ON DELETE CASCADE,
    snapshot_id  UUID REFERENCES query_snapshot (snapshot_id) ON DELETE SET NULL,
    trigger_type VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
    row_count    INTEGER NOT NULL DEFAULT 0,
    push_status  VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    error_msg    TEXT,
    latency_ms   INTEGER,
    executed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_subscription_run_log_sub
    ON subscription_run_log (sub_id, executed_at DESC);

-- 5. IM 用户绑定 --------------------------------------------------------------
CREATE TABLE IF NOT EXISTS im_user_binding (
    id               BIGSERIAL PRIMARY KEY,
    channel_type     VARCHAR(32) NOT NULL,
    im_open_id       VARCHAR(128) NOT NULL,
    platform_user_id VARCHAR(64) NOT NULL,
    status           VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
    CONSTRAINT uq_im_user_binding_channel_open UNIQUE (channel_type, im_open_id)
);

-- 默认 Mock Webhook 绑定关系（幂等） -------------------------------------------
INSERT INTO im_user_binding (channel_type, im_open_id, platform_user_id, status)
VALUES
    ('mock_webhook', 'im_admin', 'admin', 'ACTIVE'),
    ('mock_webhook', 'im_mgr_a', 'mgr_a', 'ACTIVE'),
    ('mock_webhook', 'im_mgr_b', 'mgr_b', 'ACTIVE')
ON CONFLICT (channel_type, im_open_id) DO UPDATE SET
    platform_user_id = EXCLUDED.platform_user_id,
    status = EXCLUDED.status;
