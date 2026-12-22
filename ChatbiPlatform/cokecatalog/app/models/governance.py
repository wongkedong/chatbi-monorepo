"""Phase 3B-1 治理模型：血缘图谱、影响评估、巡检报告与告警通道。

本模块仅定义 Pydantic 数据结构与枚举常量，不包含任何数据库访问逻辑。
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------------------------------------------------------------------------
# 枚举与常量
# ---------------------------------------------------------------------------


class HealthStatus(str, Enum):
    HEALTHY = "HEALTHY"
    WARNING = "WARNING"
    BROKEN = "BROKEN"


class LineageNodeType(str, Enum):
    PHYSICAL_TABLE = "PHYSICAL_TABLE"
    DATA_OBJECT = "DATA_OBJECT"
    FIELD_POOL = "FIELD_POOL"
    FORMULA_POOL = "FORMULA_POOL"
    SUBSCRIPTION = "SUBSCRIPTION"
    FAVORITE = "FAVORITE"


class LineageSourceType(str, Enum):
    PHYSICAL_TABLE = "PHYSICAL_TABLE"
    DATA_OBJECT = "DATA_OBJECT"
    FIELD_POOL = "FIELD_POOL"
    FORMULA_POOL = "FORMULA_POOL"


class LineageTargetType(str, Enum):
    DATA_OBJECT = "DATA_OBJECT"
    FIELD_POOL = "FIELD_POOL"
    FORMULA_POOL = "FORMULA_POOL"
    SUBSCRIPTION = "SUBSCRIPTION"
    FAVORITE = "FAVORITE"


class LineageRelationType(str, Enum):
    EXTRACTS_FROM = "EXTRACTS_FROM"
    MAPS_TO = "MAPS_TO"
    DERIVES_FROM = "DERIVES_FROM"
    USED_BY = "USED_BY"


class ImpactRiskLevel(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class InspectionTriggerType(str, Enum):
    SCHEDULE = "SCHEDULE"
    MANUAL = "MANUAL"


class InspectionErrorCode(str, Enum):
    OK = "OK"
    DS_UNREACHABLE = "DS_UNREACHABLE"
    SQL_SYNTAX_ERROR = "SQL_SYNTAX_ERROR"
    TABLE_OR_COL_NOT_FOUND = "TABLE_OR_COL_NOT_FOUND"
    MAPPED_COLUMN_MISSING = "MAPPED_COLUMN_MISSING"
    TYPE_MISMATCH = "TYPE_MISMATCH"
    TIMEOUT = "TIMEOUT"


class AlertChannelType(str, Enum):
    WECOM = "wecom"
    DINGTALK = "dingtalk"
    FEISHU = "feishu"
    MOCK_WEBHOOK = "mock_webhook"


ALLOWED_NODE_TYPES = frozenset(item.value for item in LineageNodeType)
ALLOWED_RELATION_TYPES = frozenset(item.value for item in LineageRelationType)
ALLOWED_HEALTH_STATUSES = frozenset(item.value for item in HealthStatus)
ALLOWED_IMPACT_RISK_LEVELS = frozenset(item.value for item in ImpactRiskLevel)
ALLOWED_INSPECTION_ERROR_CODES = frozenset(item.value for item in InspectionErrorCode)
ALLOWED_ALERT_CHANNEL_TYPES = frozenset(item.value for item in AlertChannelType)
MASKED_SECRET = "******"


# ---------------------------------------------------------------------------
# 血缘图谱
# ---------------------------------------------------------------------------


class LineageNode(BaseModel):
    """血缘图谱节点（物理表 / 数据对象 / 语义字段 / 衍生公式池 / 订阅 / 收藏）。"""

    node_id: str
    node_type: str
    label: str = ""
    domain_id: str | None = None
    datasource_id: str | None = None
    health_status: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class LineageEdgeOut(BaseModel):
    """血缘图谱有向边。"""

    model_config = ConfigDict(from_attributes=True)

    edge_id: int | None = None
    source_type: str
    source_id: str
    source_label: str = ""
    target_type: str
    target_id: str
    target_label: str = ""
    relation_type: str
    meta_json: dict[str, Any] = Field(default_factory=dict)
    updated_at: str | None = None


class LineageGraphResponse(BaseModel):
    nodes: list[LineageNode] = Field(default_factory=list)
    edges: list[LineageEdgeOut] = Field(default_factory=list)
    node_count: int = 0
    edge_count: int = 0
    filters: dict[str, Any] = Field(default_factory=dict)


class LineageRebuildResponse(BaseModel):
    success: bool = True
    edge_count: int = 0
    node_count: int = 0
    object_count: int = 0
    duration_ms: int = 0
    rebuilt_at: str | None = None


# ---------------------------------------------------------------------------
# 变更影响评估
# ---------------------------------------------------------------------------


class ImpactAssessmentRequest(BaseModel):
    node_type: str = Field(min_length=1)
    node_id: str = Field(min_length=1)
    column_name: str | None = None

    @field_validator("node_type")
    @classmethod
    def _normalize_node_type(cls, value: str) -> str:
        return str(value or "").strip().upper()


class AffectedNode(BaseModel):
    """受影响节点明细，同时携带通用 node_id 与分类型业务主键便于前端展示。"""

    node_type: str
    node_id: str
    label: str = ""
    obj_id: str | None = None
    obj_name: str | None = None
    pool_id: str | None = None
    pool_name: str | None = None
    pool_kind: str | None = None
    sub_id: str | None = None
    sub_name: str | None = None
    is_enabled: bool | None = None
    fav_id: str | None = None
    fav_name: str | None = None
    user_id: str | None = None
    domain_id: str | None = None
    datasource_id: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class ImpactAssessmentResponse(BaseModel):
    node_type: str
    node_id: str
    column_name: str | None = None
    risk_level: str = ImpactRiskLevel.LOW.value
    risk_reasons: list[str] = Field(default_factory=list)
    summary: str = ""
    total_affected: int = 0
    affected_objects: list[AffectedNode] = Field(default_factory=list)
    affected_pools: list[AffectedNode] = Field(default_factory=list)
    affected_field_pools: list[AffectedNode] = Field(default_factory=list)
    affected_formula_pools: list[AffectedNode] = Field(default_factory=list)
    affected_subscriptions: list[AffectedNode] = Field(default_factory=list)
    affected_favorites: list[AffectedNode] = Field(default_factory=list)
    affected_object_ids: list[str] = Field(default_factory=list)
    affected_pool_ids: list[str] = Field(default_factory=list)
    affected_field_pool_ids: list[str] = Field(default_factory=list)
    affected_formula_pool_ids: list[str] = Field(default_factory=list)
    affected_subscription_ids: list[str] = Field(default_factory=list)
    affected_favorite_ids: list[str] = Field(default_factory=list)
    affected_node_ids: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 自动巡检报告
# ---------------------------------------------------------------------------


class InspectionRunRequest(BaseModel):
    object_id: str | None = None
    datasource_id: str | None = None
    trigger_type: str = InspectionTriggerType.MANUAL.value

    @field_validator("trigger_type")
    @classmethod
    def _normalize_trigger_type(cls, value: str) -> str:
        text = str(value or "MANUAL").strip().upper()
        return text or "MANUAL"


class InspectionItemOut(BaseModel):
    item_id: int | None = None
    run_id: str
    object_id: str
    obj_name: str | None = None
    datasource_id: str | None = None
    dialect: str | None = None
    prev_status: str | None = None
    curr_status: str = HealthStatus.HEALTHY.value
    error_code: str = InspectionErrorCode.OK.value
    error_detail: str | None = None
    schema_snapshot_json: dict[str, Any] = Field(default_factory=dict)
    missing_columns: list[str] = Field(default_factory=list)
    type_diffs: list[dict[str, Any]] = Field(default_factory=list)
    affected_pools: list[dict[str, Any]] = Field(default_factory=list)
    affected_subscriptions: list[dict[str, Any]] = Field(default_factory=list)
    missing_columns_json: list[Any] = Field(default_factory=list)
    type_diffs_json: list[Any] = Field(default_factory=list)
    affected_pools_json: list[Any] = Field(default_factory=list)
    affected_subscriptions_json: list[Any] = Field(default_factory=list)
    latency_ms: int | None = None
    checked_at: str | None = None


class InspectionRunOut(BaseModel):
    run_id: str
    trigger_type: str = InspectionTriggerType.MANUAL.value
    triggered_by: str = ""
    total_objects: int = 0
    healthy_count: int = 0
    warning_count: int = 0
    broken_count: int = 0
    duration_ms: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    items: list[InspectionItemOut] = Field(default_factory=list)


class InspectionDialectSummary(BaseModel):
    dialect: str
    total_objects: int = 0
    healthy_count: int = 0
    warning_count: int = 0
    broken_count: int = 0
    objects: list[dict[str, Any]] = Field(default_factory=list)


class InspectionSummaryResponse(BaseModel):
    generated_at: str | None = None
    total_objects: int = 0
    healthy_count: int = 0
    warning_count: int = 0
    broken_count: int = 0
    last_run: InspectionRunOut | None = None
    dialects: dict[str, InspectionDialectSummary] = Field(default_factory=dict)
    by_dialect: dict[str, InspectionDialectSummary] = Field(default_factory=dict)
    objects: list[dict[str, Any]] = Field(default_factory=list)


class InspectionRunListResponse(BaseModel):
    runs: list[InspectionRunOut] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


# ---------------------------------------------------------------------------
# 治理告警通道
# ---------------------------------------------------------------------------


class AlertChannelCreate(BaseModel):
    channel_name: str = Field(min_length=1)
    channel_type: str = AlertChannelType.MOCK_WEBHOOK.value
    webhook_url: str | None = None
    sign_secret: str | None = None
    notify_on_broken: bool = True
    notify_on_recovery: bool = True
    is_enabled: bool = True

    @field_validator("channel_type")
    @classmethod
    def _normalize_channel_type(cls, value: str) -> str:
        return str(value or "mock_webhook").strip().lower() or "mock_webhook"


class AlertChannelUpdate(BaseModel):
    channel_name: str | None = None
    channel_type: str | None = None
    webhook_url: str | None = None
    sign_secret: str | None = None
    notify_on_broken: bool | None = None
    notify_on_recovery: bool | None = None
    is_enabled: bool | None = None


class AlertChannelOut(BaseModel):
    channel_id: str
    channel_name: str
    channel_type: str = AlertChannelType.MOCK_WEBHOOK.value
    webhook_url: str | None = MASKED_SECRET
    webhook_url_masked: str | None = MASKED_SECRET
    sign_secret: str | None = MASKED_SECRET
    sign_secret_masked: str | None = MASKED_SECRET
    has_webhook_url: bool = False
    has_sign_secret: bool = False
    notify_on_broken: bool = True
    notify_on_recovery: bool = True
    is_enabled: bool = True
    updated_at: str | None = None


class AlertChannelTestResponse(BaseModel):
    success: bool = False
    channel_id: str
    channel_type: str = AlertChannelType.MOCK_WEBHOOK.value
    status: str = "FAILED"
    message: str = ""
    error: str | None = None
