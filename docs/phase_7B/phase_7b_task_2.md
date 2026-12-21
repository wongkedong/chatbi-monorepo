# Phase 7B - Task 2：逻辑实体图校验与严格单库 1:N 下降路由器（`cokecatalog`）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
将 `cokecatalog` 的 `sql_router.py` 升级为“逻辑实体图白名单校验 + 严格单数据源分桶 + 1:N 锚点确定性下降”双层路由器，彻底杜绝无关系实体的幻觉 JOIN、跨物理库非法查询与 1:N 多表挂载歧义。

## 2. 具体开发内容
1. **新增业务拦截异常（`ChatbiPlatform/cokecatalog/app/services/sql_router.py`）**：
   - 定义 `UnrelatedEntitiesError(entities, message)` 与 `CrossDatasourceNotSupportedError(datasources, message)`。
2. **双层下降路由算法（升级 `sql_router.py`）**：
   - **Step 1：逻辑实体图白名单校验**：
     - 根据 DSL 引用的全部 `pool_id` 反查归属 `entity_id` 集合（若某旧字段池未绑定 `entity_id`，平滑回退原有对象路由以保证 100% 向后兼容）。
     - 当涉及多个业务实体时，在 `meta_entity_relation` 构建的无向/有向图上计算最小连通子图：若存在孤立无连通路径的实体，立即抛出 `UnrelatedEntitiesError` 返回清晰业务人话说明，**严禁强行拼 JOIN**；若连通，记录 `entity_paths` 供 `caliber_card` 白盒展示。
   - **Step 2：严格单物理数据源分桶过滤**：
     - 过滤所有 `health_status == 'BROKEN'` 的物理对象。
     - 按 `datasource_id` 分桶检查：寻找能完整覆盖本次查询全部所需字段的**单一物理数据源**。
     - 若没有任何单一数据源能覆盖全部字段，立即抛出 `CrossDatasourceNotSupportedError`（明确提示“所选指标分属多个物理数据源，当前仅支持同库查询，如需合并分析请在数据映射层补充同源维度映射”）。
   - **Step 3：1:N 锚点确定性下降**：
     - **0-JOIN 宽表优先**：若该数据源内某单张物理对象已覆盖全部所需字段，直接选该单表免关联。
     - **同实体多对象星型对齐**：同一实体下命中的 `SNAPSHOT` 对象按 `business_key_col` 与 `ANCHOR` 主表构成 `N:1` 星型关联；同实体两张日度 `SNAPSHOT` 对象按 `business_key_col + 交易日` 走 `1:1` 公共水位线对齐。
     - **跨实体锚点降级**：按 `meta_entity_relation` 的逻辑关联键落为物理列；若同实体下多个对象可作为连接点，优先选用本次已被字段引用的对象，其次回落到 `ANCHOR` 主表；若仍存在等权多路径歧义，抛出明确配置告警提示运维指定优先路径，绝不随机盲选。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase7b_entity_lowering.py` 100% 通过：
1. 同实体多快照查询（`dwd_prod_info` Anchor + `dws_prod_val_daily` + `dws_prod_perf_daily`）确定性生成星型 + 水位对齐物理计划，零 `N:M` 膨胀。
2. 跨实体同库查询（`资管产品` → `申赎流水`）精准命中实体关系白名单并正确输出 `entity_paths`。
3. 合并查询无关系的两个实体精确抛出 `UnrelatedEntitiesError`。
4. 合并查询仅存于 PG 的字段与仅存于 CK 的字段精确抛出 `CrossDatasourceNotSupportedError`。