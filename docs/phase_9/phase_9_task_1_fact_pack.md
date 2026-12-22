# Phase 9 - Task 1：截断探测、伴随全局聚合与 `Fact Pack` 统计器（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_9/phase9_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
在 `ChatbiPlatform/cokecatalog` 中实现 `LIMIT (max_rows + 1)` 精准截断探测、兼容 DSL 与 S2SQL 的同源 CTE 伴随全局聚合 SQL 引擎（含 3.5s 短超时降级），以及严格遵守语义可加性红线与强制注入 RLS 声明的 `Fact Pack` 确定性统计器。

## 2. 具体开发内容
1. **模型定义（`ChatbiPlatform/cokecatalog/app/models/summary.py`）**：
   - 定义 `FactPack`、`MetricProfile`、`CompanionAggResult`、`SummaryStreamEvent` Pydantic 模型。
2. **截断探测与伴随全局聚合服务（`ChatbiPlatform/cokecatalog/app/services/companion_agg_service.py`）**：
   - **截断探测**：改造只读查询执行逻辑，将主查询外层 `LIMIT N` 自动改写为 `LIMIT (N + 1)`；若返回 `N + 1` 行，标记 `is_truncated = True` 并截断保留前 `N` 行给前端渲染。
   - **同源 CTE 伴随全局聚合**：
     - 当 `is_truncated == True` 时，用 `sqlglot` 剥离主查询最外层 `LIMIT` 与 `ORDER BY`，作为内层 `WITH __coke_full_scope AS (...)`（天然完整继承主查询已注入的 RLS 过滤条件、`N:M` 防膨胀与公共水位线对齐）。
     - 外层按字段语义可加性动态拼装单条轻量聚合 SQL：
       - `COUNT(*) AS __total_rows`
       - `ADDITIVE` 列：`SUM / AVG / MIN / MAX`
       - `SEMI_ADDITIVE` 列：仅当单日截面（`COUNT(DISTINCT trade_date) == 1` 或已锁定单日过滤）时计算 `SUM`，否则仅算 `MIN / MAX`
       - `RATIO / FORMULA` 列：严禁 `SUM` 或简单算术平均，仅计算 `MIN / MAX` 与正负/超限计数
     - **短超时降级守卫**：以独立短超时（默认 `3.5s`，可配置）发往只读连接池；超时或异常时安全捕获并降级返回 `aggregation_scope = "SAMPLE_TOP_N"`，不阻断主流程。
3. **确定性 `Fact Pack` 统计器（`ChatbiPlatform/cokecatalog/app/services/result_profiler.py`）**：
   - 接收**已完成 `masking_service` 脱敏与 `dict_translator` 中文回译**的结果集、列元数据、伴随聚合结果（若有）及当前用户 RLS 规则上下文。
   - 计算精确统计摘要并将所有数值预格式化为业务可读显示串（自动处理亿/万/千分位/百分比，如 `"1.23亿元（精确值 123,456,789.45元）"`），同时汇总全部合法数字字符串写入 `valid_number_pool` 供 Task 3 核验。
   - **强制生成 `rls_scope_text`**：若命中行级隔离，明确输出范围（如 `"当前数据仅包含您的权限范围（管辖基金经理：张伟）"`）；无行级限制则输出 `"当前为全量授权口径（受本次筛选条件约束）"`。
   - 提供触发判定辅助函数 `should_auto_summarize(rows, columns_meta, is_truncated) -> bool`：0 行或 1 行单纯标量指标返回 `False`，其余复杂/多行/对比/截断结果返回 `True`。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase9_profiler_companion.py` 100% 通过：
1. 在真实 PG/CK 测试库上验证：当结果超过 `max_rows` 时，`is_truncated == True` 且伴随全局聚合返回真实全量 `total_rows` 与精确 `SUM`。
2. 伴随聚合模拟超过 `3.5s` 超时时，优雅降级为 `SAMPLE_TOP_N` 且不报错。
3. 跨多日快照的 `SEMI_ADDITIVE` 列（如 `持仓份额`）与 `RATIO` 列（如 `收益率`）在 `Fact Pack` 中绝不产出错误的 `sum_display`。
4. `mgr_a` 用户触发的伴随全局聚合 100% 继承 `manager_id = 'MGR_A'` RLS 隔离，且 `Fact Pack` 强制包含准确的 `rls_scope_text`。