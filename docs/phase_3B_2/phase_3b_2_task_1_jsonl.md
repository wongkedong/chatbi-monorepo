# Phase 3B-2 - Task 1：ModelOps 元数据迁移、在线 Bad Case 校正与脱敏 JSONL 导出（`cokecatalog`）

> **前置依赖**：请先阅读 `docs/phase_3B_2/phase3b_2_00_SPEC_OVERVIEW.md` 并严格遵守第 0 节约束。本轮**只执行 Task 1**，完成后运行单元测试并停止等待确认。

---

## 1. 开发目标
完成 Phase 3B-2 元数据迁移与种子黄金集初始化，实现审计日志 Bad Case 的在线 DSL 干跑校验、一键沉淀至黄金集/Few-Shot，以及带 PII 清洗且与线上 Prompt 一致的微调 JSONL 导出能力。

## 2. 具体开发内容
1. **幂等迁移脚本（`ChatbiPlatform/cokecatalog/app/db/migrations/phase3b_2.sql`）**：
   - 集成至 `init_seed.py` 与 `docker-entrypoint.sh`（幂等运行），创建总纲 2.1 节定义的 4 张新表并扩展 `query_audit_log`。
   - 预置 2 条模型路由：`base-27b`（`prompt_mode='FULL'`, `traffic_weight=100`, `is_fallback=TRUE`, `is_enabled=TRUE`）与 `lora-finance-v1`（`prompt_mode='COMPACT_LORA'`, `traffic_weight=0`, `is_enabled=TRUE`）。
   - 预置 **8 条跨业务域种子黄金用例**（4 条 `TRAIN`、4 条 `EVAL`，涵盖产品持仓、合规限额公式、MySQL 信用风险、ClickHouse 交易流水与多轮追问）。
2. **ModelOps 模型定义（`ChatbiPlatform/cokecatalog/app/models/modelops.py`）**：
   - 定义标注校验、黄金集、评测报告、路由策略与 AB 指标 Pydantic 模型。
3. **标注与导出服务（`ChatbiPlatform/cokecatalog/app/services/annotation_service.py`）**：
   - `validate_dsl_dryrun(dsl_json, sample_user)`：执行 Pydantic 结构校验 → `sql_router` 寻路 → `sql_compiler` 转译，返回 `{valid, compiled_sql, dialect, datasource_id, error}`，绝不修改业务数仓。
   - `annotate_audit_log(audit_id, payload, admin_user)`：更新 `query_audit_log` 标注状态；勾选 `promote_to_golden` 时写入 `ai_golden_dataset`；勾选 `promote_to_few_shot` 时写入 `meta_few_shot` 并异步热刷新 `cokeai`。
   - `export_training_jsonl(domain_id, split, fmt, prompt_mode)`：
     - **PII 语料脱敏清洗**：替换 11 位手机号为 `[PHONE_REDACTED]`、18 位身份证号为 `[ID_REDACTED]`、邮箱为 `[EMAIL_REDACTED]`（同时清洗 `question` 与 `expected_dsl_json` 字面量）。
     - 调用 `cokeai` `/internal/v1/prompt/preview` 获取与线上一致的 `system_prompt` 和 `user_prompt`。
     - 支持 `openai`（ChatML `messages`）与 `sharegpt` 两种格式流式导出 `.jsonl`。
4. **路由挂载（`ChatbiPlatform/cokecatalog/app/api/modelops_routes.py`）**：
   - 暴露 `/audit/{audit_id}/validate-dsl`、`/audit/{audit_id}/annotate`、`/golden` CRUD 与 `/golden/export-jsonl`（全部挂载 `require_roles(["ADMIN"])`），并在 `app/main.py` 注册。

## 3. 验收标准（DoD）
编写并运行 `pytest ChatbiPlatform/cokecatalog/tests/test_phase3b_2_annotation.py` 100% 通过：
1. 非管理员调用 `/api/v1/modelops/*` 返回 `403`。
2. 合法修正 DSL 干跑返回编译 SQL；非法 `pool_id` 精确返回校验错误。
3. 一键沉淀至 `ai_golden_dataset` 与 `meta_few_shot` 均落库成功。
4. 含明文手机号 `13812345678` 与身份证号的样本导出 `openai` 与 `sharegpt` JSONL 后，逐行解析合法且**绝不含明文手机号或身份证号**。