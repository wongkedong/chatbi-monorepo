# Phase 6B - Task 5：`cokeweb`「RAG 索引版本与召回评测中心」及 Phase 6B 全栈 E2E 验收

> **前置依赖**：Task 4 已验收通过。本轮**只执行 Task 5**，完成后运行前端构建与全栈 E2E 验收并输出报告。

## 1. 开发目标

在 `ChatbiPlatform/cokeweb` 中交付管理员专属的「RAG 索引版本与召回评测中心」与可视化召回调试沙盒，延续极简浅色视觉与 12px 灰色微文案规范，并完成 Phase 6B 10 项全栈黑盒 E2E 验收。

## 2. 具体开发内容

1. **契约刷新**：在 `ChatbiPlatform/cokeweb` 运行 `npm run gen:api` 更新 `src/api/schema.d.ts` 与 `src/api/types.ts`。
2. **在线召回调试沙盒（`src/components/RecallDebugSandbox.vue`）**：
   - 输入任意业务问句并选择待测索引版本（默认当前线上版本），点击“模拟召回”调用 `POST /api/v1/rag/debug-recall`。
   - 以清晰浅色分栏可视化展示：**BM25 词法命中**、**向量 KNN 命中**、**实体值反查命中**、**RRF + Rerank 最终 Top K 得分**，以及 **关系网图拓扑自动补全的关联键/水位列**（带紫色“图补全”徽章）。
3. **新增「RAG 索引与召回治理」视图（`src/views/RagOpsView.vue`，挂载至导航栏或 ModelOps 子页签，仅 `ADMIN` 可见，顶部附 12px 灰色导语）**：
   - **Tab 1（索引版本与留优切换）**：
     - 展示全部历史索引版本列表（版本号、Embedding 模型/权重路径、维度、BM25/向量权重、文档数、Recall@5/10、MRR、**`当前线上`** 与 **`历史最佳`** 徽章）。
     - 顶部提供 **“+ 构建新索引版本”** 弹窗（填写模型名或微调后本地路径、调节权重与备注）与 **“导出微调三元组 JSONL”** 按钮。
     - 单行提供 **“离线评测”**、**“设为最佳”**、**“切换线上”**（二次确认）与删除按钮（线上版本禁用删除）。
   - **Tab 2（离线评测对比）**：展示历史评测批次，支持勾选两个版本用 ECharts 柱状图并排对比 Recall@5 / Recall@10 / MRR / NDCG@10，并展开未命中题目的逐题明细。
   - **Tab 3（在线召回调试沙盒）**：嵌入 `RecallDebugSandbox.vue`。
4. **全栈黑盒 E2E 验收（`tests/e2e/test_phase6b_e2e.py`，针对 `http://localhost:8080`）**：
   - **场景 1（RBAC 守卫）**：`mgr_a` 访问 `/api/v1/rag/*` 返回 `403`；`admin` 正常访问。
   - **场景 2（构建双版本索引）**：分别构建 `v1`（纯词法基线 `vector_weight=0`）与 `v2`（三路混合 `bm25=0.4, vector=0.6`），验证两物理索引均进入 `READY` 状态。
   - **场景 3～4（离线 Recall@K 评测与最佳版本留优切换）**：对 `v1` 与 `v2` 分别运行 `/api/v1/rag/eval/run` → 断言双版本评测报告落库、`v2` 召回指标不低于基线 → 标记 `v2` 为 `is_best` 并原子切换线上 Alias 至 `v2`。
   - **场景 5（在线秒级回滚与删除保护）**：尝试删除当前线上 `v2` 被 `400` 拦截；一键回切 `v1` 再切回 `v2` 均零报错。
   - **场景 6（三路混合检索口语化命中）**：通过 `/api/v1/rag/debug-recall` 输入口语化问句，断言向量路与 RRF 成功命中目标语义字段。
   - **场景 7（关系网图拓扑补全验证）**：输入跨表问句，断言 `graph_completed` 自动补齐未明说的关联键与交易日列。
   - **场景 8（脱敏三元组导出验证）**：调用 `/api/v1/rag/export-triplets`，断言产出合法 JSONL 且绝不含明文手机号或身份证号。
   - **场景 9（端到端问数闭环）**：在 `v2` 混合 RAG 激活状态下发起真实自然语言问数与多轮追问，断言全链路出数准确。
   - **场景 10（隔离边界与前序回归复核）**：复核 `cokeai` 与 `cokesandbox` 依然零数据库/零 Redis 直连。
5. **更新根目录 `README.md`**：补充 Phase 6B 混合 RAG 架构、ES 8.x 多版本 Alias 留优与 `bge-small-zh-v1.5` 微调指引。

## 3. 验收标准（DoD）
1. `ChatbiPlatform/cokeweb` 下 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build` 均 0 报错通过。
2. 全栈 `docker compose up --build -d` 健康启动后，运行 `pytest tests/e2e/test_phase6b_e2e.py tests/e2e/test_phase6a_e2e.py -v`，**100% 通过，零 Failure**。