# Phase 1.5 - Task 6：全容器化端到端黑盒验收与文档

> **前置依赖**：Task 5 已验收通过且全栈容器健康运行。本轮**只执行 Task 6**，完成后运行全量验收测试并输出报告。

---

## 1. 开发目标
针对统一入口网关 `http://localhost:8080` 编写黑盒端到端自动化验收测试，验证全链路零退化、SSE 实时流式透传、跨服务热同步与网络隔离。

## 2. 具体开发内容
1. **端到端黑盒验收测试（`tests/e2e/test_docker_e2e.py`）**：
   直接请求 `http://localhost:8080`，覆盖 **11 项验收场景**：
   - **场景 1～8**：MVP 8 大黄金场景全量回归（单表 0-JOIN 降级、跨表+枚举+排序、公共水位线对齐 `2026-12-17`、RLS 隔离、`mgr_b` Prompt 注入越权防御、模糊反问、超范围拒答、点赞反馈落库）。
   - **场景 9（SSE 流式契约验证）**：请求 `POST /api/v1/query/ask/stream`，断言依次收到 `stage` → `result` → 至少 2 个 `summary_delta` → `done`。
   - **场景 10（跨服务热同步验证）**：通过网关新增字段池同义词，不重启容器，立刻用新同义词提问并验证命中。
   - **场景 11（网络隔离验证）**：确认 `ai-service` 容器内无任何数据库连接环境变量，且无法解析 `postgres` 主机名。
2. **更新根目录 `README.md`**：
   - 一键 Docker 启动与验收命令。
   - 前后端独立本地开发联调步骤。
   - 通过 `.env` 将 `ai-service` 从 Mock 模式切换至私有化 **27B vLLM 服务** 的配置指南（含 `guided_json` 说明）。

## 3. 验收标准（DoD）
在 `docker compose up -d` 运行状态下执行 `pytest tests/e2e/test_docker_e2e.py -v`，11 项用例 **100% 通过，0 Failure**。