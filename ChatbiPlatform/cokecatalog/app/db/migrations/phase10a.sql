-- ============================================================================
-- Phase 10A Task 1: 字段分组、业务口径规则与单轨关系派生列（幂等迁移）
--
-- 说明：
--   1. 新增字段分组表 meta_field_group（实体下业务主题面，不参与 JOIN 拓扑）；
--   2. 新增业务口径与规则表 meta_business_rule；
--   3. 扩展 meta_field_pool：group_id / ai_visible / is_join_only；
--   4. 扩展 meta_entity_relation：physical_override_json；
--   5. 扩展 meta_join_edge：derived_from_entity_relation_id（供派生同步标记），
--      并重建兼容视图 meta_object_relation 以包含新增列；
--   6. 存量平滑初始化：默认实体 ent_product 的 3 个标准字段分组与 3 条示范规则；
--   7. 所有语句均可重复执行（IF NOT EXISTS / ON CONFLICT / CREATE OR REPLACE）。
-- ============================================================================

-- 1. 字段分组表（实体下业务主题面） --------------------------------------------
CREATE TABLE IF NOT EXISTS meta_field_group (
    group_id          VARCHAR(64) PRIMARY KEY,
    entity_id         VARCHAR(64) NOT NULL
        REFERENCES meta_entity (entity_id) ON DELETE CASCADE,
    group_name        VARCHAR(64) NOT NULL,
    trigger_keywords  TEXT[] NOT NULL DEFAULT '{}',
    sort_order        INTEGER NOT NULL DEFAULT 0,
    description       TEXT NOT NULL DEFAULT '',
    created_at        TIMESTAMP NOT NULL DEFAULT now(),
    updated_at        TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_field_group_entity
    ON meta_field_group (entity_id);

-- 2. 业务口径与规则表 -----------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_business_rule (
    rule_id            VARCHAR(64) PRIMARY KEY,
    rule_name          VARCHAR(128) NOT NULL,
    rule_type          VARCHAR(24) NOT NULL
        CHECK (rule_type IN ('NAMED_FILTER', 'DEFAULT_SCOPE', 'TERM_CONVENTION')),
    domain_id          VARCHAR(64),
    entity_id          VARCHAR(64),
    trigger_keywords   TEXT[] NOT NULL DEFAULT '{}',
    filter_expr_json   JSONB NOT NULL DEFAULT '{}'::JSONB,
    rule_prompt_text   TEXT NOT NULL,
    is_active          BOOLEAN NOT NULL DEFAULT TRUE,
    created_at         TIMESTAMP NOT NULL DEFAULT now(),
    updated_at         TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_business_rule_type
    ON meta_business_rule (rule_type);

CREATE INDEX IF NOT EXISTS idx_business_rule_domain
    ON meta_business_rule (domain_id);

-- 3. 扩展 meta_field_pool：字段分组归属 / AI 可见性 / JOIN_ONLY 技术列 ----------
ALTER TABLE meta_field_pool
    ADD COLUMN IF NOT EXISTS group_id VARCHAR(64)
        REFERENCES meta_field_group (group_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS ai_visible BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS is_join_only BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS idx_field_pool_group
    ON meta_field_pool (group_id);

-- 4. 扩展 meta_entity_relation：可选物理列覆盖配对 --------------------------------
ALTER TABLE meta_entity_relation
    ADD COLUMN IF NOT EXISTS physical_override_json JSONB NOT NULL DEFAULT '{}'::JSONB;

-- 5. 扩展 meta_join_edge：派生来源标记并刷新兼容视图 -----------------------------
ALTER TABLE meta_join_edge
    ADD COLUMN IF NOT EXISTS derived_from_entity_relation_id VARCHAR(64);

CREATE INDEX IF NOT EXISTS idx_join_edge_derived_from
    ON meta_join_edge (derived_from_entity_relation_id);

CREATE OR REPLACE VIEW meta_object_relation AS
SELECT * FROM meta_join_edge;

-- 6. 存量平滑种子初始化：默认实体 ent_product 的 3 个标准字段分组 -----------------
INSERT INTO meta_field_group (
    group_id, entity_id, group_name, trigger_keywords, sort_order, description
) VALUES
    ('grp_prod_basic', 'ent_product', '基本信息',
     ARRAY['基本信息', '产品概况', '基础信息']::TEXT[], 1,
     '产品主数据基础属性：代码、名称、类型、风险等级与基金经理'),
    ('grp_prod_val', 'ent_product', '估值与持仓',
     ARRAY['估值', '净值', '持仓']::TEXT[], 2,
     '产品每日估值、持仓份额、单位净值与资产规模'),
    ('grp_prod_risk', 'ent_product', '风险指标',
     ARRAY['风险', '风控', '回撤']::TEXT[], 3,
     '产品收益表现、风险指标与最大回撤')
ON CONFLICT (group_id) DO UPDATE SET
    entity_id = EXCLUDED.entity_id,
    group_name = EXCLUDED.group_name,
    trigger_keywords = EXCLUDED.trigger_keywords,
    sort_order = EXCLUDED.sort_order,
    description = EXCLUDED.description,
    updated_at = now();

-- 7. 存量产品语义字段自动归入对应分组（仅填充尚未分组的字段，幂等） ---------------
UPDATE meta_field_pool
SET group_id = 'grp_prod_basic', updated_at = now()
WHERE group_id IS NULL
  AND pool_id IN (
      'pool_prod_code',
      'pool_prod_name',
      'pool_prod_type',
      'pool_risk_level',
      'pool_manager_name'
  );

UPDATE meta_field_pool
SET group_id = 'grp_prod_val', updated_at = now()
WHERE group_id IS NULL
  AND pool_id IN (
      'pool_trade_date',
      'pool_holding_share',
      'pool_nav',
      'pool_aum',
      'pool_calc_nav'
  );

UPDATE meta_field_pool
SET group_id = 'grp_prod_risk', updated_at = now()
WHERE group_id IS NULL
  AND pool_id IN (
      'pool_return_1m',
      'pool_return_ytd',
      'pool_max_drawdown'
  );

-- 8. 存量平滑种子初始化：3 条示范业务口径规则 ------------------------------------
INSERT INTO meta_business_rule (
    rule_id, rule_name, rule_type, domain_id, entity_id,
    trigger_keywords, filter_expr_json, rule_prompt_text, is_active
) VALUES
    (
        'rule_active_prod',
        '存续产品',
        'NAMED_FILTER',
        'dom_product',
        'ent_product',
        ARRAY['存续产品', '在运作产品', '存续']::TEXT[],
        '{"logic": "AND", "conditions": [{"pool_id": "pool_prod_status", "op": "EQ", "value": "存续"}]}'::JSONB,
        '“存续产品”指当前仍在运作的产品（存续状态为存续），排除已清算、终止或募集失败的产品；用户询问存续/在运作产品时自动附加该过滤口径。',
        TRUE
    ),
    (
        'rule_latest_trade_date',
        '未指定日期默认最新交易日',
        'DEFAULT_SCOPE',
        'dom_product',
        'ent_product',
        ARRAY['最新交易日', '未指定日期', '默认日期']::TEXT[],
        '{"time_pool_id": "pool_trade_date", "type": "LATEST"}'::JSONB,
        '查询产品估值或持仓指标且用户未指定日期范围时，默认锁定最新交易日（MAX(trade_date)）的时点数据。',
        TRUE
    ),
    (
        'rule_ytd_convention',
        '今年以来 YTD 统计口径',
        'TERM_CONVENTION',
        'dom_product',
        NULL,
        ARRAY['今年以来', 'YTD', '年内收益']::TEXT[],
        '{"term": "YTD", "time_pool_id": "pool_trade_date", "start": "YEAR_START", "end": "LATEST_TRADE_DATE"}'::JSONB,
        '“今年以来 / YTD”统计口径指从当年 1 月 1 日（或当年首个交易日）起至最新交易日的累计表现。',
        TRUE
    )
ON CONFLICT (rule_id) DO UPDATE SET
    rule_name = EXCLUDED.rule_name,
    rule_type = EXCLUDED.rule_type,
    domain_id = EXCLUDED.domain_id,
    entity_id = EXCLUDED.entity_id,
    trigger_keywords = EXCLUDED.trigger_keywords,
    filter_expr_json = EXCLUDED.filter_expr_json,
    rule_prompt_text = EXCLUDED.rule_prompt_text,
    is_active = EXCLUDED.is_active,
    updated_at = now();
