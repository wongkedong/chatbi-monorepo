"""Phase 6B RAG 治理模型：索引版本、离线评测、三元组导出与召回调试。

本模块仅定义 Pydantic 数据结构与枚举常量，不包含数据库或 ES 访问逻辑。
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------------------------------------------------------------------------
# 枚举与常量
# ---------------------------------------------------------------------------


class RagIndexStatus(str, Enum):
    BUILDING = "BUILDING"
    READY = "READY"
    FAILED = "FAILED"
    ARCHIVED = "ARCHIVED"


ALLOWED_RAG_INDEX_STATUSES = frozenset(item.value for item in RagIndexStatus)
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
DEFAULT_EMBEDDING_DIM = 512


# ---------------------------------------------------------------------------
# 索引版本
# ---------------------------------------------------------------------------


class RagVersionBuildRequest(BaseModel):
    """构建新版本向量索引的请求参数。"""

    model_config = ConfigDict(extra="ignore")

    version_id: str | None = None
    embedding_model: str = Field(default=DEFAULT_EMBEDDING_MODEL, min_length=1)
    embedding_dim: int | None = Field(default=None, ge=1, le=4096)
    bm25_weight: float = Field(default=0.4, ge=0.0)
    vector_weight: float = Field(default=0.6, ge=0.0)
    rrf_k: int = Field(default=60, ge=1)
    notes: str = ""

    @field_validator("embedding_model")
    @classmethod
    def _strip_model(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("embedding_model 不能为空")
        return text

    @field_validator("version_id")
    @classmethod
    def _strip_version_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None


class RagVersionOut(BaseModel):
    """向量索引版本详情。"""

    model_config = ConfigDict(from_attributes=True)

    version_id: str
    es_index_name: str
    embedding_model: str
    embedding_dim: int = DEFAULT_EMBEDDING_DIM
    bm25_weight: float = 0.4
    vector_weight: float = 0.6
    rrf_k: int = 60
    doc_count: int = 0
    status: str = "BUILDING"
    is_active: bool = False
    is_best: bool = False
    metrics_json: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = None
    created_by: str | None = None
    created_at: str | None = None


class RagVersionListResponse(BaseModel):
    """索引版本列表包装（供需要 total 的调用方复用）。"""

    items: list[RagVersionOut] = Field(default_factory=list)
    total: int = 0


# ---------------------------------------------------------------------------
# 召回离线评测
# ---------------------------------------------------------------------------


class RagEvalRunRequest(BaseModel):
    """发起召回离线评测的请求参数。"""

    model_config = ConfigDict(extra="ignore")

    version_id: str = Field(min_length=1)
    dataset_tag: str = "ALL"
    auto_mark_best: bool = False

    @field_validator("dataset_tag")
    @classmethod
    def _strip_tag(cls, value: str) -> str:
        text = str(value or "").strip()
        return text or "ALL"


class RagEvalItemOut(BaseModel):
    """单条评测用例的 Recall@K 明细。"""

    item_id: int
    eval_id: str
    case_id: str | None = None
    question: str = ""
    expected_pool_ids: list[str] = Field(default_factory=list)
    recalled_pool_ids: list[str] = Field(default_factory=list)
    hit_at_5: bool = False
    hit_at_10: bool = False
    reciprocal_rank: float = 0.0
    channel_breakdown_json: dict[str, Any] = Field(default_factory=dict)


class RagEvalRunOut(BaseModel):
    """召回离线评测报告汇总。"""

    eval_id: str
    version_id: str | None = None
    dataset_tag: str = "ALL"
    total_queries: int = 0
    recall_at_5: float = 0.0
    recall_at_10: float = 0.0
    mrr: float = 0.0
    ndcg_at_10: float = 0.0
    avg_latency_ms: float = 0.0
    triggered_by: str | None = None
    created_at: str | None = None


class RagEvalRunDetailOut(RagEvalRunOut):
    """含逐题明细的评测报告详情。"""

    items: list[RagEvalItemOut] = Field(default_factory=list)
    auto_mark_best_applied: bool = False


class RagEvalRunListResponse(BaseModel):
    """评测报告列表。"""

    items: list[RagEvalRunOut] = Field(default_factory=list)
    total: int = 0


# ---------------------------------------------------------------------------
# 对比学习三元组导出
# ---------------------------------------------------------------------------


class RagTripletExportRequest(BaseModel):
    """三元组导出参数（GET 查询参数或 JSON 入参复用）。"""

    model_config = ConfigDict(extra="ignore")

    version_id: str | None = None
    dataset_tag: str = "ALL"
    max_cases: int = Field(default=500, ge=1, le=10000)

    @field_validator("dataset_tag")
    @classmethod
    def _strip_tag(cls, value: str) -> str:
        text = str(value or "").strip()
        return text or "ALL"


class RagTripletOut(BaseModel):
    """脱敏后的对比学习三元组单行结构。"""

    model_config = ConfigDict(extra="ignore")

    query: str
    positive: str
    hard_negatives: list[str] = Field(default_factory=list)
    positive_pool_ids: list[str] = Field(default_factory=list)
    negative_pool_ids: list[str] = Field(default_factory=list)


class RagTripletExportResponse(BaseModel):
    """三元组导出摘要（流式导出时可用于响应头/预览）。"""

    filename: str = "embedding_triplets.jsonl"
    total: int = 0
    sample: list[RagTripletOut] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 在线召回调试
# ---------------------------------------------------------------------------


class RagDebugRecallRequest(BaseModel):
    """召回调试请求：可指定历史物理索引进行对比。"""

    model_config = ConfigDict(extra="ignore")

    question: str = Field(min_length=1)
    es_index_name: str | None = None
    top_k: int = Field(default=15, ge=1, le=100)
    bm25_weight: float | None = None
    vector_weight: float | None = None
    value_weight: float | None = None
    rrf_k: int | None = None

    @field_validator("question")
    @classmethod
    def _strip_question(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("question 不能为空")
        return text


class RagDebugRecallResponse(BaseModel):
    """三路召回 + RRF 融合 + 精排 + 图拓扑补全的诊断结果。"""

    question: str = ""
    es_index_name: str | None = None
    bm25_hits: list[dict[str, Any]] = Field(default_factory=list)
    vector_hits: list[dict[str, Any]] = Field(default_factory=list)
    value_hits: list[dict[str, Any]] = Field(default_factory=list)
    rrf_fused: list[dict[str, Any]] = Field(default_factory=list)
    reranked: list[dict[str, Any]] = Field(default_factory=list)
    graph_completed: list[dict[str, Any]] = Field(default_factory=list)
    relation_hints: list[str] = Field(default_factory=list)
    relation_hint: str = ""
    paths: list[list[str]] = Field(default_factory=list)
    final_results: list[dict[str, Any]] = Field(default_factory=list)
    recommended_pools: list[dict[str, Any]] = Field(default_factory=list)
    value_grounding: dict[str, Any] = Field(default_factory=dict)
    matched_domains: list[dict[str, Any]] = Field(default_factory=list)
    triggered_rules: list[dict[str, Any]] = Field(default_factory=list)
    matched_field_groups: list[dict[str, Any]] = Field(default_factory=list)
    filtered_noise_count: int = 0
    params: dict[str, Any] = Field(default_factory=dict)
    total_ms: float = 0.0


# 兼容常见命名别名，便于后续 Task 复用
IndexVersionBuildRequest = RagVersionBuildRequest
IndexVersionOut = RagVersionOut
RagIndexVersionOut = RagVersionOut
EmbeddingTripletOut = RagTripletOut
