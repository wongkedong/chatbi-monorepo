"""Phase 3B-2 ModelOps 模型：标注校验、黄金集、评测报告、路由与 AB 指标。

本模块仅定义 Pydantic 数据结构与枚举常量，不包含数据库访问逻辑。
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------


class PromptMode(str, Enum):
    FULL = "FULL"
    COMPACT_LORA = "COMPACT_LORA"


class AnnotationStatus(str, Enum):
    UNREVIEWED = "UNREVIEWED"
    APPROVED = "APPROVED"
    CORRECTED = "CORRECTED"
    IGNORED = "IGNORED"


class GoldenSplit(str, Enum):
    TRAIN = "TRAIN"
    EVAL = "EVAL"


class GoldenStatus(str, Enum):
    DRAFT = "DRAFT"
    VERIFIED = "VERIFIED"
    ARCHIVED = "ARCHIVED"


class ExportFormat(str, Enum):
    OPENAI = "openai"
    SHAREGPT = "sharegpt"


ALLOWED_PROMPT_MODES = frozenset(item.value for item in PromptMode)
ALLOWED_ANNOTATION_STATUSES = frozenset(item.value for item in AnnotationStatus)
ALLOWED_GOLDEN_SPLITS = frozenset(item.value for item in GoldenSplit)
ALLOWED_GOLDEN_STATUSES = frozenset(item.value for item in GoldenStatus)
ALLOWED_EXPORT_FORMATS = frozenset(item.value for item in ExportFormat)


# ---------------------------------------------------------------------------
# 在线 Bad Case 校正与干跑校验
# ---------------------------------------------------------------------------


class ValidateDslRequest(BaseModel):
    """DSL 干跑校验入参：未传 dsl_json 时使用审计日志中的修正/原始 DSL。"""

    dsl_json: dict[str, Any] | str | None = None
    sample_user: str = "admin"


class DslDryRunResponse(BaseModel):
    """DSL 干跑校验结果（绝不执行、绝不修改业务数仓）。"""

    valid: bool
    compiled_sql: str | None = None
    dialect: str | None = None
    datasource_id: str | None = None
    error: str | None = None


class AnnotateAuditRequest(BaseModel):
    """审计日志标注与一键沉淀入参。"""

    annotation_status: AnnotationStatus = AnnotationStatus.CORRECTED
    corrected_dsl_json: dict[str, Any] | str | None = None
    promote_to_golden: bool = False
    promote_to_few_shot: bool = False
    domain_id: str | None = None
    split: GoldenSplit = GoldenSplit.TRAIN
    tags: list[str] = Field(default_factory=list)
    shot_id: str | None = None
    note: str | None = None


class AnnotateAuditResponse(BaseModel):
    """审计日志标注结果。"""

    audit_id: int
    annotation_status: str
    annotated_by: str
    annotated_at: str | None = None
    corrected_dsl_json: dict[str, Any] | None = None
    golden_case: "GoldenCaseOut | None" = None
    golden_case_id: str | None = None
    few_shot_id: str | None = None
    few_shot_created: bool = False


# ---------------------------------------------------------------------------
# 黄金标注集
# ---------------------------------------------------------------------------


class GoldenCaseBase(BaseModel):
    model_config = ConfigDict(extra="ignore")

    domain_id: str = "dom_product"
    question: str = Field(min_length=1)
    previous_dsl_json: dict[str, Any] | None = None
    expected_dsl_json: dict[str, Any]
    tags: list[str] = Field(default_factory=list)
    split: GoldenSplit = GoldenSplit.TRAIN
    status: GoldenStatus = GoldenStatus.DRAFT


class GoldenCaseCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    domain_id: str = "dom_product"
    question: str = Field(min_length=1)
    previous_dsl_json: dict[str, Any] | None = None
    expected_dsl_json: dict[str, Any]
    source_audit_id: int | None = None
    tags: list[str] = Field(default_factory=list)
    split: GoldenSplit = GoldenSplit.TRAIN
    status: GoldenStatus = GoldenStatus.VERIFIED

    @field_validator("domain_id")
    @classmethod
    def _strip_domain(cls, value: str) -> str:
        text = str(value or "").strip()
        return text or "dom_product"

    @field_validator("question")
    @classmethod
    def _strip_question(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("question 不能为空")
        return text

    @field_validator("tags")
    @classmethod
    def _normalize_tags(cls, value: list[str]) -> list[str]:
        result: list[str] = []
        for item in value or []:
            text = str(item).strip()
            if text and text not in result:
                result.append(text)
        return result


class GoldenCaseUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    domain_id: str | None = None
    question: str | None = None
    previous_dsl_json: dict[str, Any] | None = None
    expected_dsl_json: dict[str, Any] | None = None
    tags: list[str] | None = None
    split: GoldenSplit | None = None
    status: GoldenStatus | None = None


class GoldenCaseOut(BaseModel):
    case_id: str
    domain_id: str
    question: str
    previous_dsl_json: dict[str, Any] | None = None
    expected_dsl_json: dict[str, Any]
    source_audit_id: int | None = None
    tags: list[str] = Field(default_factory=list)
    split: str
    status: str
    created_by: str = ""
    created_at: str | None = None
    updated_at: str | None = None


class GoldenCaseListResponse(BaseModel):
    items: list[GoldenCaseOut]
    total: int


# ---------------------------------------------------------------------------
# 离线回归评测报告（供 Task 3 评测引擎复用）
# ---------------------------------------------------------------------------


class EvalRunRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    run_name: str = ""
    model_version: str = "base-27b"
    prompt_mode: PromptMode = PromptMode.FULL
    engine_mode: str = "DSL"
    sc_votes: int = Field(default=1, ge=1, le=9)
    domain_id: str | None = None
    split: GoldenSplit | None = GoldenSplit.EVAL

    @field_validator("engine_mode")
    @classmethod
    def _validate_engine_mode(cls, value: str) -> str:
        mode = str(value or "DSL").strip().upper()
        if mode not in {"DSL", "S2SQL", "AUTO"}:
            raise ValueError("engine_mode 仅支持 DSL / S2SQL / AUTO")
        return mode


class EvalItemOut(BaseModel):
    item_id: int
    eval_id: str
    case_id: str | None = None
    question: str = ""
    predicted_dsl_json: dict[str, Any] | None = None
    expected_dsl_json: dict[str, Any] | None = None
    dsl_exact_match: bool = False
    dsl_semantic_equiv: bool = False
    sql_compile_ok: bool = False
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    diff_summary: str = ""


class EvalRunOut(BaseModel):
    eval_id: str
    run_name: str = ""
    model_version: str
    prompt_mode: str
    engine_mode: str = "DSL"
    sc_votes: int = 1
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    sc_consensus_score: float | None = None
    domain_id: str | None = None
    split: str | None = None
    total_cases: int = 0
    dsl_exact_match_count: int = 0
    dsl_equiv_count: int = 0
    sql_compile_pass_count: int = 0
    avg_latency_ms: float = 0.0
    avg_prompt_tokens: float = 0.0
    dsl_equiv_rate: float = 0.0
    sql_compile_pass_rate: float = 0.0
    created_by: str = ""
    created_at: str | None = None
    finished_at: str | None = None


class EvalRunDetailOut(EvalRunOut):
    items: list[EvalItemOut] = Field(default_factory=list)


class EvalRunListResponse(BaseModel):
    items: list[EvalRunOut]
    total: int


# ---------------------------------------------------------------------------
# 多版本 / LoRA 模型路由策略（供 Task 2 / Task 3 复用）
# ---------------------------------------------------------------------------


class ModelRouteBase(BaseModel):
    model_config = ConfigDict(extra="ignore")

    display_name: str = Field(min_length=1)
    adapter_model_name: str = Field(min_length=1)
    prompt_mode: PromptMode = PromptMode.FULL
    traffic_weight: int = Field(default=0, ge=0, le=100)
    domain_pinning: list[str] = Field(default_factory=list)
    is_fallback: bool = False
    is_enabled: bool = True
    description: str = ""
    engine_mode: str = "DSL"
    sc_votes: int = Field(default=1, ge=1, le=9)
    summary_model_version: str | None = None
    summary_enabled: bool = True

    @field_validator("engine_mode")
    @classmethod
    def _check_engine_mode(cls, value: str) -> str:
        text = str(value or "DSL").strip().upper()
        if text not in {"DSL", "S2SQL", "AUTO"}:
            raise ValueError("engine_mode 仅支持 DSL / S2SQL / AUTO")
        return text

    @field_validator("summary_model_version")
    @classmethod
    def _check_summary_model_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        if len(text) > 128:
            raise ValueError("summary_model_version 长度不能超过 128")
        return text


class ModelRouteCreate(ModelRouteBase):
    route_id: str = Field(min_length=1)


class ModelRouteUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    display_name: str | None = None
    adapter_model_name: str | None = None
    prompt_mode: PromptMode | None = None
    traffic_weight: int | None = Field(default=None, ge=0, le=100)
    domain_pinning: list[str] | None = None
    is_fallback: bool | None = None
    is_enabled: bool | None = None
    description: str | None = None
    engine_mode: str | None = None
    sc_votes: int | None = Field(default=None, ge=1, le=9)
    summary_model_version: str | None = None
    summary_enabled: bool | None = None

    @field_validator("engine_mode")
    @classmethod
    def _check_engine_mode(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip().upper()
        if text not in {"DSL", "S2SQL", "AUTO"}:
            raise ValueError("engine_mode 仅支持 DSL / S2SQL / AUTO")
        return text

    @field_validator("summary_model_version")
    @classmethod
    def _check_summary_model_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        if len(text) > 128:
            raise ValueError("summary_model_version 长度不能超过 128")
        return text


class ModelRouteOut(BaseModel):
    route_id: str
    display_name: str
    adapter_model_name: str
    prompt_mode: str
    traffic_weight: int
    domain_pinning: list[str] = Field(default_factory=list)
    is_fallback: bool = False
    is_enabled: bool = True
    description: str = ""
    engine_mode: str = "DSL"
    sc_votes: int = 1
    summary_model_version: str | None = None
    summary_enabled: bool = True
    created_at: str | None = None
    updated_at: str | None = None


# ---------------------------------------------------------------------------
# AB 指标聚合（供 Task 3 复用）
# ---------------------------------------------------------------------------


class AbMetricRow(BaseModel):
    model_version: str
    prompt_mode: str
    engine_mode: str = "DSL"
    sc_votes: int = 1
    request_count: int = 0
    success_count: int = 0
    success_rate: float = 0.0
    feedback_total: int = 0
    like_count: int = 0
    like_rate: float = 0.0
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    avg_latency_ms: float = 0.0
    avg_prompt_tokens: float = 0.0
    avg_completion_tokens: float = 0.0
    prompt_token_saving_rate: float = 0.0


class AbMetricsResponse(BaseModel):
    days: int = 7
    domain_id: str | None = None
    baseline_version: str = "base-27b"
    rows: list[AbMetricRow] = Field(default_factory=list)


AnnotateAuditResponse.model_rebuild()
