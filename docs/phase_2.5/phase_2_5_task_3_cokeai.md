# Phase 2.5 - Task 3：`cokeweb` 前端配置适配与 `cokeai` 泛化校验

> **前置依赖**：Task 2 已验收通过。本轮**只执行 Task 3**，完成后运行类型检查、构建与单测并停止等待确认。

---

## 1. 开发目标
完善前端多数据源管理界面与口径胶囊对 ClickHouse 的友好展示，并验证 `cokeai` 在零硬编码的前提下能正确召回与解析新灌入的 ClickHouse 交易流水专题。

## 2. 具体开发内容
1. **`ChatbiPlatform/cokeweb` 前端适配**：
   - `src/views/MetaAdminView.vue`：
     - 多数据源新增/编辑表单中，当用户切换方言为 `clickhouse` 时，自动将默认端口填充为 `8123`（PG 为 `5432`，MySQL 为 `3306`），并在表单下方展示提示“使用 ClickHouse HTTP 接口端口（默认 8123），请配置只读账号”。
     - 数据源列表与数据对象列表中为 `clickhouse` 渲染醒目的方言标签徽章。
   - `src/components/CaliberCapsule.vue`：确认 `datasource_name` 与 `clickhouse` 方言徽章清晰展示。
2. **`ChatbiPlatform/cokeai` 泛化与 Mock 模式扩展**：
   - 检查 `recall_service.py` 与 `llm_service.py`，确保无任何硬编码数据源或特定业务域假设。
   - 在 `LLM_MODE=mock` 下，补充对动态灌入的交易流水字段池（如成交金额、手续费、净流入、交易员手机号、手续费率公式）的通用规则解析，支持单轮查询及多轮追问（如“剔除卖出方向”、“只看前 3 名”），便于无 GPU 环境下完整跑通 Task 4 E2E 验收。

## 3. 验收标准（DoD）
1. 在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build`，均 0 报错通过。
2. 运行 `pytest ChatbiPlatform/cokeai/tests/` 100% 通过，且确认 `ChatbiPlatform/cokeai/requirements.txt` 依然零数据库驱动依赖。