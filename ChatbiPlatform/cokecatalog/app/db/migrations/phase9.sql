-- Phase 9：ModelOps 模型路由扩展（SUMMARY 阶段独立绑定轻快小模型，不抢占主解析模型资源）
ALTER TABLE ai_model_route
    ADD COLUMN IF NOT EXISTS summary_model_version VARCHAR(128),
    ADD COLUMN IF NOT EXISTS summary_enabled BOOLEAN NOT NULL DEFAULT TRUE;

COMMENT ON COLUMN ai_model_route.summary_model_version IS
    'SUMMARY 阶段专用模型版本（如 7B/14B），为空时回退默认模型';
COMMENT ON COLUMN ai_model_route.summary_enabled IS
    '是否启用 SUMMARY 阶段独立模型路由开关';
