-- ============================================================================
-- Phase 5B Task 1: chatbi_meta 数据对象关系结构化扩展（幂等迁移）
--
-- 说明：
--   1. 扩展 meta_join_edge（数据对象关联关系表）：relation_label /
--      time_align_mode / route_priority / join_type；
--   2. 内置 3 条种子关系保持历史 INNER JOIN 语义，并幂等回填清晰的
--      relation_label 示例值（仅填充空值，不覆盖用户配置）；
--   3. 提供兼容契约命名的视图 meta_object_relation；
--   4. 所有语句均可重复执行（IF NOT EXISTS / CREATE OR REPLACE），不破坏既有数据。
-- ============================================================================

-- 1. 扩展关联关系表结构化属性 ------------------------------------------------
ALTER TABLE meta_join_edge
    ADD COLUMN IF NOT EXISTS relation_label VARCHAR(64) NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS time_align_mode VARCHAR(32) NOT NULL DEFAULT 'NONE'
        CHECK (time_align_mode IN ('NONE', 'COMMON_WATERMARK')),
    ADD COLUMN IF NOT EXISTS route_priority VARCHAR(16) NOT NULL DEFAULT 'NORMAL'
        CHECK (route_priority IN ('NORMAL', 'PREFERRED')),
    ADD COLUMN IF NOT EXISTS join_type VARCHAR(16) NOT NULL DEFAULT 'LEFT'
        CHECK (join_type IN ('LEFT', 'INNER'));

-- 2. 内置种子关系保持历史 INNER JOIN 语义（仅首次迁移时回填） -----------------
UPDATE meta_join_edge
SET join_type = 'INNER'
WHERE join_type = 'LEFT'
  AND relation_label = ''
  AND (
      (left_obj_id = 'obj_prod_master' AND right_obj_id = 'obj_prod_valuation')
      OR (left_obj_id = 'obj_prod_master' AND right_obj_id = 'obj_prod_perf')
      OR (left_obj_id = 'obj_prod_valuation' AND right_obj_id = 'obj_prod_perf')
  );

-- 3. 内置种子关系幂等回填示例标签（仅填充空值） ------------------------------
UPDATE meta_join_edge
SET relation_label = '产品每日估值归属'
WHERE relation_label = ''
  AND left_obj_id = 'obj_prod_master'
  AND right_obj_id = 'obj_prod_valuation';

UPDATE meta_join_edge
SET relation_label = '产品每日业绩归属'
WHERE relation_label = ''
  AND left_obj_id = 'obj_prod_master'
  AND right_obj_id = 'obj_prod_perf';

UPDATE meta_join_edge
SET relation_label = '同日估值业绩对照'
WHERE relation_label = ''
  AND left_obj_id = 'obj_prod_valuation'
  AND right_obj_id = 'obj_prod_perf';

-- 4. 兼容契约命名：meta_object_relation 视图 ---------------------------------
CREATE OR REPLACE VIEW meta_object_relation AS
SELECT * FROM meta_join_edge;
