"""Phase 8 双引擎契约与两段式 parse/execute 请求响应模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

EngineMode = Literal["DSL", "S2SQL", "AUTO"]


class RecallTraceEntity(BaseModel):
    model_config = ConfigDict(extra="ignore")

    entity_id: str = ""
    entity_name: str = ""
    reason: str = ""


class RecallTraceFieldGroup(BaseModel):
    model_config = ConfigDict(extra="ignore")

    group_id: str = ""
    group_name: str = ""
    entity_name: str = ""
    reason: str = ""


class RecallTraceField(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pool_id: str = ""
    field_name: str = ""
    entity_name: str = ""
    group_name: str = ""
    field_role: str = "DIMENSION"
    source_channel: str = "BM25_EXACT"
    score: float = 0.0
    reason: str = ""


class RecallTraceValueGrounding(BaseModel):
    model_config = ConfigDict(extra="ignore")

    raw_text: str = ""
    matched_value: str = ""
    field_name: str = ""
    source: str = "MASTER_VALUE"
    reason: str = ""


class RecallTraceBusinessRule(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rule_id: str = ""
    rule_name: str = ""
    rule_type: str = ""
    reason: str = ""


class RecallTraceFilteredNoise(BaseModel):
    model_config = ConfigDict(extra="ignore")

    count: int = 0
    samples: list[str] = Field(default_factory=list)


class RecallTracePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    entities: list[RecallTraceEntity] = Field(default_factory=list)
    field_groups: list[RecallTraceFieldGroup] = Field(default_factory=list)
    fields: list[RecallTraceField] = Field(default_factory=list)
    value_groundings: list[RecallTraceValueGrounding] = Field(default_factory=list)
    business_rules: list[RecallTraceBusinessRule] = Field(default_factory=list)
    filtered_noise: RecallTraceFilteredNoise = Field(
        default_factory=RecallTraceFilteredNoise
    )


class ExecutionTrace(BaseModel):
    """Phase 10C：执行轨迹白盒载荷（内置确定性召回轨迹 recall_trace）。"""

    model_config = ConfigDict(extra="allow")

    recall_trace: RecallTracePayload | None = None


def _normalize_engine_mode(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text not in {"DSL", "S2SQL", "AUTO"}:
        raise ValueError("engine_mode 仅支持 DSL / S2SQL / AUTO")
    return text


def _validate_sc_votes(value: Any) -> int:
    try:
        votes = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("sc_votes 必须为 1~9 的整数") from exc
    if votes < 1 or votes > 9:
        raise ValueError("sc_votes 必须为 1~9 的整数")
    return votes


class ParseRequest(BaseModel):
    """两段式第一阶段：只解析与产出候选 SQL，不执行数仓查询。"""

    question: str = Field(min_length=1)
    session_id: str | None = None
    force_engine_mode: EngineMode | None = None
    force_model_version: str | None = None
    force_sc_votes: int | None = None
    routing_key: str | None = None

    @field_validator("force_engine_mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: Any) -> str | None:
        if value is None or value == "":
            return None
        return _normalize_engine_mode(value)

    @field_validator("force_sc_votes", mode="before")
    @classmethod
    def _normalize_votes(cls, value: Any) -> int | None:
        if value is None or value == "":
            return None
        return _validate_sc_votes(value)


class CaliberCard(BaseModel):
    """《人话版取数说明书》后端契约（兼容前端 dict 透出，新增规则与关联策略字段）。"""

    model_config = {"extra": "allow"}

    sources: list[str] = Field(default_factory=list)
    source_object_ids: list[str] = Field(default_factory=list)
    is_downgraded: bool = False
    downgrade_reason: str | None = None
    effective_date: str | None = None
    time_range: dict[str, Any] | None = None
    applied_filters: list[dict[str, Any]] = Field(default_factory=list)
    rls_scope: str = "ALL"
    limit: int = 1000
    notes: list[str] = Field(default_factory=list)
    domain_name: str | None = None
    triggered_rules: list[dict[str, Any]] = Field(default_factory=list)
    join_strategy: str = "ANCHOR_JOIN"
    join_strategy_reason: str | None = None
    dialect: str | None = None
    datasource_id: str | None = None
    datasource_name: str | None = None


class ParseArtifact(BaseModel):
    """persisted query_parse_artifact 记录视图（内部/测试复用）。"""

    parse_id: str
    query_id: str
    user_id: str | None = None
    session_id: str | None = None
    engine_mode: str = "DSL"
    question: str = ""
    dsl: dict[str, Any] | None = None
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    physical_sql: str | None = None
    caliber_card: dict[str, Any] | None = None
    status: str = "READY"


class ParseResponse(BaseModel):
    query_id: str
    parse_id: str
    engine_mode: str = "DSL"
    status: str
    dsl: dict[str, Any] | None = None
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    physical_sql: str | None = None
    sc_consensus_score: float | None = None
    rule_corrections: list[str] = Field(default_factory=list)
    caliber_card: dict[str, Any] | None = None
    sc_votes: int = 1
    session_id: str | None = None
    question: str = ""
    intent_type: str = "NEW_QUERY"
    change_notes: list[str] = Field(default_factory=list)
    recall_trace: RecallTracePayload | None = None
    execution_trace: ExecutionTrace | None = None


class ExecuteRequest(BaseModel):
    query_id: str = Field(min_length=1)
    parse_id: str = Field(min_length=1)


class ExecuteResponse(BaseModel):
    trace_id: str
    query_id: str
    parse_id: str
    status: str = "SUCCESS"
    question: str = ""
    user_id: str = ""
    engine_mode: str = "DSL"
    sc_votes: int = 1
    dsl: dict[str, Any] | None = None
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    sc_consensus_score: float | None = None
    rule_corrections: list[str] = Field(default_factory=list)
    physical_sql: str | None = None
    compiled_sql: str | None = None
    caliber_card: dict[str, Any] | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    summary: str = ""
    clarification_msg: str | None = None
    masked_columns: list[str] = Field(default_factory=list)
    chart_spec: dict[str, Any] | None = None
    snapshot_id: str | None = None
    session_id: str | None = None
    turn_index: int | None = None
    intent_type: str | None = None
    change_notes: list[str] = Field(default_factory=list)
    cache_hit: bool = False
    analysis_mode: str = "SQL"
    duration_ms: int = 0
    error: str | None = None
    zero_result_diagnosis: dict[str, Any] | None = None
    degraded_pools: list[dict[str, Any]] = Field(default_factory=list)
    model_version: str = "base-27b"
    adapter_model_name: str = "base-27b"
    prompt_mode: str = "FULL"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_latency_ms: int = 0
    recall_trace: RecallTracePayload | None = None
    execution_trace: ExecutionTrace | None = None
