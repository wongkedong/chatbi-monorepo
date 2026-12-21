# Phase 2A - Task 6：零代码扩域（合规限额专题）配置包与全栈黑盒 E2E 验收

> **前置依赖**：Task 5 已验收通过。本轮**只执行 Task 6**，完成后运行全量 E2E 验收并输出报告。

---

## 1. 开发目标
在不修改一行后端、AI 或前端代码的前提下，通过外部配置 API 动态灌入“合规限额监控”新实体专题并立即问数，完成 Phase 2A 全栈 12 项黑盒 E2E 验收。

## 2. 具体开发内容
1. **编写纯 JSON 配置包（`configs/domain_limit_bundle.json`）**：
   - 1 个业务域 `dom_limit`（含黑话提示：“超限指使用率>=100%，预警指使用率>=80%”）。
   - 2 个数据对象 `obj_limit_rule`、`obj_limit_usage`（绑定 RLS 规则 `rls_desk`，按 `desk_id` 隔离）。
   - 6+ 个基础字段池 + **1 个衍生公式池 `pool_limit_usage_rate`（限额使用率）**。
   - 映射关系、关联边、`meta_entity_config`（`idx_limit_rule`）及 2 条限额域 `meta_few_shot`。
2. **编写全栈黑盒验收测试（`tests/e2e/test_phase2a_e2e.py`，针对 `http://localhost:8080`）**：
   - **场景 1～4（Phase 1.5 回归）**：0-JOIN 降级、公共水位线对齐、产品域 RLS、SSE 流式契约。
   - **场景 5（精确实体值对齐）**：问“查一下Y产品目前的持仓份额” → 自动对齐 `Y001`，返回非空结果与对齐说明。
   - **场景 6（多候选消歧 + 免 LLM 重查）**：问“查一下稳健的持仓份额” → 返回 `disambiguate` → 点选 `Y001` 调 `/rerun-dsl` 极速出数。
   - **场景 7（`N:M` 先聚合防膨胀）**：同时查产品名称、持仓份额与申购流水金额 → 断言 `fanout_protected == True` 且持仓份额零翻倍。
   - **场景 8（半可加跨期保护）**：查近 5 个交易日权益类产品总持仓份额 → 断言按期末时点取值而非 5 日求和。
   - **场景 9（0 结果自诊断与一键修复）**：查周六 `2026-12-19` 持仓 → 返回 0 行及非交易日归因 → 拿 `patched_dsl` 调 `/rerun-dsl` 查出 `2026-12-18` 数据。
   - **场景 10（零代码动态接入合规限额专题）**：通过网关 `POST /api/v1/meta/*` 灌入 `domain_limit_bundle.json`，**不重启任何容器**，立即问“查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率” → 断言公式计算精确、返回预警及超限记录。
   - **场景 11（跨实体多维 RLS 隔离）**：以 `mgr_a`（`DESK_A`）和 `mgr_b`（`DESK_B`）查询限额使用率（含 `/rerun-dsl`）→ 断言按 `desk_id` 严格隔离，0 越权。
   - **场景 12（网络隔离复核）**：验证 `ai-service` 可通 `elasticsearch` 但依然无法解析或连接 `postgres`。
3. **更新 `README.md`**：补充 ES 启动内存要求、新专题零代码接入指南与 Phase 2A 验收命令。

## 3. 验收标准（DoD）
全栈 `docker compose up --build -d` 健康启动后，运行 `pytest tests/e2e/test_docker_e2e.py tests/e2e/test_phase2a_e2e.py -v`，全部用例 **100% 通过，零 Failure**。