-- ============================================================================
-- Phase 2A Task 1: chatbi_meta 元数据向后兼容扩展（幂等迁移）
--
-- 说明：
--   1. 新增 meta_domain / meta_entity_config / meta_few_shot 三张表；
--   2. 扩展 meta_field_pool（业务域、衍生公式、可加性、实体索引绑定）与
--      meta_data_object（业务域）；meta_join_edge.cardinality 已原生支持 N:M；
--   3. 老产品域数据默认归入 dom_product，并补充默认衍生公式池、实体索引配置
--      与 3 条产品域 Few-Shot；
--   4. 严禁在此写入任何限额域（dom_limit）元数据，留待 Task 6 零代码接入验证。
-- 所有语句均可重复执行（IF NOT EXISTS / ON CONFLICT）。
-- ============================================================================

-- 1. 新增业务域表 -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_domain (
    domain_id     VARCHAR(64) PRIMARY KEY,
    domain_name   TEXT NOT NULL,
    entity_name   TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    prompt_hints  TEXT NOT NULL DEFAULT '',
    status        VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2. 新增高基数实体索引配置表 -------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_entity_config (
    entity_index_key     VARCHAR(64) PRIMARY KEY,
    domain_id            VARCHAR(64) NOT NULL DEFAULT 'dom_product',
    display_name         TEXT NOT NULL,
    source_object_id     VARCHAR(64) NOT NULL,
    code_col             VARCHAR(64) NOT NULL,
    name_col             VARCHAR(64) NOT NULL,
    alias_cols           TEXT[] NOT NULL DEFAULT '{}',
    target_code_pool_id  VARCHAR(64) NOT NULL,
    status               VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 3. 新增动态 Few-Shot 表 -----------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_few_shot (
    shot_id     VARCHAR(64) PRIMARY KEY,
    domain_id   VARCHAR(64) NOT NULL DEFAULT 'dom_product',
    question    TEXT NOT NULL,
    dsl_json    JSONB NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    status      VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (domain_id) REFERENCES meta_domain (domain_id) ON DELETE CASCADE
);

-- 4. 扩展 meta_data_object：业务域归属（老数据默认 dom_product） ---------------
ALTER TABLE meta_data_object
    ADD COLUMN IF NOT EXISTS domain_id VARCHAR(64) NOT NULL DEFAULT 'dom_product';

-- 5. 扩展 meta_field_pool：业务域/衍生公式/可加性/实体索引 ---------------------
ALTER TABLE meta_field_pool
    ADD COLUMN IF NOT EXISTS domain_id VARCHAR(64) NOT NULL DEFAULT 'dom_product',
    ADD COLUMN IF NOT EXISTS pool_kind VARCHAR(16) NOT NULL DEFAULT 'BASE'
        CHECK (pool_kind IN ('BASE', 'FORMULA')),
    ADD COLUMN IF NOT EXISTS formula_expr TEXT,
    ADD COLUMN IF NOT EXISTS formula_deps TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS additivity VARCHAR(32) NOT NULL DEFAULT 'ADDITIVE'
        CHECK (additivity IN ('ADDITIVE', 'SEMI_ADDITIVE_LAST', 'SEMI_ADDITIVE_AVG', 'NON_ADDITIVE')),
    ADD COLUMN IF NOT EXISTS entity_index_key VARCHAR(64);

-- 6. 默认产品业务域 -----------------------------------------------------------
INSERT INTO meta_domain (
    domain_id, domain_name, entity_name, description, prompt_hints, status
) VALUES (
    'dom_product',
    '产品域',
    '产品',
    '产品基础信息、每日估值持仓与业绩指标分析',
    '产品代码形如 Y001；持仓份额、资产规模为时点半可加指标，跨多日查询且输出不含日期时默认取区间期末时点值；产品类型/风险等级等枚举过滤需翻译为物理编码；金额单位为元，收益率单位为%。',
    'ACTIVE'
)
ON CONFLICT (domain_id) DO UPDATE SET
    domain_name = EXCLUDED.domain_name,
    entity_name = EXCLUDED.entity_name,
    description = EXCLUDED.description,
    prompt_hints = EXCLUDED.prompt_hints,
    status = EXCLUDED.status,
    updated_at = now();

-- 7. 老产品域数据归入 dom_product（ADD COLUMN 默认值已回填既有行） -------------
UPDATE meta_data_object
SET domain_id = 'dom_product'
WHERE domain_id IS NULL OR domain_id = '';

UPDATE meta_field_pool
SET domain_id = 'dom_product'
WHERE domain_id IS NULL OR domain_id = '';

-- 8. 产品域指标口径扩展：半可加时点属性 + 高基数实体名称绑定 -------------------
UPDATE meta_field_pool
SET additivity = 'SEMI_ADDITIVE_LAST',
    updated_at = now()
WHERE pool_id IN ('pool_holding_share', 'pool_aum');

UPDATE meta_field_pool
SET entity_index_key = 'idx_product',
    updated_at = now()
WHERE pool_id = 'pool_prod_name';

-- 9. 产品域默认衍生公式池（基于基础池的 ${pool_id} 占位符表达式） ---------------
INSERT INTO meta_field_pool (
    pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis,
    synonyms, enum_values, status, domain_id, pool_kind, formula_expr,
    formula_deps, additivity, entity_index_key
) VALUES (
    'pool_calc_nav',
    '推算单位净值',
    '由资产规模与持仓份额推导的单位净值（元）',
    'NUMBER',
    '元',
    'SOFT',
    FALSE,
    ARRAY['推算净值', '净值推算'],
    NULL,
    'ACTIVE',
    'dom_product',
    'FORMULA',
    'ROUND(SUM(${pool_aum}) / NULLIF(SUM(${pool_holding_share}), 0), 4)',
    ARRAY['pool_aum', 'pool_holding_share'],
    'NON_ADDITIVE',
    NULL
)
ON CONFLICT (pool_id) DO UPDATE SET
    pool_name = EXCLUDED.pool_name,
    pool_desc = EXCLUDED.pool_desc,
    data_type = EXCLUDED.data_type,
    unit = EXCLUDED.unit,
    lock_level = EXCLUDED.lock_level,
    is_time_axis = EXCLUDED.is_time_axis,
    synonyms = EXCLUDED.synonyms,
    enum_values = EXCLUDED.enum_values,
    status = EXCLUDED.status,
    domain_id = EXCLUDED.domain_id,
    pool_kind = EXCLUDED.pool_kind,
    formula_expr = EXCLUDED.formula_expr,
    formula_deps = EXCLUDED.formula_deps,
    additivity = EXCLUDED.additivity,
    entity_index_key = EXCLUDED.entity_index_key,
    updated_at = now();

-- 10. 产品实体索引配置（产品名称对齐到产品代码） -------------------------------
INSERT INTO meta_entity_config (
    entity_index_key, domain_id, display_name, source_object_id,
    code_col, name_col, alias_cols, target_code_pool_id, status
) VALUES (
    'idx_product',
    'dom_product',
    '产品',
    'obj_prod_master',
    'prod_code',
    'prod_name',
    '{}'::TEXT[],
    'pool_prod_code',
    'ACTIVE'
)
ON CONFLICT (entity_index_key) DO UPDATE SET
    domain_id = EXCLUDED.domain_id,
    display_name = EXCLUDED.display_name,
    source_object_id = EXCLUDED.source_object_id,
    code_col = EXCLUDED.code_col,
    name_col = EXCLUDED.name_col,
    alias_cols = EXCLUDED.alias_cols,
    target_code_pool_id = EXCLUDED.target_code_pool_id,
    status = EXCLUDED.status,
    updated_at = now();

-- 11. 产品域默认 Few-Shot 样例（3 条） -----------------------------------------
INSERT INTO meta_few_shot (shot_id, domain_id, question, dsl_json, note, status) VALUES (
    'shot_prod_single_table',
    'dom_product',
    '查一下目前各产品的产品代码和持仓份额',
    '{"status":"READY","select":[{"pool_id":"pool_prod_code","agg":"NONE"},{"pool_id":"pool_holding_share","agg":"NONE"}],"time_range":{"time_pool_id":"pool_trade_date","type":"LATEST"},"filters":{"logic":"AND","conditions":[]},"order_by":[],"limit":1000}'::JSONB,
    '单表 0-JOIN 降级：仅涉及估值表',
    'ACTIVE'
)
ON CONFLICT (shot_id) DO UPDATE SET
    domain_id = EXCLUDED.domain_id,
    question = EXCLUDED.question,
    dsl_json = EXCLUDED.dsl_json,
    note = EXCLUDED.note,
    status = EXCLUDED.status,
    updated_at = now();

INSERT INTO meta_few_shot (shot_id, domain_id, question, dsl_json, note, status) VALUES (
    'shot_prod_top3_equity',
    'dom_product',
    '查目前权益类产品中持仓份额前3的产品名称和持仓份额',
    '{"status":"READY","select":[{"pool_id":"pool_prod_name","agg":"NONE"},{"pool_id":"pool_holding_share","agg":"SUM"}],"time_range":{"time_pool_id":"pool_trade_date","type":"LATEST"},"filters":{"logic":"AND","conditions":[{"pool_id":"pool_prod_type","agg":"NONE","op":"EQ","value":["权益类"]}]},"order_by":[{"pool_id":"pool_holding_share","agg":"SUM","direction":"DESC"}],"limit":3}'::JSONB,
    '跨表关联 + 枚举翻译 + 排序截断',
    'ACTIVE'
)
ON CONFLICT (shot_id) DO UPDATE SET
    domain_id = EXCLUDED.domain_id,
    question = EXCLUDED.question,
    dsl_json = EXCLUDED.dsl_json,
    note = EXCLUDED.note,
    status = EXCLUDED.status,
    updated_at = now();

INSERT INTO meta_few_shot (shot_id, domain_id, question, dsl_json, note, status) VALUES (
    'shot_prod_watermark',
    'dom_product',
    '查目前所有产品的名称、持仓份额和近一月收益率',
    '{"status":"READY","select":[{"pool_id":"pool_prod_name","agg":"NONE"},{"pool_id":"pool_holding_share","agg":"NONE"},{"pool_id":"pool_return_1m","agg":"NONE"}],"time_range":{"time_pool_id":"pool_trade_date","type":"LATEST"},"filters":{"logic":"AND","conditions":[]},"order_by":[],"limit":1000}'::JSONB,
    '跨估值表与业绩表查询，由公共水位线对齐到 2026-12-17',
    'ACTIVE'
)
ON CONFLICT (shot_id) DO UPDATE SET
    domain_id = EXCLUDED.domain_id,
    question = EXCLUDED.question,
    dsl_json = EXCLUDED.dsl_json,
    note = EXCLUDED.note,
    status = EXCLUDED.status,
    updated_at = now();
