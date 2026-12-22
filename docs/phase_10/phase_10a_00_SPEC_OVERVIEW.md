# Phase 10A 总纲与全局契约：全站权责重构、巨石拆解与七大资产底座补齐

> **使用方式**：将本文件放于 `docs/phase_10A/` 作为全局上下文，按顺序依次配合 `phase10a_01_TASK1` ~ `phase10a_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：彻底拆解并下线历史巨石组件 `MetaAdminView.vue`（161KB）与重复的独立对象关联画布，实现全站 **5 大一级分组 × 17 个权责单一独立页**；补齐业务实体新建/编辑/删除、实体下「字段分组（Aspect）」与第 7 个资产模块「业务口径与规则」；在建模期落地同实体主/副物理列映射与 `JOIN_ONLY` 噪声隔离，为 Phase 10B 的“干净四件套”召回与智能 0-JOIN 打牢底座。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog` 与 `ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokeai` 与 `cokesandbox` 本阶段保持零数据库直连与原有网络隔离。
3. **Phase 10A 架构与权责铁律（严禁违背）**：
   - **单向引用、严禁越界编辑**：每个页面只编辑本模块拥有的主数据；涉及上下游模块时，仅允许下拉选择或只读徽章外链跳转，严禁在弹窗内嵌套编辑其他模块数据。
   - **单轨关系画布**：彻底下线独立的“对象关联管理”页面，以「数据资产管理 → 实体关系网图」作为全站唯一关系配置入口；后端保存实体关系时自动向下派生同步同库物理对象关联（并在边抽屉保留可选的“高级：物理列覆盖”）。
   - **字段分组定位**：实体下的「字段分组（如 基本信息 / 估值 / 风险）」仅作为业务分类与 RAG 主题面，**绝不参与实体关系网图的 JOIN 拓扑**，也不单开侧边栏菜单。
   - **全站术语清零**：全站界面与 17 份灰色模块提示语中彻底清除 `字段池`、`公共池`、`实体对齐`、`对象关联` 等历史过渡术语。
   - **向后零退化**：保留旧 API 兼容与旧前端路由自动重定向，确保 Phase 1.5 ～ Phase 9 全部核心回归测试 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── ChatbiPlatform\
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── db\migrations\phase10a.sql         # 【Task 1】新增 meta_field_group、meta_business_rule；扩展 meta_field_pool 与 meta_entity_relation
│   │       ├── models\assets.py                   # 扩展 FieldGroup、BusinessRule、EntityCreate/Update、PhysicalOverride 模型
│   │       ├── services\
│   │       │   ├── entity_service.py              # 【Task 1】补齐实体 CRUD/防呆、字段分组 CRUD、实体关系自动派生同步物理关联
│   │       │   ├── business_rule_service.py       # 【Task 2】业务口径与规则 CRUD（命名筛选 / 默认防坑 / 术语时间口径）
│   │       │   └── meta_service.py                # 【Task 2】物理列导入防重名智能建议（副映射 / JOIN_ONLY）+ 快照同步新资产
│   │       └── api\asset_routes.py                # 暴露 /api/v1/assets/field-groups/* 与 /api/v1/assets/business-rules/*
│   └── cokeweb\
│       └── src\
│           ├── router\index.ts                    # 【Task 3】重构 5 大分组 × 17 菜单路由，保留旧路由重定向
│           ├── components\
│           │   ├── AppShell.vue                   # 【Task 3】5 大分组 17 菜单（适配左侧/抽屉/顶部 3 布局）
│           │   ├── CommandPalette.vue             # 【Task 3】同步 17 个页面快捷跳转
│           │   └── EntityRelationCanvas.vue       # 【Task 4】升级唯一关系画布，边抽屉支持“高级：物理列覆盖”
│           └── views\
│               ├── mapping\                       # 【Task 3】数据映射管理（3 页，纯物理层）
│               │   ├── DatasourceView.vue         # 【新增】独立数据源管理页
│               │   ├── DataObjectView.vue         # 【新增】独立数据对象管理页（纯物理表/SQL/物理列）
│               │   └── MappingOverviewView.vue    # 保留物理映射总览
│               ├── assets\                        # 【Task 4】数据资产管理（7 页，纯业务本体）
│               │   ├── DomainView.vue             # 【新增】业务域管理（排第一，吸收 DomainWizardModal）
│               │   ├── EntityView.vue             # 升级支持新建/编辑/删除实体 + 字段分组维护
│               │   ├── EntityRelationView.vue     # 唯一关系入口
│               │   ├── SemanticFieldView.vue      # 升级为「域→实体→分组」树形视图 + 主/副映射 + ai_visible/JOIN_ONLY
│               │   ├── DictionaryView.vue         # 标准字典管理
│               │   ├── MasterValueView.vue        # 合并原“实体对齐配置”
│               │   └── BusinessRuleView.vue       # 【新增】第 7 模块：业务口径与规则
│               ├── ai\                            # 【Task 3】AI 与召回中心
│               │   └── FewShotMemoryView.vue      # 【新增】独立问答样例与记忆库（Few-Shot + PENDING 审核）
│               └── MetaAdminView.vue              # 【Task 3】彻底拆解并下线删除
└── tests\e2e\
    └── test_phase10a_e2e.py                       # 【Task 5】Phase 10A 全栈黑盒验收测试
```

---

## 2. 核心数据模型与 17 菜单全景（开发前锁定）

### 2.1 新增与扩展元数据表（`chatbi_meta` — `phase10a.sql`）
1. **`meta_field_group`（实体下字段分组 / 业务主题面）**：
   - `group_id VARCHAR(64) PK`、`entity_id VARCHAR(64) REFERENCES meta_entity(entity_id) ON DELETE CASCADE`、`group_name VARCHAR(64) NOT NULL`（如 `基本信息`、`估值与持仓`、`风险指标`）、`trigger_keywords TEXT[] DEFAULT '{}'`（如 `{'风险', '风险情况', '风控表现'}`）、`sort_order INT DEFAULT 0`、`description TEXT`
2. **`meta_business_rule`（业务口径与规则）**：
   - `rule_id VARCHAR(64) PK`、`rule_name VARCHAR(128) NOT NULL`、`rule_type VARCHAR(24) NOT NULL`（`NAMED_FILTER` 命名筛选 | `DEFAULT_SCOPE` 实体默认防坑条件 | `TERM_CONVENTION` 业务术语与时间口径）、`domain_id VARCHAR(64)`、`entity_id VARCHAR(64)`（可空）、`trigger_keywords TEXT[] DEFAULT '{}'`（如 `{'存续产品', '在运作产品'}`）、`filter_expr_json JSONB`（结构化语义过滤表达式，仅引用 `pool_id` 与逻辑值）、`rule_prompt_text TEXT NOT NULL`（人类与 AI 可读的口径规则说明）、`is_active BOOLEAN DEFAULT TRUE`、`updated_at TIMESTAMP`
3. **扩展 `meta_field_pool`**：
   - 新增 `group_id VARCHAR(64)`（关联 `meta_field_group`）、`ai_visible BOOLEAN DEFAULT TRUE`、`is_join_only BOOLEAN DEFAULT FALSE`（标记从表外键/技术关联列，不进 AI 召回）。
4. **扩展 `meta_entity_relation`**：
   - 新增 `physical_override_json JSONB DEFAULT '{}'`（可选，按 `datasource_id` 记录极端异构列名的物理列覆盖配对）。

### 2.2 全站 5 大一级分组 × 17 个独立子菜单
1. **问数分析**：智能问数、订阅与收藏
2. **数据映射管理**：数据源管理、数据对象管理、物理映射总览
3. **数据资产管理**：业务域管理、业务实体管理、实体关系网图、语义字段与公式、标准字典管理、主数据值索引、业务口径与规则
4. **治理与安全中心**：安全与权限策略、血缘与自动巡检、审计与在线标注
5. **AI 与召回中心**：问答样例与记忆库、模型路由与评测、RAG 索引版本中心