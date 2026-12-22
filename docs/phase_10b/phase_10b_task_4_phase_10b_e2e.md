# Phase 10B - Task 4：Phase 10B 全栈黑盒 E2E 验收与历史基准回归

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行全栈 E2E 验收与基准回归并输出报告。

## 1. 开发目标

通过全栈黑盒 E2E 验证泛化主题分组召回、业务口径规则注入、智能 0-JOIN 与主表锚定切换以及噪声列隔离全链路跑通，并复核 Phase 10A、Phase 9、Phase 7B 与 Phase 4/8 基准集零退化。

## 2. 具体开发内容

1. **编写全栈黑盒验收测试（`tests/e2e/test_phase10b_e2e.py`，针对 `http://localhost:8080`）**：

   * **场景 1（泛化主题问句触发字段分组召回）**：调用调试召回与问数接口提问“查一下产品的风险情况”，断言命中 `grp_prod_risk` 分组并自动带出风控指标，且过滤掉全部 `is_join_only` 外键噪声列。

   * **场景 2（命名筛选与默认口径规则生效）**：提问“查一下存续产品的持仓份额”，断言触发 `rule_active_prod` 与 `rule_latest_trade_date`，《取数说明书》准确透出 `triggered_rules` 且生成 SQL 正确包含对应过滤条件。

   * **场景 3（智能 0-JOIN 单表直查）**：管理员查询“按产品代码看最新持仓份额前 5”，断言 `join_strategy == "SMART_0_JOIN"` 且最终物理 SQL 不含冗余 `JOIN` 主表。

   * **场景 4（主表属性 / RLS 强制回退 Anchor JOIN）**：同一问句增加“产品名称”，或切换 `mgr_a` 用户触发主表 RLS 隔离，断言自动切换为 `ANCHOR_JOIN`，物理 SQL 严格关联主表且无任何越权。

   * **场景 5（双引擎一致性与安全红线）**：分别在 `engine_mode=DSL` 与 `engine_mode=S2SQL` 下验证上述规则与智能 0-JOIN 行为一致；确认 `cokeai` 依然零 DB/Redis 直连。

2. **更新根目录 `README.md`**：补充 Phase 10B “干净四件套”分组召回、业务口径规则注入与智能 0-JOIN 编译特性说明及验收命令。

## 3. 验收标准（DoD）

1. 全栈 `docker compose up --build -d` 健康启动后，运行：
   `pytest tests/e2e/test_phase10b_e2e.py tests/e2e/test_phase10a_e2e.py tests/e2e/test_phase9_e2e.py -v`
   **100% 通过，零 Failure**。

2. 复跑 `python tests/phase8_ab/run_ab_benchmark.py`（或 Phase 4 精度回归），确认准确率不低于 Phase 10 前基线且安全红线（RLS 越权 / `N:M` 膨胀 / 跨库非法 SQL）严格为 **0**。