"""Phase 9 总结引擎数据模型：Fact Pack、截断伴随聚合结果与流式事件。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

AggregationScope = Literal["FULL_MEMORY", "FULL_COMPANION_AGG", "SAMPLE_TOP_N"]
AdditiveType = Literal["ADDITIVE", "SEMI_ADDITIVE", "RATIO", "FORMULA"]
SummaryMode = Literal["LLM_VERIFIED", "TEMPLATE_FALLBACK", "SKIPPED"]


class _SummaryModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class MetricExtreme(_SummaryModel):
    """极值条目：业务实体（如产品名称）+ 预格式化值。"""

    entity: str | None = None
    value_display: str = ""


class MetricProfile(_SummaryModel):
    """单个指标字段的确定性事实画像。"""

    field_name: str
    additive_type: AdditiveType = "RATIO"
    sum_display: str | None = None
    avg_display: str | None = None
    min_display: str | None = None
    max_display: str | None = None
    max_item: MetricExtreme | None = None
    min_item: MetricExtreme | None = None
    top3_concentration_display: str | None = None
    positive_count: int | None = None
    negative_count: int | None = None
    over_limit_count: int | None = None
    unit: str | None = None
    notes: list[str] = Field(default_factory=list)


class CompanionAggResult(_SummaryModel):
    """同源 CTE 伴随全局聚合结果（短超时失败降级为 SAMPLE_TOP_N）。"""

    aggregation_scope: AggregationScope = "SAMPLE_TOP_N"
    total_rows: int | None = None
    is_single_day: bool = False
    day_count: int | None = None
    min_date: str | None = None
    max_date: str | None = None
    metric_stats: dict[str, dict[str, Any]] = Field(default_factory=dict)
    degraded_reason: str | None = None
    latency_ms: int = 0
    datasource_id: str | None = None
    dialect: str | None = None
    rls_scope_text: str | None = None
    sql: str | None = None


class FactPack(_SummaryModel):
    """确定性事实包（cokecatalog -> cokeai），所有数值已预格式化。"""

    question: str = ""
    rls_scope_text: str
    aggregation_scope: AggregationScope = "FULL_MEMORY"
    is_truncated: bool = False
    displayed_rows: int = 0
    total_rows: int = 0
    time_basis: str = ""
    metrics_profile: list[MetricProfile] = Field(default_factory=list)
    valid_number_pool: list[str] = Field(default_factory=list)
    sample_rows: list[dict[str, Any]] = Field(default_factory=list)
    has_row_level_rls: bool = False


class SummaryStreamEvent(_SummaryModel):
    """SSE 总结事件载体（供 Task 3 编排层统一序列化）。"""

    event: str
    data: dict[str, Any] = Field(default_factory=dict)

    def to_sse(self) -> str:
        import json

        payload = json.dumps(self.data, ensure_ascii=False, default=str)
        return f"event: {self.event}\ndata: {payload}\n\n"
