# Phase 7A 总纲与全局契约：双层资产本体建模底座与前端五大分组重构

> **使用方式**：将本文件放于 `docs/phase_7A/` 作为全局上下文，按顺序依次配合 `phase7a_01_TASK1` ~ `phase7a_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：将平台配置清晰拆解为「数据资产管理（纯业务语义层）」、「数据映射管理（物理库表层）」与「治理与安全中心（RLS/脱敏迁入）」三大运维阵地；落地 **1:N 防混乱业务实体模型**、**实体关系网图**、**标准字典（含分数据源物理值覆盖）** 与 **主数据值索引/别名库**，为 Phase 7B 的值级锚定与单库实体下降编译打牢底座。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog` 与 `ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokeai` 与 `cokesandbox` 本阶段保持零数据库直连与原有网络隔离。
3. **Phase 7A 架构与建模铁律（严禁违背）**：
   - **1:N 实体挂载 4 条硬约束**：
     1. 同一业务实体在**同一物理数据源内**，最多只能绑定 **1 张 `ANCHOR`（主属性表）**；其余挂载对象仅可标为 `SNAPSHOT`（时序快照）或 `WIDE_COPY`（同源宽表副本）。
     2. 任何挂载到实体的物理对象，**必须包含该实体的唯一业务键列**且物理类型兼容，否则接口强制返回 `400` 拦截。
     3. 粒度裂变为新事件的表（如逐笔成交 `exec_id`、申赎流水 `flow_id`）必须建为独立实体，通过实体关系连线，严禁塞入主实体。
     4. 物理挂载按 `datasource_id` 严格分桶隔离，严禁跨物理库路由。
   - **安全策略归口**：RLS 行级权限规则与敏感列脱敏策略统一归入「治理与安全中心 → 安全与权限策略」，不再混杂在数据映射或数据资产中。
   - **前端五大分组同步直观落地**：重构 `AppShell` 为 **问数分析 / 数据资产管理 / 数据映射管理 / 治理与安全中心 / AI 与召回中心**，完整兼容左侧常驻、悬浮抽屉与顶部通栏 3 种布局，延续极简浅色视觉与 12px 灰色功能导语。
   - **向后零退化**：Phase 1.5 ～ Phase 6B 的核心接口、旧路由兼容与 E2E 测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\
├── ChatbiPlatform\
│   ├── cokecatalog\
│   │   └── app\
│   │       ├── db\migrations\phase7a.sql          # 新增实体、1:N绑定、实体关系、标准字典、主数据值源与别名表
│   │       ├── models\assets.py                   # 【新增】业务实体、实体关系、字典、主数据与映射反查 Pydantic 模型
│   │       ├── services\
│   │       │   ├── entity_service.py              # 【Task 1/2】实体 CRUD、1:N 挂载防呆校验、实体关系与映射反查
│   │       │   ├── dictionary_service.py          # 【Task 3】标准字典 CRUD、分源物理值覆盖与正反向翻译预览
│   │       │   ├── master_value_service.py        # 【Task 3】主数据 ES 同步源、角色字段绑定与企业别名管理
│   │       │   └── meta_service.py                # 扩展 /internal/v1/meta/snapshot 下发实体、关系、字典与主数据配置
│   │       └── api\
│   │           ├── asset_routes.py                # 【新增】/api/v1/assets/*（实体/关系/字典/主数据，ADMIN 专属）
│   │           └── mapping_routes.py              # 【新增】/api/v1/mapping/overview（物理映射反查总览，ADMIN 专属）
│   └── cokeweb\
│       └── src\
│           ├── api\{schema.d.ts, types.ts}
│           ├── router\index.ts                    # 重构 5 大分组路由树并保留旧路由自动重定向
│           ├── components\
│           │   ├── AppShell.vue                   # 升级支持 5 大分组（左侧折叠组 / 抽屉 / 顶部下拉菜单）
│           │   ├── EntityRelationCanvas.vue       # 【Task 5】基于 Vue Flow 的业务实体关系网图画布
│           │   └── EntityBindingModal.vue         # 【Task 5】1:N 物理对象挂载弹窗（含分桶与业务键实时防呆）
│           └── views\
│               ├── assets\                        # 【Task 5】数据资产管理 5 大子视图
│               │   ├── EntityView.vue             # 业务实体管理（含按数据源分桶的 1:N 挂载视图）
│               │   ├── EntityRelationView.vue     # 实体关系网图视图
│               │   ├── SemanticFieldView.vue      # 语义字段与公式视图（支持选所属实体与绑定标准字典）
│               │   ├── DictionaryView.vue         # 标准字典管理（同义词 + 分源物理值矩阵）
│               │   └── MasterValueView.vue        # 主数据值索引与企业别名管理
│               ├── mapping\                       # 【Task 4】数据映射管理视图
│               │   └── MappingOverviewView.vue    # 物理映射反查总览（按库/表反查实体、字段、孤立表预警）
│               └── governance\
│                   └── SecurityPolicyView.vue     # 【Task 4】迁入治理与安全中心的 RLS & 脱敏策略专页
└── tests\e2e\
    └── test_phase7a_e2e.py                        # 【Task 5】Phase 7A 全栈黑盒验收测试
```

---

## 2. 核心数据模型与接口契约（开发前锁定）

### 2.1 新增与扩展元数据表（`chatbi_meta` — `phase7a.sql`）

1. **`meta_entity`（业务实体）**：
   - `entity_id VARCHAR(64) PK`、`entity_name VARCHAR(128) NOT NULL`、`entity_type VARCHAR(24)`（`MASTER` 主数据实体 | `EVENT` 事件/事实实体）、`business_key_name VARCHAR(64) NOT NULL`（如 `产品代码`）、`business_key_type VARCHAR(24) DEFAULT 'STRING'`、`display_field_name VARCHAR(64)`、`domain_id VARCHAR(64)`、`description TEXT`、`is_active BOOLEAN DEFAULT TRUE`、`updated_at TIMESTAMP`
2. **`meta_entity_object_binding`（1:N 实体-物理对象绑定）**：
   - `binding_id BIGSERIAL PK`、`entity_id VARCHAR(64) REFERENCES meta_entity(entity_id)`、`object_id VARCHAR(64) REFERENCES meta_data_object(object_id)`、`datasource_id VARCHAR(64) NOT NULL`、`binding_role VARCHAR(24) NOT NULL`（`ANCHOR` | `SNAPSHOT` | `WIDE_COPY`）、`business_key_col VARCHAR(128) NOT NULL`、`grain_cols_json JSONB DEFAULT '[]'`
   - **唯一约束**：同一 `(entity_id, datasource_id)` 下仅允许最多一条 `binding_role = 'ANCHOR'`（Partial Unique Index）。
3. **`meta_entity_relation`（业务实体关系白名单）**：
   - `relation_id VARCHAR(64) PK`、`source_entity_id VARCHAR(64)`、`target_entity_id VARCHAR(64)`、`cardinality VARCHAR(16)`（`1:1` | `1:N` | `N:1` | `N:M`）、`join_type VARCHAR(16) DEFAULT 'LEFT'`、`relation_label VARCHAR(64) NOT NULL`（如 `托管于`、`发行于`、`发生交易`）、`trigger_keywords TEXT[] DEFAULT '{}'`（角色触发词，如 `{'托管', '托管行', '托管人'}`）、`join_keys_json JSONB NOT NULL`（逻辑键配对）、`time_align_mode VARCHAR(32) DEFAULT 'NONE'`、`is_active BOOLEAN DEFAULT TRUE`
4. **`meta_dictionary` / `meta_dictionary_item` / `meta_dict_physical_override`（标准字典与分源物理值）**：
   - `meta_dictionary`：`dict_id VARCHAR(64) PK`、`dict_name VARCHAR(128)`、`description TEXT`
   - `meta_dictionary_item`：`item_id BIGSERIAL PK`、`dict_id`、`logical_code VARCHAR(64) NOT NULL`（如 `BUY`）、`display_label VARCHAR(128) NOT NULL`（如 `买入`）、`synonyms TEXT[] DEFAULT '{}'`（如 `{'买进', '做多', '建仓'}`）、`default_physical_value VARCHAR(128) NOT NULL`
   - `meta_dict_physical_override`：`override_id BIGSERIAL PK`、`item_id`、`datasource_id VARCHAR(64)`、`object_id VARCHAR(64)`（可空）、`physical_value VARCHAR(128) NOT NULL`（如某 MySQL 库覆盖为 `'1'`）
5. **`meta_master_value_source` & `meta_master_alias`（主数据值索引与别名）**：
   - `meta_master_value_source`：`source_id VARCHAR(64) PK`、`entity_id VARCHAR(64)`、`object_id VARCHAR(64)`、`value_col VARCHAR(128)`、`role_pool_ids TEXT[] DEFAULT '{}'`（该主体可绑定的角色语义字段，如 `['pool_custodian_bank', 'pool_issuer_name']`）、`last_synced_at TIMESTAMP`
   - `meta_master_alias`：`alias_id BIGSERIAL PK`、`entity_id VARCHAR(64)`、`alias_text VARCHAR(128)`（如 `招行`）、`canonical_value VARCHAR(256)`（如 `招商银行股份有限公司`）
6. **扩展 `meta_field_pool`**：新增 `entity_id VARCHAR(64)` 与 `dict_id VARCHAR(64)`（可空，向后兼容）。