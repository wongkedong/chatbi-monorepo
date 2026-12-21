# Task 2：确定性 SQL 选优路由器与 CTE 物理编译器（核心引擎）

> **前置依赖**：Task 1 已验收通过。本轮**只执行 Task 2**，完成后运行单元测试并展示结果，等待确认。

---

## 1. 开发目标
实现本平台最核心的确定性引擎：接收标准 JSON DSL 与当前用户身份，动态读取元数据库，完成**单表降级/多表寻路 → 公共水位线时间翻译 → RLS 强注入 → CTE 物理 SQL 编译 → 白盒口径胶囊生成**。

## 2. 具体开发内容

### 2.1 标准 DSL 模型（`app/models/dsl.py`）
- 使用 Pydantic v2 定义 `SelectItem`, `TimeRange`, `FilterCondition`, `FilterGroup`, `OrderByItem`, `QueryDSL`。
- 严格校验 `00_SPEC_OVERVIEW.md` 第 3.4 节定义的全部枚举与类型。

### 2.2 选优路由器（`app/services/sql_router.py`）
实现 `route_query(dsl: QueryDSL) -> RoutePlan`：
1. 提取本次查询涉及的全部 `pool_id` 集合 $P$（覆盖 `select`、`filters`、`order_by`、`time_range`）。
2. **硬过滤**：仅保留 `status='ACTIVE'` 的数据对象。
3. **单表最小覆盖集检测（0-JOIN 优解）**：
   - 查找同时覆盖所有 $p \in P$ 的单个数据对象。
   - 校验口径锁：对于 $P$ 中所有 `lock_level == 'HARD'` 的池子，其主映射对象必须等于该单表对象。
   - 若命中，按 `layer_weight` 升序选最优单表，并在 `RoutePlan` 中标记 `is_downgraded=True` 及降级说明。
4. **多表主映射 + BFS 拓扑寻路**：
   - 取每个 $p \in P$ 的主映射对象去重得到目标对象集。
   - 在 `meta_join_edge` 构成的图中用 BFS 查找最短连通路径（支持无向遍历并自动对齐左右表顺序）。
   - 若无法连通或遇到未支持的 `N:M` 关联，抛出清晰的 `RoutingError`。

### 2.3 确定性 CTE SQL 编译器（`app/services/sql_compiler.py`）
实现 `compile_sql(dsl: QueryDSL, route_plan: RoutePlan, user_id: str) -> CompileResult`：
1. **CTE 分层包装**：每个涉及的数据对象封装为 `cte_<object_id> AS (SELECT * FROM (<sql_template>) _raw WHERE 1=1 ...)`。
2. **RLS 行级权限强注入**：根据 `user_id`（`mgr_a` → `('MGR_A')`，`mgr_b` → `('MGR_B')`，`admin` → 无限制），对配置了 `rls_policy_key` 的对象，**强制向其 CTE 内部拼接权限过滤谓词**。
3. **公共水位线与时间下推**：
   - `LATEST`：计算本次所有含时间轴对象的 `MIN(latest_biz_date)` 作为公共就绪交易日，下推至对应 CTE。
   - `RELATIVE`：结合 `dim_trade_calendar` 计算近 N 个交易日/天/月区间。
   - `YTD` / `ABSOLUTE`：翻译为精确日期区间下推。
4. **枚举翻译与防注入**：将 `filters` 中的低基数业务名（如 `"权益类"`）自动翻译为物理码（`'01'`）；对所有字符串值做安全转义。
5. **自动推导 `GROUP BY` 与 `WHERE`/`HAVING` 分离**：存在聚合函数时，自动将所有 `agg == 'NONE'` 的 select 字段归入 `GROUP BY`；`filters` 中 `agg != 'NONE'` 的条件自动编入 `HAVING`。
6. **防爆闸门**：默认追加 `LIMIT 1000`；大表未命中时间条件时自动兜底最新交易日并在口径胶囊中注明。
7. **白盒口径胶囊（`caliber_card`）**：确定性组装 `sources`（来源对象名）、`is_downgraded`、`effective_date`（落地日期）、`applied_filters`、`rls_scope`（当前数据权限范围）。

## 3. 验收标准（DoD）
编写并运行 `pytest tests/test_sql_engine.py`，**必须将编译出的 SQL 真实发往 `warehouse.db` 执行并校验结果**，至少通过以下 8 个用例：
1. **单表降级 0-JOIN**：查产品代码 + 持仓份额，验证 SQL 不含 `JOIN` 且 `is_downgraded=True`。
2. **跨表 JOIN**：查产品名称 + 持仓份额，验证触发 `obj_prod_master` JOIN `obj_prod_valuation`。
3. **公共水位线对齐**：同时查估值 + 业绩的 `LATEST`，验证自动对齐到 `2026-12-17` 且返回结果非空。
4. **低基数枚举翻译**：筛选 `"权益类"` 自动编译为 `'01'` 并查出正确产品。
5. **聚合 + 自动 GROUP BY + HAVING + ORDER BY + LIMIT**：验证语法与结果完全正确。
6. **RLS 行级权限隔离**：同一 DSL 分别以 `admin`、`mgr_a`、`mgr_b` 编译执行，返回产品归属严格隔离（6 / 4 / 2）。
7. **相对时间翻译**：近 5 个交易日（跳过周末），验证日期区间正确。
8. **多算子支持**：验证 `LIKE`、`BETWEEN`、`IN` 编译与执行正确。