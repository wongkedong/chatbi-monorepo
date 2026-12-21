-- ============================================================================
-- Phase 7A Task 1: 双层资产本体建模底座（幂等迁移）
--
-- 说明：
--   1. 新增业务实体、1:N 实体-物理对象绑定、实体关系白名单、标准字典
--      （字典 / 字典项 / 分源物理值覆盖）、主数据值源与企业别名表；
--   2. 为 meta_entity_object_binding 建立部分唯一索引，从数据库层根绝
--      同一实体在同一数据源下出现双 ANCHOR；
--   3. 扩展 meta_field_pool：新增 entity_id / dict_id（可空，向后兼容）；
--   4. 幂等初始化 6 个核心业务实体、现有产品域数据对象的合法 1:N 绑定、
--      3 套标准字典与常用机构别名；
--   5. 所有语句均可重复执行（IF NOT EXISTS / ON CONFLICT），不破坏既有数据。
-- ============================================================================

-- 1. 业务实体表 ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_entity (
    entity_id            VARCHAR(64) PRIMARY KEY,
    entity_name          VARCHAR(128) NOT NULL,
    entity_type          VARCHAR(24) NOT NULL DEFAULT 'MASTER'
        CHECK (entity_type IN ('MASTER', 'EVENT')),
    business_key_name    VARCHAR(64) NOT NULL,
    business_key_type    VARCHAR(24) NOT NULL DEFAULT 'STRING',
    display_field_name   VARCHAR(64),
    domain_id            VARCHAR(64),
    description          TEXT NOT NULL DEFAULT '',
    is_active            BOOLEAN NOT NULL DEFAULT TRUE,
    created_at           TIMESTAMP NOT NULL DEFAULT now(),
    updated_at           TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_meta_entity_domain
    ON meta_entity (domain_id);

-- 2. 1:N 实体-物理对象绑定表 --------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_entity_object_binding (
    binding_id        BIGSERIAL PRIMARY KEY,
    entity_id         VARCHAR(64) NOT NULL REFERENCES meta_entity (entity_id) ON DELETE CASCADE,
    object_id         VARCHAR(64) NOT NULL REFERENCES meta_data_object (obj_id) ON DELETE CASCADE,
    datasource_id     VARCHAR(64) NOT NULL,
    binding_role      VARCHAR(24) NOT NULL
        CHECK (binding_role IN ('ANCHOR', 'SNAPSHOT', 'WIDE_COPY')),
    business_key_col  VARCHAR(128) NOT NULL,
    grain_cols_json   JSONB NOT NULL DEFAULT '[]'::JSONB,
    created_at        TIMESTAMP NOT NULL DEFAULT now(),
    UNIQUE (entity_id, object_id)
);

CREATE INDEX IF NOT EXISTS idx_entity_binding_entity_ds
    ON meta_entity_object_binding (entity_id, datasource_id);

-- 同一实体在同一数据源下最多只能存在一个 ANCHOR（主属性表）
CREATE UNIQUE INDEX IF NOT EXISTS uq_entity_ds_anchor
    ON meta_entity_object_binding (entity_id, datasource_id)
    WHERE binding_role = 'ANCHOR';

-- 3. 业务实体关系白名单 -------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_entity_relation (
    relation_id        VARCHAR(64) PRIMARY KEY,
    source_entity_id   VARCHAR(64) NOT NULL REFERENCES meta_entity (entity_id) ON DELETE CASCADE,
    target_entity_id   VARCHAR(64) NOT NULL REFERENCES meta_entity (entity_id) ON DELETE CASCADE,
    cardinality        VARCHAR(16) NOT NULL
        CHECK (cardinality IN ('1:1', '1:N', 'N:1', 'N:M')),
    join_type          VARCHAR(16) NOT NULL DEFAULT 'LEFT'
        CHECK (join_type IN ('LEFT', 'INNER')),
    relation_label     VARCHAR(64) NOT NULL,
    trigger_keywords   TEXT[] NOT NULL DEFAULT '{}',
    join_keys_json     JSONB NOT NULL DEFAULT '[]'::JSONB,
    time_align_mode    VARCHAR(32) NOT NULL DEFAULT 'NONE',
    is_active          BOOLEAN NOT NULL DEFAULT TRUE,
    created_at         TIMESTAMP NOT NULL DEFAULT now(),
    updated_at         TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_entity_relation_source
    ON meta_entity_relation (source_entity_id);

CREATE INDEX IF NOT EXISTS idx_entity_relation_target
    ON meta_entity_relation (target_entity_id);

-- 4. 标准字典与分源物理值覆盖 -------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_dictionary (
    dict_id      VARCHAR(64) PRIMARY KEY,
    dict_name    VARCHAR(128) NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMP NOT NULL DEFAULT now(),
    updated_at   TIMESTAMP NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS meta_dictionary_item (
    item_id                 BIGSERIAL PRIMARY KEY,
    dict_id                 VARCHAR(64) NOT NULL REFERENCES meta_dictionary (dict_id) ON DELETE CASCADE,
    logical_code            VARCHAR(64) NOT NULL,
    display_label           VARCHAR(128) NOT NULL,
    synonyms                TEXT[] NOT NULL DEFAULT '{}',
    default_physical_value  VARCHAR(128) NOT NULL,
    created_at              TIMESTAMP NOT NULL DEFAULT now(),
    updated_at              TIMESTAMP NOT NULL DEFAULT now(),
    UNIQUE (dict_id, logical_code)
);

CREATE TABLE IF NOT EXISTS meta_dict_physical_override (
    override_id     BIGSERIAL PRIMARY KEY,
    item_id         BIGINT NOT NULL REFERENCES meta_dictionary_item (item_id) ON DELETE CASCADE,
    datasource_id   VARCHAR(64) NOT NULL,
    object_id       VARCHAR(64),
    physical_value  VARCHAR(128) NOT NULL,
    created_at      TIMESTAMP NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_dict_override_item_ds_obj
    ON meta_dict_physical_override (item_id, datasource_id, (COALESCE(object_id, '')));

-- 5. 主数据值索引源与企业别名 -------------------------------------------------
CREATE TABLE IF NOT EXISTS meta_master_value_source (
    source_id        VARCHAR(64) PRIMARY KEY,
    entity_id        VARCHAR(64) NOT NULL REFERENCES meta_entity (entity_id) ON DELETE CASCADE,
    object_id        VARCHAR(64) NOT NULL REFERENCES meta_data_object (obj_id) ON DELETE CASCADE,
    value_col        VARCHAR(128) NOT NULL,
    role_pool_ids    TEXT[] NOT NULL DEFAULT '{}',
    last_synced_at   TIMESTAMP,
    created_at       TIMESTAMP NOT NULL DEFAULT now(),
    updated_at       TIMESTAMP NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS meta_master_alias (
    alias_id         BIGSERIAL PRIMARY KEY,
    entity_id        VARCHAR(64) NOT NULL REFERENCES meta_entity (entity_id) ON DELETE CASCADE,
    alias_text       VARCHAR(128) NOT NULL,
    canonical_value  VARCHAR(256) NOT NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT now(),
    UNIQUE (entity_id, alias_text)
);

CREATE INDEX IF NOT EXISTS idx_master_alias_entity
    ON meta_master_alias (entity_id);

-- 6. 扩展 meta_field_pool：归属业务实体与绑定标准字典（可空，向后兼容） --------
ALTER TABLE meta_field_pool
    ADD COLUMN IF NOT EXISTS entity_id VARCHAR(64),
    ADD COLUMN IF NOT EXISTS dict_id VARCHAR(64);

-- 7. 存量平滑种子初始化：核心业务实体 -----------------------------------------
INSERT INTO meta_entity (
    entity_id, entity_name, entity_type, business_key_name, business_key_type,
    display_field_name, domain_id, description, is_active
) VALUES
    ('ent_product', '资管产品', 'MASTER', '产品代码', 'STRING', '产品名称',
     'dom_product', '资管产品主数据实体，业务键为产品代码（如 Y001）', TRUE),
    ('ent_manager', '基金经理', 'MASTER', '基金经理编码', 'STRING', '基金经理',
     'dom_product', '基金经理主数据实体，业务键为基金经理编码（如 MGR_A）', TRUE),
    ('ent_limit', '合规限额', 'MASTER', '限额编号', 'STRING', '限额名称',
     NULL, '合规限额规则实体，业务键为限额编号（如 LIM_A001）', TRUE),
    ('ent_org', '机构主体', 'MASTER', '机构名称', 'STRING', '机构名称',
     NULL, '机构主体/公司实体，覆盖托管行、发行人、托管人等角色', TRUE),
    ('ent_security', '证券标的', 'MASTER', '证券代码', 'STRING', '证券简称',
     NULL, '证券标的主数据实体，业务键为证券代码', TRUE),
    ('ent_trade_exec', '逐笔成交', 'EVENT', '成交编号', 'STRING', '证券代码',
     NULL, '逐笔成交事件实体，粒度裂变至单笔成交（exec_id），禁止塞入主实体', TRUE)
ON CONFLICT (entity_id) DO UPDATE SET
    entity_name = EXCLUDED.entity_name,
    entity_type = EXCLUDED.entity_type,
    business_key_name = EXCLUDED.business_key_name,
    business_key_type = EXCLUDED.business_key_type,
    display_field_name = EXCLUDED.display_field_name,
    domain_id = EXCLUDED.domain_id,
    description = EXCLUDED.description,
    is_active = EXCLUDED.is_active,
    updated_at = now();

-- 8. 存量平滑种子初始化：现有数据对象的 1:N 合法绑定 ---------------------------
-- 仅针对已存在的物理数据对象写入，按对象实际 datasource_id 分桶隔离
INSERT INTO meta_entity_object_binding (
    entity_id, object_id, datasource_id, binding_role,
    business_key_col, grain_cols_json
)
SELECT
    'ent_product',
    o.obj_id,
    o.datasource_id,
    v.binding_role,
    'prod_code',
    v.grain_cols::JSONB
FROM meta_data_object o
JOIN (
    VALUES
        ('obj_prod_master', 'ANCHOR', '[]'),
        ('obj_prod_valuation', 'SNAPSHOT', '["trade_date"]'),
        ('obj_prod_perf', 'SNAPSHOT', '["trade_date"]')
) AS v(obj_id, binding_role, grain_cols) ON v.obj_id = o.obj_id
WHERE o.status <> 'DELETED'
ON CONFLICT (entity_id, object_id) DO NOTHING;

-- 9. 存量平滑种子初始化：3 套标准字典 ------------------------------------------
INSERT INTO meta_dictionary (dict_id, dict_name, description) VALUES
    ('dict_trade_side', '交易方向', '买卖方向标准字典，含业务同义词（做多/买进/做空/抛出）'),
    ('dict_prod_type', '产品类型', '资管产品分类标准字典：权益/固收/混合/货币'),
    ('dict_risk_level', '风险等级', '产品风险评级标准字典：R1–R5')
ON CONFLICT (dict_id) DO UPDATE SET
    dict_name = EXCLUDED.dict_name,
    description = EXCLUDED.description,
    updated_at = now();

INSERT INTO meta_dictionary_item (
    dict_id, logical_code, display_label, synonyms, default_physical_value
) VALUES
    ('dict_trade_side', 'BUY', '买入',
     ARRAY['买进', '做多', '建仓']::TEXT[], 'BUY'),
    ('dict_trade_side', 'SELL', '卖出',
     ARRAY['做空', '抛出', '平仓']::TEXT[], 'SELL'),
    ('dict_prod_type', 'EQUITY', '权益',
     ARRAY['权益类', '股票型', '股票']::TEXT[], '01'),
    ('dict_prod_type', 'FIXED_INCOME', '固收',
     ARRAY['固收类', '债券型', '债券']::TEXT[], '02'),
    ('dict_prod_type', 'MIXED', '混合',
     ARRAY['混合类', '偏股混合']::TEXT[], '03'),
    ('dict_prod_type', 'MONEY', '货币',
     ARRAY['货币类', '货币市场', '现金管理']::TEXT[], '04'),
    ('dict_risk_level', 'R1', '低风险',
     ARRAY['保守型', '谨慎型']::TEXT[], 'R1'),
    ('dict_risk_level', 'R2', '中低风险',
     ARRAY['稳健型', '较低风险']::TEXT[], 'R2'),
    ('dict_risk_level', 'R3', '中风险',
     ARRAY['平衡型']::TEXT[], 'R3'),
    ('dict_risk_level', 'R4', '中高风险',
     ARRAY['成长型', '较高风险']::TEXT[], 'R4'),
    ('dict_risk_level', 'R5', '高风险',
     ARRAY['激进型']::TEXT[], 'R5')
ON CONFLICT (dict_id, logical_code) DO UPDATE SET
    display_label = EXCLUDED.display_label,
    synonyms = EXCLUDED.synonyms,
    default_physical_value = EXCLUDED.default_physical_value,
    updated_at = now();

-- 10. 存量平滑种子初始化：常用机构别名 ----------------------------------------
INSERT INTO meta_master_alias (entity_id, alias_text, canonical_value) VALUES
    ('ent_org', '招行', '招商银行股份有限公司'),
    ('ent_org', '中金', '中国国际金融股份有限公司'),
    ('ent_org', '工行', '中国工商银行股份有限公司'),
    ('ent_org', '建行', '中国建设银行股份有限公司')
ON CONFLICT (entity_id, alias_text) DO UPDATE SET
    canonical_value = EXCLUDED.canonical_value;
