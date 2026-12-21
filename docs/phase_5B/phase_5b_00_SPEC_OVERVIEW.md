# Phase 5B 总纲与全局契约：Vue Flow 双模式交互网图与运维防呆配置台

> **使用方式**：将本文件放于 `docs/phase_5B/` 作为全局上下文，按顺序依次配合 `phase5b_01_TASK1` ~ `phase5b_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：引入 **Vue Flow** 与 **CodeMirror 6**，构建“数据对象 JOIN 关系编排画布”与“全链路血缘影响网图”双模式点线网图；将多表关联属性全面结构化并自动反哺业务端《人话版取数说明书》；落地 5 步向导式建专题、Dry-Run 勾选批量建池、保存前爆炸半径预警与全局 `Ctrl/Cmd + K` 命令面板。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有改动必须在现有 `ChatbiPlatform/cokecatalog` 与 `ChatbiPlatform/cokeweb` 内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokeai` 与 `cokesandbox` 本阶段无需改动且保持原有网络隔离。
3. **Phase 5B 架构与交互铁律（严禁违背）**：
   - **纯浅色视觉一致**：严格延续 Phase 5A 的浅色 Design Tokens（`#FFFFFF` / `#F8FAFC` / `#E2E8F0` / `#2563EB`）与 12px 灰色功能微文案规范，不做深色模式切换。
   - **连线属性结构化必填**：数据对象连线必须通过下拉/配对结构化采集 `cardinality`（`1:1`/`1:N`/`N:1`/`N:M`）、`join_type`、`join_keys`、`time_align_mode` 与简短 `relation_label`（4～15 字），**防膨胀策略由系统根据 `N:M` 自动派生，业务端关联解释由后端统一拼装**，严禁让运维手写长篇技术解释。
   - **跨物理库连线硬拦截**：在 Vue Flow 编排画布与后端 `/api/v1/meta/relations` 接口双重拦截跨不同 `datasource_id` 的对象连线。
   - **严格 RBAC 与向后零退化**：所有新增元数据批量接口强制 `ADMIN` 角色；Phase 1.5 ～ Phase 5A 的核心接口、构建与 E2E 测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke\ChatbiPlatform\
├── cokecatalog\
│   ├── app\
│   │   ├── db\migrations\phase5b.sql              # 扩展 meta_object_relation (relation_label, time_align_mode, route_priority)
│   │   ├── models\meta.py                         # 扩展关系模型与批量建池请求模型
│   │   ├── api\meta_routes.py                     # 新增 POST /api/v1/meta/objects/batch-create-pools；校验关系跨库红线
│   │   └── services\
│   │       ├── meta_service.py                    # 实现原子批量建池与映射；关系变更自动刷新血缘
│   │       └── sql_compiler.py                    # 命中多表 JOIN 时自动拼装 caliber_card.join_explanations
│   └── tests\
│       └── test_phase5b_relation_batch.py         # 【Task 1】关系结构化、解释拼装与批量建池单测
└── cokeweb\
    ├── package.json                               # 新增 @vue-flow/{core,background,controls,minimap} 与 codemirror 6
    └── src\
        ├── api\{schema.d.ts, types.ts}            # 刷新契约并补齐 join_explanations 与批量建池类型
        ├── components\
        │   ├── ObjectRelationCanvas.vue           # 【Task 2】Vue Flow 数据对象 JOIN 关系编排画布
        │   ├── RelationEdgeDrawer.vue             # 【Task 2】结构化连线配置抽屉 + 业务人话实时预览
        │   ├── LineageGraph.vue                   # 【Task 3】基于 Vue Flow 重构的全链路血缘影响网图
        │   ├── CodeEditor.vue                     # 【Task 4】基于 CodeMirror 6 的 SQL / JSON 高亮编辑器
        │   ├── DomainWizardModal.vue              # 【Task 4】5 步向导式“新建业务专题”弹窗
        │   ├── ImpactConfirmModal.vue             # 【Task 4】保存/停用前爆炸半径内联预警确认卡
        │   ├── DslCorrectionDrawer.vue            # 【Task 5】升级：可视化条件表单 / CodeMirror JSON 双视图 + Diff
        │   ├── CommandPalette.vue                 # 【Task 5】全局 Ctrl/Cmd + K 快捷命令面板
        │   └── CaliberCapsule.vue                 # 升级：展示后端自动拼装的 join_explanations
        └── views\
            ├── MetaAdminView.vue                  # 集成关系编排画布、CodeMirror、批量建池、向导入口与影响预警
            └── GovernanceView.vue                 # 集成新版 Vue Flow 血缘网图
```

---

## 2. 核心数据结构与接口契约（开发前锁定）

### 2.1 `meta_object_relation` 扩展字段（`phase5b.sql`）

1. `relation_label VARCHAR(64) DEFAULT ''`：关系简述（前端必填 4～15 字，如“归属基金经理”、“同日申赎流水”；老数据空值自动回退展示“关联关系”）。
2. `time_align_mode VARCHAR(32) DEFAULT 'NONE'`：`NONE`（无需日期对齐 / 维表关联）| `COMMON_WATERMARK`（按交易日对齐，自动取公共水位线）。
3. `route_priority VARCHAR(16) DEFAULT 'NORMAL'`：`NORMAL`（普通）| `PREFERRED`（优先路径）。

### 2.2 业务端自动拼装 `caliber_card.join_explanations` 契约

当 `sql_compiler.py` 编译多表 JOIN 时，根据命中的 `meta_object_relation` 自动生成结构化人话解释数组写入 `caliber_card`：
```json
{
  "join_explanations": [
    {
      "source_name": "产品日度估值表",
      "target_name": "产品申赎流水表",
      "cardinality": "N:M",
      "join_type": "LEFT JOIN",
      "relation_label": "同日申赎流水",
      "join_keys": ["prod_code = prod_code", "trade_date = trade_date"],
      "anti_fanout_enabled": true,
      "time_align_mode": "COMMON_WATERMARK",
      "human_text": "【产品日度估值表】与【产品申赎流水表】通过 prod_code、trade_date 关联（多对多 · 左连接，关系：同日申赎流水）；已自动启用明细先聚合防重复计算与公共交易日水位线对齐。"
    }
  ]
}
```

### 2.3 批量从物理列建池接口（`POST /api/v1/meta/objects/batch-create-pools`，仅 `ADMIN`）

* **入参**：`{"object_id": "obj_xxx", "domain_id": "dom_xxx", "items": [{"physical_col": "aum", "pool_id": "pool_aum", "pool_name": "资产规模", "data_type": "NUMERIC", "agg_rule": "SEMI_ADDITIVE_LAST", "is_primary": true}]}`
* **出参**：`{"created_pools": 5, "created_mappings": 5, "skipped": []}`（单事务原子提交，成功后异步触发血缘刷新与 `cokeai` 索引同步）。