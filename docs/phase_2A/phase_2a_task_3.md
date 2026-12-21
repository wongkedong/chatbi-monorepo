# Phase 2A - Task 3：`core-service` 核心路由与防膨胀/公式/半可加 SQL 编译器升级

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
将确定性 SQL 引擎升级为生产级精度：支持四层漏斗代价寻路、`N:M` 跨表先聚合再 Join 防数据膨胀、衍生公式池展开（防除零），以及半可加指标跨期时点自动保护。

## 2. 具体开发内容
1. **升级路由器（`app/services/sql_router.py`）**：
   - **公式依赖展开**：遇到 `pool_kind == 'FORMULA'` 的目标池，自动将其 `formula_deps` 加入待路由基础池集合。
   - **四层漏斗 + Steiner Tree 近似代价寻路**：
     - 硬过滤 → 口径锁校验 → 单表最小覆盖集直出（兼容公式依赖全在单表时走 0-JOIN）。
     - 多表模式按综合代价函数择优：`TotalCost = 100 * join_hops + 30 * primary_deviation_count + 1 * sum(layer_weight)`。
   - **防膨胀检测**：当存在 2 个及以上明细/多行事实对象（如估值表 + 申赎流水表，或涉及 `cardinality == 'N:M'` 边）参与关联且含聚合指标时，标记 `requires_pre_agg = True`，并计算各事实对象的局部 Group Keys（关联键 ∪ 本对象被选维度列）。
2. **升级编译器（`app/services/sql_compiler.py`）**：
   - **`N:M` 先聚合再 Join 防膨胀编译**：当 `requires_pre_agg == True` 时，为每个事实对象生成中间聚合 CTE（`agg_cte_<obj_id>`：先按局部 Group Keys 聚合成 `1:1` 唯一键粒度），外层再 `JOIN`，并置 `caliber_card.fanout_protected = True`。
   - **衍生公式池展开**：将 `formula_expr` 中的 `${pool_id}` 替换为对应 CTE 表达式，支持对公式结果进行 `HAVING` 过滤与排序，确保防除零安全。
   - **半可加指标（`SEMI_ADDITIVE_LAST`）自动保护**：当时间条件跨越多日（`RELATIVE`/`YTD`/`ABSOLUTE` 跨度 > 1 天）且输出 `select` 不含时间轴池时，对 `SEMI_ADDITIVE_LAST` 指标所属 CTE 自动注入期末时点过滤（取目标区间内最大可用交易日），杜绝跨日累加翻倍，并在 `caliber_card.semi_additive_notes` 中记录说明。

## 3. 验收标准（DoD）
运行 `pytest services/core-service/tests/test_phase2a_compiler.py`（真实在 `chatbi_warehouse` 执行校验数值）100% 通过：
1. **防膨胀精确校验**：同时查产品名称 + 持仓份额 + 累计申购金额（跨估值表与一天多笔申赎流水表），验证 SQL 含先聚合 CTE 且**持仓份额与单查估值表 100% 相等**。
2. **衍生公式精确校验**：编译执行 `SUM(${pool_used_exposure}) * 100.0 / NULLIF(SUM(${pool_limit_cap}), 0)`，验证先聚后除结果准确、分母为 0 不报错、支持 `HAVING >= 80`。
3. **半可加保护校验**：查“近 5 个交易日权益类产品总持仓份额”（不含日期列），验证按期末交易日取值而非 5 日求和。
4. **代价寻路校验**：构造 2 条可选路径，验证选择综合代价更低的方案。