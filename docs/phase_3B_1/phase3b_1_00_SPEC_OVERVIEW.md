# Phase 3B-1 总纲与全局契约：元数据血缘图谱与 PG/MySQL/ClickHouse 三方言自动巡检治理

> **使用方式**：将本文件放于 `docs/phase_3B_1/` 作为全局上下文，按顺序依次配合 `phase3b_1_01_TASK1` ~ `phase3b_1_05_TASK5` 投喂给 AI 编程工具。  
> **核心目标**：基于 `sqlglot` 构建五级全链路元数据血缘图谱与变更影响评估，实现 PG / MySQL 8.0 / ClickHouse 24.8 三方言只读定时巡检、异常自动熔断、IM 防风暴告警与前台优雅降级。

---

## 0. AI 编程协作强约束规则（必须严格遵守）

1. **严格单任务推进**：本阶段拆分为 5 个独立 Task。每次只执行用户指定的单个 Task；完成编码并亲自运行验收命令（全部 Exit Code 0）后，**必须停止并等待用户确认**，严禁自行跨入下一个 Task。
2. **目录与服务命名对齐**：所有开发必须在现有 `ChatbiPlatform/cokecatalog`、`ChatbiPlatform/cokeai`、`ChatbiPlatform/cokeweb` 目录内增量演进，**严禁新建 `services/` 或 `apps/` 目录**；`cokesandbox` 本阶段无需改动且保持原有网络隔离。
3. **Phase 3B-1 架构与安全铁律（严禁违背）**：
   - **巡检严格只读**：所有针对 PG / MySQL / ClickHouse 的干跑巡检必须完全通过 `ds_manager.py` 的只读连接池与超时限制（`timeout_sec <= 10`）执行，严禁引入写权限账号或执行全表扫描。
   - **告警防风暴与密钥加密**：治理告警 Webhook URL 与签名密钥必须复用 `app/security/crypto.py`（Fernet）加密存储，GET 接口掩码返回；仅在对象健康状态发生跃迁（`HEALTHY → BROKEN` 或 `BROKEN → HEALTHY` 恢复）时触发 IM 告警，禁止每次定时巡检重复刷屏。
   - **AI 服务零直连红线不变**：`cokeai` 严禁直连任何数据库或 Redis；失效字段池信息仅通过 `cokecatalog` 的 `/internal/v1/meta/snapshot` 与 `/internal/v1/index/reload` 推送同步。
   - **向后零退化**：Phase 1.5、Phase 2A、Phase 2B、Phase 2.5、Phase 3A 的核心功能与 E2E 验收测试必须继续 100% 通过。

---

## 1. 新增与变更目录结构（对齐 `F:\datacoke`）

```text
F:\datacoke
├── infra/
│   └── prometheus/
│       └── alert_rules.yml                        # 【新增】巡检熔断对象 Prometheus 告警规则
├── ChatbiPlatform/
│   ├── cokecatalog/app/
│   │   ├── db/
│   │   │   ├── migrations/phase3b_1.sql           # 新增血缘、巡检记录、告警渠道表 + 扩展对象健康状态列
│   │   │   └── ds_manager.py                      # 新增三方言只读干跑元数据提取 inspect_object_schema()
│   │   ├── models/{dsl.py, governance.py}
│   │   ├── services/
│   │   │   ├── lineage_service.py                 # 【新增】sqlglot 三方言血缘解析、全链路图谱与变更影响评估
│   │   │   ├── inspection_service.py              # 【新增】PG/MySQL/CK 定时巡检、熔断判定、IM 告警与指标
│   │   │   ├── meta_service.py                    # 对象/池/映射保存后自动刷新血缘；快照同步附带 broken_pools
│   │   │   ├── sql_router.py                      # Layer 1 过滤 BROKEN 对象（支持备选健康映射自动故障转移）
│   │   │   ├── subscription_service.py            # 订阅执行前检查依赖对象健康态，熔断时阻断并记治理失败
│   │   │   └── query_orchestrator.py              # 处理 MAINTENANCE_DEGRADED 友好降级 SSE 事件
│   │   └── api/governance_routes.py               # 【新增】/api/v1/governance/* 血缘、影响评估、巡检与告警路由
│   ├── cokeai/app/
│   │   ├── models/dsl.py                          # 同步 MAINTENANCE_DEGRADED 状态与 degraded_pools 字段
│   │   ├── services/{recall_service.py, llm_service.py}
│   │   └── api/internal_routes.py                 # /internal/v1/index/reload 接收 broken_pools 快照
│   └── cokeweb/src/
│       ├── api/{schema.d.ts, types.ts, queryStream.ts}
│       ├── components/{LineageGraph.vue, DegradedNoticeCard.vue}
│       └── views/{GovernanceView.vue, ChatView.vue}
└── tests/e2e/test_phase3b_1_e2e.py                # Phase 3B-1 10 项全栈黑盒验收（含三方言可逆变更模拟）
```

---

## 2. 核心数据模型与接口契约

### 2.1 新增与扩展元数据表（`chatbi_meta` — `phase3b_1.sql`）
1. **扩展 `meta_data_object`**：`health_status` (`HEALTHY|WARNING|BROKEN`, 默认 `HEALTHY`)、`health_message`、`last_inspected_at`。
2. **新增 `meta_lineage_edge`**：`edge_id`、`source_type` (`PHYSICAL_TABLE|DATA_OBJECT|FIELD_POOL|FORMULA_POOL`)、`source_id`、`source_label`、`target_type` (`DATA_OBJECT|FIELD_POOL|FORMULA_POOL|SUBSCRIPTION|FAVORITE`)、`target_id`、`target_label`、`relation_type` (`EXTRACTS_FROM|MAPS_TO|DERIVES_FROM|USED_BY`)、`meta_json`、`updated_at`。
3. **新增 `meta_inspection_run`**：`run_id` (UUID PK)、`trigger_type` (`SCHEDULE|MANUAL`)、`triggered_by`、`total_objects`、`healthy_count`、`warning_count`、`broken_count`、`duration_ms`、`started_at`、`finished_at`。
4. **新增 `meta_inspection_item`**：`item_id`、`run_id`、`object_id`、`datasource_id`、`dialect`、`prev_status`、`curr_status`、`error_code` (`OK|DS_UNREACHABLE|SQL_SYNTAX_ERROR|TABLE_OR_COL_NOT_FOUND|MAPPED_COLUMN_MISSING|TYPE_MISMATCH|TIMEOUT`)、`error_detail`、`missing_columns_json`、`type_diffs_json`、`affected_pools_json`、`affected_subscriptions_json`、`latency_ms`、`checked_at`。
5. **新增 `meta_governance_alert_channel`**：`channel_id` (UUID PK)、`channel_name`、`channel_type` (`wecom|dingtalk|feishu|mock_webhook`)、`webhook_url_encrypted`、`sign_secret_encrypted`、`notify_on_broken`、`notify_on_recovery`、`is_enabled`、`updated_at`。

### 2.2 核心治理 API（`cokecatalog` — 仅限 `ADMIN` 角色）
* `GET /api/v1/governance/lineage/graph`：获取全链路血缘节点与边（支持按 `domain_id` / `datasource_id` 过滤）。
* `POST /api/v1/governance/lineage/rebuild`：强制重建全量血缘。
* `POST /api/v1/governance/lineage/impact`：变更前置影响评估（入参 `{node_type, node_id, column_name?}`）。
* `POST /api/v1/governance/inspection/run`：手动触发全量或单对象/单数据源巡检。
* `GET /api/v1/governance/inspection/summary`：按 `postgres` / `mysql` / `clickhouse` 统计健康概览与对象状态列表。
* `GET /api/v1/governance/inspection/runs`：分页查询历史巡检批次与明细。
* `/api/v1/governance/alert-channels`：告警通道 CRUD（密码/URL 掩码）+ `POST /{channel_id}/test`。

### 2.3 内部同步与 SSE 降级契约
* **`GET /internal/v1/meta/snapshot` & `POST /internal/v1/index/reload`**：`pools` 仅保留健康可用字段池；新增 `broken_pools` 数组（含 `pool_id`、`pool_name`、`synonyms`、`domain_id`、`reason`）。
* **SSE 新增 `event: maintenance_degraded`**：返回 `trace_id`、`status: "MAINTENANCE_DEGRADED"`、`message` 与 `degraded_pools`，随后发送 `done`。