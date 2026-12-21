# Phase 2.5 - Task 4：零代码 CK 专题配置包与全栈 E2E 验收

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行全量 E2E 验收并输出报告。

---

## 1. 开发目标
在不修改一行后端、AI 或前端代码的前提下，通过网关 API 动态灌入 ClickHouse“高频交易成交与资金流水”专题并立即问数，完成 Phase 2.5 全栈 8 项黑盒 E2E 验收与 Phase 2B 回归。

## 2. 具体开发内容
1. **编写零代码配置包（`configs/datasource_ck_trade_bundle.json`）**：
   - 注册数据源 `ds_ck_trade`（指向 `clickhouse-trade:8123`，`dialect="clickhouse"`，`username="ck_ro"`）。
   - 注册业务域 `dom_trade_flow`（高频交易与资金流水，含领域 `prompt_hints`）。
   - 注册 2 个绑定 `ds_ck_trade` 与复用 `rls_desk`（按 `desk_id` 隔离）的数据对象：`obj_trade_execution` 与 `obj_trade_flow_daily`。
   - 注册基础字段池（含 `pool_trader_phone` 配置 `masking_rule="PHONE"`、`unmask_roles=["ADMIN", "COMPLIANCE_OFFICER"]`）+ **1 个衍生公式池 `pool_fee_rate`（手续费率 = `ROUND(SUM(${pool_fee_amount}) * 10000.0 / NULLIF(SUM(${pool_trade_amount}), 0), 2)`，单位 bps）**。
   - 注册映射关系、关联边与 2 条交易域 `meta_few_shot`。
2. **编写全栈黑盒验收测试（`tests/e2e/test_phase2_5_ck_e2e.py`，针对 `http://localhost:8080`）**：
   - **场景 1（零代码注册与连通性测试）**：`admin` 通过网关 API 灌入 `datasource_ck_trade_bundle.json`，调用 `POST /api/v1/meta/datasources/ds_ck_trade/test` 返回成功，**不重启任何容器**。
   - **场景 2（CK 自然语言出数与衍生公式防除零）**：立即提问“查目前各产品的总成交金额、手续费和手续费率”，断言经 `sqlglot` 转译为 ClickHouse 执行成功、公式计算精确且无 `NaN/Inf` 报错，口径胶囊展示 `ClickHouse` 方言。
   - **场景 3（多轮追问继承）**：在场景 2 会话中追问“只看买入方向且排前 2 名”，断言 `intent_type == 'MODIFY_PREVIOUS'` 且结果正确。
   - **场景 4（RLS 按交易台隔离）**：`mgr_a`（`DESK_A`）与 `mgr_b`（`DESK_B`）分别查交易成交，断言数据严格隔离、无交集。
   - **场景 5（敏感列脱敏前置）**：`mgr_a` 查交易员手机号，断言表格已脱敏且 **NLG 解读中绝不含明文手机号**；`compliance_01` 查询返回明文。
   - **场景 6（CK ↔ PG 跨物理库 JOIN 拦截）**：同时提问 PG 产品主数据字段与 CK 交易流水字段，断言返回清晰跨库拦截错误。
   - **场景 7（Redis 缓存与 Prometheus 指标）**：重复查询命中 `cache_hit == True`；`/metrics` 中 `chatbi_query_total` 记录到 `dialect="clickhouse"` 标签。
   - **场景 8（网络隔离复核）**：验证 `cokeai` 容器无法解析或连接 `clickhouse-trade`。
3. **更新 `README.md`**：补充 ClickHouse（HTTP 8123）数据源配置说明、`configs/datasource_ck_trade_bundle.json` 导入方法与 Phase 2.5 验收命令。

## 3. 验收标准（DoD）
全栈 `docker compose up --build -d` 全部容器（含 `clickhouse-trade`）进入 `healthy` 状态后，运行 `pytest tests/e2e/test_phase2_5_ck_e2e.py tests/e2e/test_phase2b_e2e.py -v`，**100% 通过，零 Failure**。