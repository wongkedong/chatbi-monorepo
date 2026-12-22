# Phase 9 - Task 4：`cokeweb` 异步流式解读卡片与 Phase 9 全栈 E2E 验收

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行前端构建与全栈 E2E 验收并输出报告。

## 1. 开发目标

在 `ChatbiPlatform/cokeweb` 中交付极简浅色风格的异步流式「AI 数据解读」卡片（内置不可篡改的 RLS 口径声明条、统计范围徽章与数值已核验绿标），同步支持 IM 快照回跳页展示，并完成 Phase 9 8 项全栈黑盒 E2E 验收。

## 2. 具体开发内容

1. **契约与流解析升级**：

   * 在 `ChatbiPlatform/cokeweb` 运行 `npm run gen:api` 更新 `src/api/schema.d.ts`。

   * 升级 `src/api/types.ts` 与 `src/api/queryStream.ts`，解析 `summary_start`、`summary_chunk`、`summary_done` 三个异步 SSE 事件，实时更新消息体中的 `summary` 状态。

2. **新增异步解读卡片（`src/components/DataSummaryCard.vue` & 接入 `ChatView.vue` / `SnapshotView.vue`）**：

   * **零阻塞体验**：`event: result` 到达后立即渲染表格与图表；若 `summary` 处于 `loading` 状态，在结果区顶部渲染柔和浅蓝骨架屏；收到 `summary_chunk` 后平滑逐句呈现。

   * **顶部独立合规徽章栏（后端权威数据直出，模型不可篡改）**：

     * **RLS 权限口径徽章**：醒目浅灰/浅蓝条展示 `rls_scope_text`（如 `权限范围：管辖基金经理 张伟`）。

     * **统计范围徽章**：区分 `全量 N 条精确汇总`（绿色）与 `仅基于前 1000 条样本`（琥珀色提示）。

     * **核验状态标**：`数值已核验 ✓`（`LLM_VERIFIED`）或 `确定性模板摘要`（`TEMPLATE_FALLBACK`）。

   * 支持一键折叠/展开、一键复制总结文本，以及用户偏好开关（默认开启自动总结）。

   * `SnapshotView.vue`（IM 推送卡片回跳页）同步展示持久化沉淀的 `summary_text` 与 `rls_scope_text`。

3. **全栈黑盒 E2E 验收（`tests/e2e/test_phase9_e2e.py`，针对 `http://localhost:8080`）**：

   * **场景 1（未截断多行自动流式总结）**：发起多行产品查询 → 断言先收到 `event: result`，再依次收到 `summary_start`、`summary_chunk`、`summary_done`，且 `verified == True`。

   * **场景 2（触发 `LIMIT` 截断伴随全局聚合）**：查询超过展示上限的大明细集 → 断言 `is_truncated == True`、`aggregation_scope == "FULL_COMPANION_AGG"`，总结中的总行数与全量汇总数与底库真值完全一致。

   * **场景 3（伴随聚合超时降级声明）**：模拟伴随查询超时 → 断言平滑降级为 `SAMPLE_TOP_N` 且总结明确提示样本范围，不报错。

   * **场景 4（跨日半可加防伪汇总）**：查询多日持仓份额快照 → 断言总结绝不对半可加指标跨天求和。

   * **场景 5（RLS 权限范围强制声明）**：以 `mgr_a` 登录发起复杂查询 → 断言伴随聚合严格隔离且 `rls_scope_text` 与总结正文均明确声明个人权限范围。

   * **场景 6（幻觉数字拦截与模板降级）**：触发 Mock 幻觉数字注入钩子 → 断言错误数字绝不出现在 SSE 流中，最终优雅降级为 `TEMPLATE_FALLBACK`。

   * **场景 7（0 行与单行单标量跳过）**：断言 0 行与单标量查询返回 `summary_mode == "SKIPPED"`，不浪费 LLM 调用。

   * **场景 8（快照回跳与隔离回归）**：验证 IM 快照完整保留总结与 RLS 声明；复核 `cokeai` 依然零数据库/零 Redis 直连，并回归前序核心 E2E。

4. **更新根目录 `README.md`**：补充 Phase 9 零幻觉异步数据总结、伴随全局聚合与 RLS 口径声明特性说明。

## 3. 验收标准（DoD）

1. `ChatbiPlatform/cokeweb` 下 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build` 均 0 报错通过。

2. 全栈 `docker compose up --build -d` 健康启动后，运行 `pytest tests/e2e/test_phase9_e2e.py tests/e2e/test_phase7b_e2e.py -v`，**100% 通过，零 Failure**。