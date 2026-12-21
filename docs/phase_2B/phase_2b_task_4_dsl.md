# Phase 2B - Task 4：多轮对话状态机（Redis）与 `cokeai` 增量 DSL 修改

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行测试并停止等待确认。

---

## 1. 开发目标
基于 Redis 实现支持历史回溯与上下文重置的多轮 DSL 状态机及热点结果缓存，并升级 `cokeai` 支持多轮意图识别与增量 DSL 修改（保持 `cokeai` 无状态、零 Redis 直连）。

## 2. 具体开发内容
1. **Redis 会话状态机与缓存（`ChatbiPlatform/cokecatalog/app/db/redis_client.py` & `app/services/session_service.py`）**：
   - 24 小时滑动 TTL 管理用户会话列表、当前激活 `active_dsl_json` 与完整轮次历史 `turns`。
   - 实现 `create_session`、`list_sessions`、`get_active_context`、`append_turn`、`reset_context`、`rollback_to_turn(turn_index)`，**严格校验 `session_id` 归属当前登录用户**。
   - **热点结果缓存**：按 `hash(user_id + role_scope + normalized_dsl_json)` 缓存确定性结果（TTL 60s，元数据变更时清缓存），命中标记 `cache_hit = True`。
2. **`cokeai` 增量修改升级（`ChatbiPlatform/cokeai/app/services/llm_service.py` & `app/api/internal_routes.py`）**：
   - `/internal/v1/semantic/parse-dsl` 支持接收 `previous_dsl`、`previous_question`，输出 `intent_type`（`NEW_QUERY` | `MODIFY_PREVIOUS` | `RESET_CONTEXT`）与 `change_notes`。
   - **异常回退**：若 `MODIFY_PREVIOUS` 产出非法 DSL，自动回退重试单轮 `NEW_QUERY`。
   - 扩展 `LLM_MODE=mock` 支持连续追问（加筛选、剔除某类、改 TopN、追加列、换时间、切新话题）及 MySQL 信用风险域问句。
3. **路由与编排串联（`ChatbiPlatform/cokecatalog/app/`）**：
   - 升级 `app/services/ai_client.py` 透传多轮上下文参数。
   - 新增 `app/api/session_routes.py` 暴露 `/api/v1/sessions/*` 接口并挂载至 `app/main.py`。
   - `app/services/query_orchestrator.py` 串联多轮读写，并确保 `/rerun-dsl` 的微调结果同步写回当前会话的 `active_dsl`。

## 3. 验收标准（DoD）
运行 `pytest ChatbiPlatform/cokeai/tests/test_phase2b_multiturn.py ChatbiPlatform/cokecatalog/tests/test_phase2b_session.py` 100% 通过：
1. 连续 4 轮追问（初始 → 剔除固收 → 只看前 2 → 追加近一月收益率），第 4 轮完整保留全部前序条件。
2. `rollback/{turn_index}` 后追问从指定轮次正确分叉；`reset` 后开启 `NEW_QUERY`。
3. 重复问数命中缓存（`cache_hit == True`），且 `mgr_a` 与 `mgr_b` 绝不串缓存。