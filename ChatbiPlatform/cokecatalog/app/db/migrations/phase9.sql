-- Phase 9：ModelOps 模型路由扩展（SUMMARY 阶段独立绑定轻快小模型，不抢占主解析模型资源）
ALTER TABLE ai_model_route
    ADD COLUMN IF NOT EXISTS summary_model_version VARCHAR(128),
    ADD COLUMN IF NOT EXISTS summary_enabled BOOLEAN NOT NULL DEFAULT TRUE;

COMMENT ON COLUMN ai_model_route.summary_model_version IS
    'SUMMARY 阶段专用模型版本（如 7B/14B），为空时回退默认模型';
COMMENT ON COLUMN ai_model_route.summary_enabled IS
    '是否启用 SUMMARY 阶段独立模型路由开关';

-- Phase 9：审计日志与结果快照扩展（流式总结文本/核验模式/截断/聚合口径/RLS 声明）
ALTER TABLE query_audit_log
    ADD COLUMN IF NOT EXISTS summary_text TEXT,
    ADD COLUMN IF NOT EXISTS summary_mode VARCHAR(24),
    ADD COLUMN IF NOT EXISTS is_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS aggregation_scope VARCHAR(32),
    ADD COLUMN IF NOT EXISTS rls_scope_text TEXT;

ALTER TABLE query_snapshot
    ADD COLUMN IF NOT EXISTS summary_text TEXT,
    ADD COLUMN IF NOT EXISTS summary_mode VARCHAR(24),
    ADD COLUMN IF NOT EXISTS is_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS aggregation_scope VARCHAR(32),
    ADD COLUMN IF NOT EXISTS rls_scope_text TEXT;

COMMENT ON COLUMN query_audit_log.summary_text IS '受控流式总结最终文本';
COMMENT ON COLUMN query_audit_log.summary_mode IS '总结模式：LLM_VERIFIED | TEMPLATE_FALLBACK | SKIPPED';
COMMENT ON COLUMN query_audit_log.is_truncated IS '主查询是否触发 LIMIT 截断';
COMMENT ON COLUMN query_audit_log.aggregation_scope IS '统计口径：FULL_MEMORY | FULL_COMPANION_AGG | SAMPLE_TOP_N';
COMMENT ON COLUMN query_audit_log.rls_scope_text IS 'RLS 权限范围声明文本';
