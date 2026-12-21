# Phase 7A - Task 4：`cokeweb` 五大一级分组同步重构、安全策略迁移与物理映射总览

> **前置依赖**：Task 3 已验收通过。本轮**只执行 Task 4**，完成后运行类型检查与构建并停止等待确认。

---

## 1. 开发目标
将 `ChatbiPlatform/cokeweb` 的导航与路由架构同步重构为 **5 大直观一级分组**（适配左侧常驻/抽屉/顶部 3 种布局），将 RLS 与脱敏策略正式迁入「治理与安全中心」，并落地「数据映射管理」下的物理映射反查总览页。

## 2. 具体开发内容
1. **契约刷新**：在 `ChatbiPlatform/cokeweb` 运行 `npm run gen:api` 更新 `src/api/schema.d.ts` 与 `src/api/types.ts`。
2. **五大一级分组导航与路由重构（`src/router/index.ts` & `src/components/AppShell.vue`）**：
   - 严格按确认的 5 大分组组织菜单（保持 RBAC 隔离，普通用户仅见第 1 组）：
     1. **问数分析**：智能问数、订阅与收藏
     2. **数据资产管理**：业务实体管理、实体关系网图、语义字段与公式、标准字典管理、主数据值索引
     3. **数据映射管理**：数据源管理、数据对象管理、物理映射总览
     4. **治理与安全中心**：血缘与自动巡检、**安全与权限策略**、审计与在线标注
     5. **AI 与召回中心**：模型路由与评测、RAG 索引版本中心
   - 完整适配 3 种导航模式：左侧模式支持分组折叠展开；抽屉模式按分组清晰排版；顶部模式为 5 个一级菜单 + 轻量悬浮下拉子菜单（避免顶部拥挤）。
   - 为旧路由（如原 `/meta`）保留自动重定向，确保既有书签和深链接不失效。
   - 同步更新 `CommandPalette.vue`（`Ctrl/Cmd + K`）的快捷跳转目录。
3. **安全策略迁入治理中心（`src/views/governance/SecurityPolicyView.vue`）**：
   - 将原 `MetaAdminView.vue` 中的 **RLS 行级权限规则** 与 **敏感列脱敏前置策略** 完整迁移至独立视图，挂在「治理与安全中心 → 安全与权限策略」下，顶部配统一 12px 灰色功能导语。
4. **物理映射反查总览（`src/views/mapping/MappingOverviewView.vue`）**：
   - 挂在「数据映射管理 → 物理映射总览」下，顶部按 PG / MySQL / ClickHouse 筛选，列表清晰展示每个物理数据对象绑定的业务实体（含 `ANCHOR`/`SNAPSHOT` 徽章）、语义字段数、字典数及健康态；醒目标出“未绑定实体的孤立物理对象”并提供快捷跳转去绑定。

## 3. 验收标准（DoD）
在 `ChatbiPlatform/cokeweb` 下执行 `npm run type-check`（`vue-tsc --noEmit`）与 `npm run build` 0 报错通过；确认 3 种导航布局在 5 大分组下均无遮挡错位。