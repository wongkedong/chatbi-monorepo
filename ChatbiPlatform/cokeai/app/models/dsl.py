"""标准 JSON DSL 模型（27B 模型唯一输出协议）。

严格约束枚举与字段类型；不设 group_by（由 SQL 编译器自动推导）。
"""

from __future__ import annotations

import copy
from datetime import date
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class PromptMode(str, Enum):
    FULL = "FULL"
    COMPACT_LORA = "COMPACT_LORA"


class EngineMode(str, Enum):
    DSL = "DSL"
    S2SQL = "S2SQL"


ALLOWED_ENGINE_MODES = frozenset(item.value for item in EngineMode)


class ModelRouteConfig(BaseModel):
    """模型路由策略快照（由 cokecatalog 经 /index/reload 推送，零数据库直连）。"""

    model_config = ConfigDict(extra="ignore")

    route_id: str = Field(min_length=1)
    display_name: str = ""
    adapter_model_name: str = ""
    prompt_mode: str = "FULL"
    traffic_weight: int = Field(default=0, ge=0, le=100)
    domain_pinning: list[str] = Field(default_factory=list)
    is_fallback: bool = False
    is_enabled: bool = True
    description: str = ""
    engine_mode: str = "DSL"
    sc_votes: int = 1


class LlmTelemetry(BaseModel):
    """语义解析模型版本、引擎策略与 Token / 投票遥测。"""

    model_version: str = "base-27b"
    adapter_model_name: str = "base-27b"
    prompt_mode: str = "FULL"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_latency_ms: int = 0
    engine_mode: str = "DSL"
    sc_votes: int = 1
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    sc_consensus_score: float | None = None
    rule_corrections: list[str] = Field(default_factory=list)
    triggered_rules: list[dict[str, Any]] = Field(default_factory=list)
    matched_field_groups: list[dict[str, Any]] = Field(default_factory=list)
    filtered_noise_count: int = 0


class RecallTraceEntity(BaseModel):
    """召回轨迹：命中业务实体及确定性理由。"""

    model_config = ConfigDict(extra="ignore")

    entity_id: str = ""
    entity_name: str = ""
    reason: str = ""


class RecallTraceFieldGroup(BaseModel):
    """召回轨迹：命中的主题字段分组。"""

    model_config = ConfigDict(extra="ignore")

    group_id: str = ""
    group_name: str = ""
    entity_name: str = ""
    reason: str = ""


class RecallTraceField(BaseModel):
    """召回轨迹：单条召回语义字段及来源通道与确定性理由。"""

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
    """召回轨迹：字典/主数据值锚定明细。"""

    model_config = ConfigDict(extra="ignore")

    raw_text: str = ""
    matched_value: str = ""
    field_name: str = ""
    source: str = "MASTER_VALUE"
    reason: str = ""


class RecallTraceBusinessRule(BaseModel):
    """召回轨迹：触发的业务口径规则。"""

    model_config = ConfigDict(extra="ignore")

    rule_id: str = ""
    rule_name: str = ""
    rule_type: str = ""
    reason: str = ""


class RecallTraceFilteredNoise(BaseModel):
    """召回轨迹：自动屏蔽的噪声列统计与前 10 条样例。"""

    model_config = ConfigDict(extra="ignore")

    count: int = 0
    samples: list[str] = Field(default_factory=list)


class RecallTracePayload(BaseModel):
    """Phase 10C：确定性召回白盒轨迹（零 LLM 成本）。"""

    model_config = ConfigDict(extra="ignore")

    entities: list[RecallTraceEntity] = Field(default_factory=list)
    field_groups: list[RecallTraceFieldGroup] = Field(default_factory=list)
    fields: list[RecallTraceField] = Field(default_factory=list)
    value_groundings: list[RecallTraceValueGrounding] = Field(default_factory=list)
    business_rules: list[RecallTraceBusinessRule] = Field(default_factory=list)
    filtered_noise: RecallTraceFilteredNoise = Field(
        default_factory=RecallTraceFilteredNoise
    )


class DslStatus(str, Enum):
    READY = "READY"
    NEED_CLARIFICATION = "NEED_CLARIFICATION"
    NEED_ROLE_CLARIFICATION = "NEED_ROLE_CLARIFICATION"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    COMPLEX_ANALYSIS = "COMPLEX_ANALYSIS"
    MAINTENANCE_DEGRADED = "MAINTENANCE_DEGRADED"


class AggFunc(str, Enum):
    NONE = "NONE"
    SUM = "SUM"
    AVG = "AVG"
    COUNT = "COUNT"
    COUNT_DISTINCT = "COUNT_DISTINCT"
    MAX = "MAX"
    MIN = "MIN"


class CompareOp(str, Enum):
    EQ = "EQ"
    NEQ = "NEQ"
    GT = "GT"
    GTE = "GTE"
    LT = "LT"
    LTE = "LTE"
    IN = "IN"
    NOT_IN = "NOT_IN"
    LIKE = "LIKE"
    BETWEEN = "BETWEEN"
    IS_NULL = "IS_NULL"


class TimeRangeType(str, Enum):
    LATEST = "LATEST"
    RELATIVE = "RELATIVE"
    YTD = "YTD"
    ABSOLUTE = "ABSOLUTE"


class RelativeUnit(str, Enum):
    TRADING_DAY = "TRADING_DAY"
    DAY = "DAY"
    MONTH = "MONTH"


class FilterLogic(str, Enum):
    AND = "AND"
    OR = "OR"


class SortDirection(str, Enum):
    ASC = "ASC"
    DESC = "DESC"


class ComparisonType(str, Enum):
    YOY = "YOY"
    MOM = "MOM"
    DOD = "DOD"


class ComparisonOutputMode(str, Enum):
    RATE_AND_DIFF = "RATE_AND_DIFF"
    RATE_ONLY = "RATE_ONLY"
    DIFF_ONLY = "DIFF_ONLY"


class _DslModel(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=True)


class SelectItem(_DslModel):
    pool_id: str = Field(min_length=1)
    agg: AggFunc = AggFunc.NONE
    alias: str | None = None


class RoleClarifyOption(_DslModel):
    """主体多角色消歧候选角色。"""

    pool_id: str = Field(min_length=1)
    label: str = ""


class DictMatch(_DslModel):
    """低基数标准字典精确命中结果。"""

    matched_text: str = ""
    dict_id: str = ""
    pool_id: str = ""
    logical_code: str = ""
    display_label: str = ""


class MasterMatch(_DslModel):
    """高基数主数据别名/角色锚定结果。"""

    matched_text: str = ""
    entity_id: str = ""
    canonical_value: str = ""
    resolved_pool_id: str | None = None
    resolved_role_label: str | None = None
    trigger_keyword: str | None = None
    ambiguous_roles: list[RoleClarifyOption] = Field(default_factory=list)


class ValueGroundingResult(_DslModel):
    """值级锚定结果（附着于 parse-dsl 出参与 caliber_card）。"""

    dict_matches: list[DictMatch] = Field(default_factory=list)
    master_matches: list[MasterMatch] = Field(default_factory=list)

    def ambiguous_master_matches(self) -> list[MasterMatch]:
        """返回尚未完成角色消歧、需要上层发起澄清的主数据命中。"""
        return [
            item
            for item in self.master_matches
            if item.ambiguous_roles and not item.resolved_pool_id
        ]


class TimeRange(_DslModel):
    time_pool_id: str = Field(min_length=1)
    type: TimeRangeType
    relative_unit: RelativeUnit | None = None
    relative_value: int | None = None
    start_date: str | None = None
    end_date: str | None = None

    @field_validator("relative_value")
    @classmethod
    def _check_relative_value(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("relative_value 必须为正整数")
        return value

    @staticmethod
    def _parse_date(value: str, field_name: str) -> date:
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{field_name} 必须为 YYYY-MM-DD 格式日期") from exc

    @model_validator(mode="after")
    def _validate_by_type(self) -> "TimeRange":
        if self.type == TimeRangeType.RELATIVE.value:
            if self.relative_unit is None or self.relative_value is None:
                raise ValueError("RELATIVE 时间范围必须提供 relative_unit 与 relative_value")
        elif self.type == TimeRangeType.ABSOLUTE.value:
            if not self.start_date or not self.end_date:
                raise ValueError("ABSOLUTE 时间范围必须提供 start_date 与 end_date")
            start = self._parse_date(self.start_date, "start_date")
            end = self._parse_date(self.end_date, "end_date")
            if start > end:
                raise ValueError("start_date 不能晚于 end_date")
        return self


class FilterCondition(_DslModel):
    pool_id: str = Field(min_length=1)
    agg: AggFunc = AggFunc.NONE
    op: CompareOp
    value: list[Any] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_value_length(self) -> "FilterCondition":
        op = self.op
        value = self.value
        if op == CompareOp.IS_NULL.value:
            return self
        if op == CompareOp.BETWEEN.value:
            if len(value) != 2:
                raise ValueError("BETWEEN 条件的 value 必须恰好包含 2 个元素")
        elif op in (CompareOp.IN.value, CompareOp.NOT_IN.value):
            if len(value) < 1:
                raise ValueError(f"{op} 条件的 value 至少包含 1 个元素")
        elif len(value) != 1:
            raise ValueError(f"{op} 条件的 value 必须恰好包含 1 个元素")
        return self


class FilterGroup(_DslModel):
    logic: FilterLogic = FilterLogic.AND
    conditions: list[FilterCondition] = Field(default_factory=list)


class OrderByItem(_DslModel):
    pool_id: str = Field(min_length=1)
    agg: AggFunc = AggFunc.NONE
    direction: SortDirection = SortDirection.DESC


class ComparisonSpec(_DslModel):
    """同比/环比/日环比对比配置。"""

    type: ComparisonType
    pool_id: str = Field(min_length=1)
    agg: AggFunc = AggFunc.SUM
    output_mode: ComparisonOutputMode = ComparisonOutputMode.RATE_AND_DIFF
    alias_prefix: str | None = None


class WindowRankSpec(_DslModel):
    """分组 TopN 窗口排名配置。"""

    partition_by: list[str] = Field(default_factory=list)
    order_by_pool_id: str = Field(min_length=1)
    agg: AggFunc = AggFunc.SUM
    direction: SortDirection = SortDirection.DESC
    top_n: int = Field(default=3, ge=1)
    rank_alias: str | None = None


class RollingSpec(_DslModel):
    """滚动窗口（如近 5 交易日移动平均）配置。"""

    pool_id: str = Field(min_length=1)
    agg: AggFunc = AggFunc.AVG
    window_size: int = Field(ge=1)
    unit: RelativeUnit = RelativeUnit.TRADING_DAY
    alias: str | None = None


class AnalysisPlan(_DslModel):
    """复杂分析计划：目标与基础取数 DSL（用于 Python 归因沙箱）。"""

    objective: str = Field(min_length=1)
    base_fetch_dsl: "QueryDSL"


class QueryDSL(_DslModel):
    status: DslStatus = DslStatus.READY
    clarification_msg: str | None = None
    degraded_pools: list[dict[str, Any]] = Field(default_factory=list)
    select: list[SelectItem] = Field(default_factory=list)
    time_range: TimeRange | None = None
    filters: FilterGroup = Field(default_factory=FilterGroup)
    order_by: list[OrderByItem] = Field(default_factory=list)
    limit: int = Field(default=1000, ge=1)
    comparisons: list[ComparisonSpec] = Field(default_factory=list)
    window_rank: WindowRankSpec | None = None
    rolling: list[RollingSpec] = Field(default_factory=list)
    analysis_plan: AnalysisPlan | None = None
    rewritten_question: str | None = None
    alternative_interpretations: list["AlternativeInterpretation"] = Field(
        default_factory=list
    )
    value_grounding: ValueGroundingResult | None = None
    role_options: list[RoleClarifyOption] = Field(default_factory=list)
    entity_value: str | None = None
    triggered_rules: list[dict[str, Any]] = Field(default_factory=list)
    matched_field_groups: list[dict[str, Any]] = Field(default_factory=list)
    filtered_noise_count: int = 0

    @field_validator("filters", mode="before")
    @classmethod
    def _none_filters_to_empty_group(cls, value: Any) -> Any:
        return {} if value is None else value

    @model_validator(mode="after")
    def _validate_ready_query(self) -> "QueryDSL":
        if self.status == DslStatus.READY.value and not self.select:
            raise ValueError("READY 状态的查询必须至少包含一个 select 字段")
        if self.status == DslStatus.COMPLEX_ANALYSIS.value:
            if self.analysis_plan is None:
                raise ValueError("COMPLEX_ANALYSIS 状态必须提供 analysis_plan")
            if not self.analysis_plan.objective.strip():
                raise ValueError("analysis_plan.objective 不能为空")
        if self.window_rank is not None and self.window_rank.top_n <= 0:
            raise ValueError("window_rank.top_n 必须为正整数")
        for spec in self.rolling:
            if spec.window_size <= 0:
                raise ValueError("rolling.window_size 必须为正整数")
        return self

    def collect_pool_ids(self) -> list[str]:
        """按出现顺序去重收集本次查询涉及的全部语义字段。"""
        pool_ids: list[str] = []

        def _add(pool_id: str) -> None:
            if pool_id not in pool_ids:
                pool_ids.append(pool_id)

        for item in self.select:
            _add(item.pool_id)
        if self.filters is not None:
            for condition in self.filters.conditions:
                _add(condition.pool_id)
        for order_item in self.order_by:
            _add(order_item.pool_id)
        if self.time_range is not None:
            _add(self.time_range.time_pool_id)
        for comparison in self.comparisons:
            _add(comparison.pool_id)
        if self.window_rank is not None:
            for pool_id in self.window_rank.partition_by:
                _add(pool_id)
            _add(self.window_rank.order_by_pool_id)
        for spec in self.rolling:
            _add(spec.pool_id)
        if self.analysis_plan is not None:
            for pool_id in self.analysis_plan.base_fetch_dsl.collect_pool_ids():
                _add(pool_id)
        return pool_ids


_POOL_ID_PROPERTY_NAMES = {"pool_id", "time_pool_id"}


def build_dynamic_dsl_schema(recalled_pool_ids: list[str]) -> dict[str, Any]:
    """生成动态 JSON Schema：将所有 pool_id/time_pool_id 的取值范围限定为召回语义字段。

    通过受控 Schema 解码，可在模型生成阶段物理杜绝编造不存在的语义字段。
    """
    allowed_ids = list(dict.fromkeys(str(pid) for pid in recalled_pool_ids))
    schema = copy.deepcopy(QueryDSL.model_json_schema())

    def _restrict_properties(node: Any) -> None:
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                for prop_name in _POOL_ID_PROPERTY_NAMES:
                    prop_schema = properties.get(prop_name)
                    if isinstance(prop_schema, dict):
                        prop_schema["enum"] = list(allowed_ids)
                        # 保留类型与标题信息，仅追加枚举白名单约束
                        prop_schema.pop("default", None)
            for value in node.values():
                _restrict_properties(value)
        elif isinstance(node, list):
            for item in node:
                _restrict_properties(item)

    _restrict_properties(schema)
    return schema


class AlternativeInterpretation(_DslModel):
    """软歧义备选口径：最高置信度口径之外的清晰中文切换选项。"""

    label: str = Field(min_length=1)
    description: str = ""
    dsl: QueryDSL


AnalysisPlan.model_rebuild()
QueryDSL.model_rebuild()
AlternativeInterpretation.model_rebuild()
