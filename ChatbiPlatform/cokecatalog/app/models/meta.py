"""API 请求/响应模型与元数据管理模型。"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.query import ExecutionTrace, RecallTracePayload

# ---------------------------------------------------------------------------
# 问数 API 模型
# ---------------------------------------------------------------------------


class AskRequest(BaseModel):
    question: str = Field(min_length=1)
    session_id: str | None = None
    force_model_version: str | None = None
    routing_key: str | None = None
    force_engine_mode: str | None = None
    force_sc_votes: int | None = None

    @model_validator(mode="after")
    def _normalize_engine_options(self) -> "AskRequest":
        if self.force_engine_mode is not None:
            mode = str(self.force_engine_mode).strip().upper()
            if mode not in {"DSL", "S2SQL", "AUTO"}:
                raise ValueError("force_engine_mode 仅支持 DSL / S2SQL / AUTO")
            self.force_engine_mode = mode
        if self.force_sc_votes is not None:
            try:
                votes = int(self.force_sc_votes)
            except (TypeError, ValueError) as exc:
                raise ValueError("force_sc_votes 必须为 1~9 的整数") from exc
            if votes < 1 or votes > 9:
                raise ValueError("force_sc_votes 必须为 1~9 的整数")
            self.force_sc_votes = votes
        return self


class AskResponse(BaseModel):
    trace_id: str
    status: str
    question: str
    user_id: str
    dsl: dict[str, Any] | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    summary: str = ""
    clarification_msg: str | None = None
    role_options: list[dict[str, Any]] = Field(default_factory=list)
    entity_value: str | None = None
    value_grounding: dict[str, Any] | None = None
    caliber_card: dict[str, Any] | None = None
    compiled_sql: str | None = None
    recalled_pool_ids: list[str] = Field(default_factory=list)
    duration_ms: int = 0
    error: str | None = None
    zero_result_diagnosis: dict[str, Any] | None = None
    ambiguous_filters: list[dict[str, Any]] | None = None
    masked_columns: list[str] = Field(default_factory=list)
    session_id: str | None = None
    turn_index: int | None = None
    intent_type: str | None = None
    change_notes: list[str] = Field(default_factory=list)
    cache_hit: bool = False
    engine_mode: str = "DSL"
    sc_votes: int = 1
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    sc_consensus_score: float | None = None
    rule_corrections: list[str] = Field(default_factory=list)
    chart_spec: dict[str, Any] | None = None
    analysis_mode: str = "SQL"
    sandbox_code: str | None = None
    insights: list[str] = Field(default_factory=list)
    snapshot_id: str | None = None
    degraded_pools: list[dict[str, Any]] = Field(default_factory=list)
    model_version: str = "base-27b"
    adapter_model_name: str = "base-27b"
    prompt_mode: str = "FULL"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_latency_ms: int = 0
    recall_trace: RecallTracePayload | None = None
    execution_trace: ExecutionTrace | None = None


class RerunDslRequest(BaseModel):
    dsl: dict[str, Any]
    source_trace_id: str = ""
    reason: str = "CAPSULE_EDIT"
    session_id: str | None = None


class FeedbackRequest(BaseModel):
    trace_id: str = Field(min_length=1)
    feedback: str = Field(min_length=1)


class FeedbackResponse(BaseModel):
    success: bool
    trace_id: str
    user_feedback: str
    message: str


class UserInfo(BaseModel):
    user_id: str
    display_name: str
    scope: str
    description: str
    allowed_managers: list[str] | None = None
    allowed_desk_ids: list[str] | None = None


class AuditLogItem(BaseModel):
    log_id: int
    trace_id: str
    user_id: str
    question: str
    status: str
    duration_ms: int | None = None
    row_count: int | None = None
    user_feedback: str | None = None
    created_at: str
    recalled_pools: list[Any] | None = None
    dsl: dict[str, Any] | None = None
    compiled_sql: str | None = None
    caliber_card: dict[str, Any] | None = None
    answer_summary: str | None = None
    error_message: str | None = None
    session_id: str | None = None
    turn_index: int | None = None
    intent_type: str | None = None
    datasource_id: str | None = None
    cache_hit: bool = False
    engine_mode: str = "DSL"
    sc_votes: int = 1
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    sc_consensus_score: float | None = None
    model_version: str | None = "base-27b"
    prompt_mode: str | None = "FULL"
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    annotation_status: str | None = "UNREVIEWED"
    corrected_dsl_json: dict[str, Any] | None = None
    annotated_by: str | None = None
    annotated_at: str | None = None
    summary_text: str | None = None
    summary_mode: str | None = None
    is_truncated: bool = False
    aggregation_scope: str | None = None
    rls_scope_text: str | None = None
    execution_trace: dict[str, Any] | None = None
    execution_trace_json: dict[str, Any] | None = None
    recall_trace: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# 元数据管理模型
# ---------------------------------------------------------------------------


class FieldPoolCreate(BaseModel):
    pool_id: str = Field(min_length=1)
    pool_name: str = Field(min_length=1)
    pool_desc: str = ""
    data_type: str = "STRING"
    unit: str | None = None
    lock_level: str = "SOFT"
    is_time_axis: bool = False
    synonyms: list[str] = Field(default_factory=list)
    enum_values: dict[str, Any] | None = None
    status: str = "ACTIVE"
    domain_id: str = "dom_product"
    pool_kind: str = "BASE"
    formula_expr: str | None = None
    formula_deps: list[str] = Field(default_factory=list)
    additivity: str = "ADDITIVE"
    entity_index_key: str | None = None
    masking_rule: str = "NONE"
    unmask_roles: list[str] = Field(default_factory=list)
    scope_type: str = "SHARED_POOL"
    owner_object_id: str | None = None
    column_comment: str = ""
    entity_id: str | None = None
    dict_id: str | None = None
    group_id: str | None = None
    ai_visible: bool = True
    is_join_only: bool = False


class FieldPoolUpdate(BaseModel):
    pool_name: str | None = None
    pool_desc: str | None = None
    data_type: str | None = None
    unit: str | None = None
    lock_level: str | None = None
    is_time_axis: bool | None = None
    synonyms: list[str] | None = None
    enum_values: dict[str, Any] | None = None
    status: str | None = None
    domain_id: str | None = None
    pool_kind: str | None = None
    formula_expr: str | None = None
    formula_deps: list[str] | None = None
    additivity: str | None = None
    entity_index_key: str | None = None
    masking_rule: str | None = None
    unmask_roles: list[str] | None = None
    scope_type: str | None = None
    owner_object_id: str | None = None
    column_comment: str | None = None
    entity_id: str | None = None
    dict_id: str | None = None
    group_id: str | None = None
    ai_visible: bool | None = None
    is_join_only: bool | None = None


class FieldPoolOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    pool_id: str
    pool_name: str
    pool_desc: str = ""
    data_type: str = "STRING"
    unit: str | None = None
    lock_level: str = "SOFT"
    is_time_axis: bool = False
    synonyms: list[str] = Field(default_factory=list)
    enum_values: dict[str, Any] | None = None
    status: str = "ACTIVE"
    domain_id: str = "dom_product"
    pool_kind: str = "BASE"
    formula_expr: str | None = None
    formula_deps: list[str] = Field(default_factory=list)
    additivity: str = "ADDITIVE"
    entity_index_key: str | None = None
    masking_rule: str = "NONE"
    unmask_roles: list[str] = Field(default_factory=list)
    scope_type: str = "SHARED_POOL"
    owner_object_id: str | None = None
    column_comment: str = ""
    entity_id: str | None = None
    dict_id: str | None = None
    group_id: str | None = None
    ai_visible: bool = True
    is_join_only: bool = False
    created_at: str | None = None
    updated_at: str | None = None


class DataObjectCreate(BaseModel):
    obj_id: str = Field(min_length=1)
    obj_name: str = Field(min_length=1)
    obj_desc: str = ""
    table_name: str = ""
    sql_template: str = Field(min_length=1)
    grain: str = "UNKNOWN"
    layer_weight: int = 10
    latest_biz_date: str | None = None
    rls_policy_key: str | None = None
    status: str = "ACTIVE"
    domain_id: str = "dom_product"
    datasource_id: str = "ds_default_pg"


class DataObjectUpdate(BaseModel):
    obj_name: str | None = None
    obj_desc: str | None = None
    table_name: str | None = None
    sql_template: str | None = None
    grain: str | None = None
    layer_weight: int | None = None
    latest_biz_date: str | None = None
    rls_policy_key: str | None = None
    status: str | None = None
    domain_id: str | None = None
    datasource_id: str | None = None


class DataObjectOut(BaseModel):
    obj_id: str
    obj_name: str
    obj_desc: str = ""
    table_name: str = ""
    sql_template: str
    grain: str = "UNKNOWN"
    layer_weight: int = 10
    latest_biz_date: str | None = None
    rls_policy_key: str | None = None
    status: str = "ACTIVE"
    domain_id: str = "dom_product"
    datasource_id: str = "ds_default_pg"
    created_at: str | None = None
    updated_at: str | None = None


class DryRunRequest(BaseModel):
    sql_template: str | None = None
    sql: str | None = None
    datasource_id: str = "ds_default_pg"

    @model_validator(mode="after")
    def _ensure_sql_present(self) -> "DryRunRequest":
        if not (self.sql_template or self.sql):
            raise ValueError("必须提供 sql_template")
        return self

    @property
    def resolved_sql(self) -> str:
        return (self.sql_template or self.sql or "").strip()


class DryRunResponse(BaseModel):
    valid: bool
    columns: list[str] = Field(default_factory=list)
    error: str | None = None
    sql_template: str


class InspectAndExpandSqlRequest(BaseModel):
    datasource_id: str = "ds_default_pg"
    sql_definition: str = Field(min_length=1)


class SemanticColumnMeta(BaseModel):
    physical_col: str
    comment: str = ""
    inferred_type: str = "OTHER"
    suggested_role: str = "DIMENSION"


class InspectAndExpandSqlResponse(BaseModel):
    has_star: bool = False
    expanded_sql: str = ""
    columns: list[SemanticColumnMeta] = Field(default_factory=list)


class SemanticFieldImportColumn(BaseModel):
    physical_col: str
    pool_id: str
    pool_name: str
    comment: str = ""
    inferred_type: str = ""
    suggested_role: str = ""
    status: str = "created"
    action: str | None = None
    recommended_action: str | None = None
    target_pool_id: str | None = None
    ai_visible: bool | None = None
    is_join_only: bool | None = None
    entity_id: str | None = None
    group_id: str | None = None


class SemanticFieldImportResponse(BaseModel):
    object_id: str
    imported_count: int = 0
    created_pools: int = 0
    updated_pools: int = 0
    created_mappings: int = 0
    synced_mappings: int = 0
    bound_secondary_count: int = 0
    join_only_count: int = 0
    columns: list[SemanticFieldImportColumn] = Field(default_factory=list)


class SemanticFieldPreviewColumn(BaseModel):
    physical_col: str
    comment: str = ""
    inferred_type: str = "OTHER"
    suggested_role: str = "DIMENSION"
    action: str = "CREATE_NEW"
    recommended_action: str = "CREATE_NEW"
    suggested_action: str = "CREATE_NEW"
    reason: str = ""
    pool_id: str | None = None
    pool_name: str | None = None
    target_pool_id: str | None = None
    target_pool_name: str | None = None
    recommended_pool_id: str | None = None
    existing_pool_id: str | None = None
    suggested_pool_id: str | None = None
    suggested_pool_name: str | None = None
    existing_mapping: bool = False
    is_primary: bool = False
    entity_id: str | None = None
    entity_ids: list[str] = Field(default_factory=list)
    entity_name: str | None = None
    binding_role: str | None = None
    ai_visible: bool = True
    is_join_only: bool = False
    group_id: str | None = None


class SemanticFieldImportPreviewResponse(BaseModel):
    object_id: str
    entity_id: str | None = None
    entity_ids: list[str] = Field(default_factory=list)
    entities: list[dict[str, Any]] = Field(default_factory=list)
    columns: list[SemanticFieldPreviewColumn] = Field(default_factory=list)
    summary: dict[str, int] = Field(default_factory=dict)


class MappingCreate(BaseModel):
    pool_id: str = Field(min_length=1)
    obj_id: str = Field(min_length=1)
    field_name: str = Field(min_length=1)
    is_primary: bool = False


class MappingOut(BaseModel):
    mapping_id: int
    pool_id: str
    pool_name: str | None = None
    obj_id: str
    obj_name: str | None = None
    field_name: str
    is_primary: bool = False
    created_at: str | None = None


class JoinKey(BaseModel):
    left_field: str = Field(min_length=1)
    right_field: str = Field(min_length=1)


class EdgeCreate(BaseModel):
    left_obj_id: str = Field(min_length=1)
    right_obj_id: str = Field(min_length=1)
    cardinality: str = "1:1"
    description: str = ""
    join_keys: list[JoinKey] = Field(default_factory=list)
    join_keys_json: str | None = None
    relation_label: str = ""
    time_align_mode: str = "NONE"
    route_priority: str = "NORMAL"
    join_type: str = "LEFT"

    @model_validator(mode="after")
    def _normalize_edge(self) -> "EdgeCreate":
        if not self.join_keys and self.join_keys_json:
            try:
                parsed = json.loads(self.join_keys_json)
            except json.JSONDecodeError as exc:
                raise ValueError("join_keys_json 不是合法 JSON") from exc
            if not isinstance(parsed, list):
                raise ValueError("join_keys_json 必须为数组")
            self.join_keys = [JoinKey(**item) for item in parsed]
        if not self.join_keys:
            raise ValueError("必须提供至少一组关联键 join_keys")
        self.cardinality = str(self.cardinality or "").strip().upper()
        self.join_type = str(self.join_type or "LEFT").strip().upper()
        self.time_align_mode = str(self.time_align_mode or "NONE").strip().upper()
        self.route_priority = str(self.route_priority or "NORMAL").strip().upper()
        self.relation_label = str(self.relation_label or "").strip()
        return self


class EdgeUpdate(BaseModel):
    cardinality: str | None = None
    description: str | None = None
    join_keys: list[JoinKey] | None = None
    join_keys_json: str | None = None
    relation_label: str | None = None
    time_align_mode: str | None = None
    route_priority: str | None = None
    join_type: str | None = None

    @model_validator(mode="after")
    def _normalize_edge_update(self) -> "EdgeUpdate":
        if self.join_keys is None and self.join_keys_json:
            try:
                parsed = json.loads(self.join_keys_json)
            except json.JSONDecodeError as exc:
                raise ValueError("join_keys_json 不是合法 JSON") from exc
            if not isinstance(parsed, list):
                raise ValueError("join_keys_json 必须为数组")
            self.join_keys = [JoinKey(**item) for item in parsed]
        if self.cardinality is not None:
            self.cardinality = str(self.cardinality).strip().upper()
        if self.join_type is not None:
            self.join_type = str(self.join_type).strip().upper()
        if self.time_align_mode is not None:
            self.time_align_mode = str(self.time_align_mode).strip().upper()
        if self.route_priority is not None:
            self.route_priority = str(self.route_priority).strip().upper()
        if self.relation_label is not None:
            self.relation_label = str(self.relation_label).strip()
        return self


class EdgeOut(BaseModel):
    edge_id: int
    left_obj_id: str
    right_obj_id: str
    cardinality: str
    join_keys: list[dict[str, str]] = Field(default_factory=list)
    join_keys_json: str | None = None
    description: str = ""
    relation_label: str = ""
    time_align_mode: str = "NONE"
    route_priority: str = "NORMAL"
    join_type: str = "INNER"
    created_at: str | None = None


class BatchCreatePoolItem(BaseModel):
    physical_col: str = Field(min_length=1)
    pool_id: str = Field(min_length=1)
    pool_name: str = Field(min_length=1)
    pool_desc: str = ""
    data_type: str = "NUMBER"
    unit: str | None = None
    lock_level: str = "SOFT"
    is_time_axis: bool = False
    synonyms: list[str] = Field(default_factory=list)
    agg_rule: str = "ADDITIVE"
    is_primary: bool = False


class BatchCreatePoolsRequest(BaseModel):
    object_id: str = Field(min_length=1)
    domain_id: str = "dom_product"
    items: list[BatchCreatePoolItem] = Field(min_length=1)


class BatchCreatePoolsResponse(BaseModel):
    created_pools: int = 0
    created_mappings: int = 0
    skipped: list[dict[str, Any]] = Field(default_factory=list)


class DeleteResponse(BaseModel):
    success: bool = True
    message: str = ""


class SyncAIResponse(BaseModel):
    success: bool = True
    message: str = ""


# ---------------------------------------------------------------------------
# Phase 2A 元数据扩展模型：业务域、动态 Few-Shot、实体索引配置
# ---------------------------------------------------------------------------


class DomainCreate(BaseModel):
    domain_id: str = Field(min_length=1)
    domain_name: str = Field(min_length=1)
    entity_name: str = ""
    description: str = ""
    prompt_hints: str = ""
    status: str = "ACTIVE"


class DomainUpdate(BaseModel):
    domain_name: str | None = None
    entity_name: str | None = None
    description: str | None = None
    prompt_hints: str | None = None
    status: str | None = None


class DomainOut(BaseModel):
    domain_id: str
    domain_name: str
    entity_name: str = ""
    description: str = ""
    prompt_hints: str = ""
    status: str = "ACTIVE"
    created_at: str | None = None
    updated_at: str | None = None


class FewShotCreate(BaseModel):
    shot_id: str | None = None
    domain_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    dsl_json: Any
    note: str = ""
    status: str = "ACTIVE"


class FewShotUpdate(BaseModel):
    domain_id: str | None = None
    question: str | None = None
    dsl_json: Any | None = None
    note: str | None = None
    status: str | None = None


class FewShotOut(BaseModel):
    shot_id: str
    domain_id: str
    question: str
    dsl_json: dict[str, Any] = Field(default_factory=dict)
    note: str = ""
    status: str = "ACTIVE"
    created_at: str | None = None
    updated_at: str | None = None


class EntityConfigCreate(BaseModel):
    entity_index_key: str = Field(min_length=1)
    domain_id: str = "dom_product"
    display_name: str = Field(min_length=1)
    source_object_id: str = Field(min_length=1)
    code_col: str = Field(min_length=1)
    name_col: str = Field(min_length=1)
    alias_cols: list[str] = Field(default_factory=list)
    target_code_pool_id: str = Field(min_length=1)
    status: str = "ACTIVE"


class EntityConfigUpdate(BaseModel):
    domain_id: str | None = None
    display_name: str | None = None
    source_object_id: str | None = None
    code_col: str | None = None
    name_col: str | None = None
    alias_cols: list[str] | None = None
    target_code_pool_id: str | None = None
    status: str | None = None


class EntityConfigOut(BaseModel):
    entity_index_key: str
    domain_id: str = "dom_product"
    display_name: str = ""
    source_object_id: str = ""
    code_col: str = ""
    name_col: str = ""
    alias_cols: list[str] = Field(default_factory=list)
    target_code_pool_id: str = ""
    status: str = "ACTIVE"
    created_at: str | None = None
    updated_at: str | None = None


# ---------------------------------------------------------------------------
# Phase 2B 元数据扩展模型：多数据源管理与通用 RLS 规则
# ---------------------------------------------------------------------------


class DatasourceCreate(BaseModel):
    ds_id: str = Field(min_length=1)
    ds_name: str = Field(min_length=1)
    dialect: str = "postgres"
    host: str = Field(min_length=1)
    port: int | None = None
    database_name: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: str = ""
    extra_params_json: dict[str, Any] | str = Field(default_factory=dict)
    is_default: bool = False
    status: str = "ACTIVE"


class DatasourceUpdate(BaseModel):
    ds_name: str | None = None
    dialect: str | None = None
    host: str | None = None
    port: int | None = None
    database_name: str | None = None
    username: str | None = None
    password: str | None = None
    extra_params_json: dict[str, Any] | str | None = None
    is_default: bool | None = None
    status: str | None = None


class DatasourceOut(BaseModel):
    ds_id: str
    ds_name: str
    dialect: str
    host: str
    port: int
    database_name: str
    username: str
    password: str = "******"
    extra_params_json: dict[str, Any] = Field(default_factory=dict)
    is_default: bool = False
    status: str = "ACTIVE"
    created_at: str | None = None
    updated_at: str | None = None


class DatasourceTestResponse(BaseModel):
    success: bool
    ok: bool = False
    message: str = ""
    error: str | None = None
    latency_ms: int | None = None
    dialect: str | None = None
    ds_id: str | None = None


class RlsRuleCreate(BaseModel):
    policy_key: str = Field(min_length=1)
    policy_name: str | None = None
    rule_name: str = ""
    filter_expr: str = Field(min_length=1)
    description: str = ""
    value_type: str = "STRING"
    allow_bypass_roles: list[str] = Field(default_factory=lambda: ["ADMIN"])
    user_attr_key: str | None = None
    status: str = "ACTIVE"
    is_active: bool = True


class RlsRuleUpdate(BaseModel):
    policy_key: str | None = None
    policy_name: str | None = None
    rule_name: str | None = None
    filter_expr: str | None = None
    description: str | None = None
    value_type: str | None = None
    allow_bypass_roles: list[str] | None = None
    user_attr_key: str | None = None
    status: str | None = None
    is_active: bool | None = None


class RlsRuleOut(BaseModel):
    rule_id: int
    policy_key: str
    policy_name: str
    rule_name: str = ""
    filter_expr: str
    description: str = ""
    value_type: str = "STRING"
    allow_bypass_roles: list[str] = Field(default_factory=list)
    user_attr_key: str | None = None
    status: str = "ACTIVE"
    is_active: bool = True
    created_at: str | None = None
