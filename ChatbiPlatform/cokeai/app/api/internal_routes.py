"""cokeai 内部接口（内网鉴权：X-Internal-Token）。"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from app.config import get_settings
from app.observability import observe_llm_call, observe_llm_latency
from app.services import (
    chart_service,
    embedding_service,
    entity_service,
    llm_service,
    model_router,
    prompt_builder,
    recall_service,
    rewrite_service,
    summary_service,
)
from app.services.core_client import (
    CoreServiceClientError,
    fetch_meta_snapshot,
    fetch_pools_snapshot,
)

router = APIRouter(prefix="/internal/v1", tags=["internal"])


def verify_internal_token(
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
) -> None:
    """校验内网调用令牌，防止内部接口暴露给未授权调用方。"""
    settings = get_settings()
    provided = (x_internal_token or "").encode("utf-8")
    expected = settings.INTERNAL_TOKEN.encode("utf-8")
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="无效或缺失的 X-Internal-Token")


class ReloadRequest(BaseModel):
    domains: list[dict[str, Any]] | None = None
    pools: list[dict[str, Any]] | None = None
    broken_pools: list[dict[str, Any]] | None = None
    few_shots: list[dict[str, Any]] | None = None
    entities: list[dict[str, Any]] | None = None
    model_routes: list[dict[str, Any]] | None = None
    relations: list[dict[str, Any]] | None = None
    objects: list[dict[str, Any]] | None = None
    dictionaries: list[dict[str, Any]] | None = None
    master_value_sources: list[dict[str, Any]] | None = None
    master_aliases: list[dict[str, Any]] | None = None
    entity_relations: list[dict[str, Any]] | None = None
    field_groups: list[dict[str, Any]] | None = None
    business_rules: list[dict[str, Any]] | None = None
    active_es_alias: str | None = None
    rag_config: dict[str, Any] | None = None


class ReloadResponse(BaseModel):
    status: str = "ok"
    indexed_count: int


class ParseDslRequest(BaseModel):
    trace_id: str
    question: str = Field(min_length=1)
    top_k: int = Field(default=15, ge=1, le=100)
    previous_dsl: dict[str, Any] | str | None = None
    previous_question: str | None = None
    history_brief: Any = None
    force_model_version: str | None = None
    routing_key: str | None = None
    engine_mode: str = "DSL"
    sc_votes: int = Field(default=1, ge=1, le=9)

    @field_validator("engine_mode")
    @classmethod
    def _normalize_engine_mode(cls, value: Any) -> str:
        mode = str(value or "DSL").strip().upper()
        if mode == "AUTO":
            mode = "DSL"
        if mode not in {"DSL", "S2SQL"}:
            raise ValueError("engine_mode 仅支持 DSL / S2SQL")
        return mode


class ParseDslResponse(BaseModel):
    trace_id: str
    recalled_pools: list[dict[str, Any]]
    matched_domains: list[dict[str, Any]] = Field(default_factory=list)
    matched_few_shots: list[dict[str, Any]] = Field(default_factory=list)
    dsl: dict[str, Any]
    rewritten_question: str | None = None
    alternative_interpretations: list[dict[str, Any]] = Field(default_factory=list)
    llm_latency_ms: int
    intent_type: str = "NEW_QUERY"
    change_notes: list[str] = Field(default_factory=list)
    model_version: str = "base-27b"
    adapter_model_name: str = "base-27b"
    prompt_mode: str = "FULL"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    value_grounding: dict[str, Any] | None = None
    role_options: list[dict[str, Any]] = Field(default_factory=list)
    entity_value: str | None = None
    engine_mode: str = "DSL"
    sc_votes: int = 1
    parsed_s2sql: str | None = None
    corrected_s2sql: str | None = None
    sc_consensus_score: float | None = None
    rule_corrections: list[str] = Field(default_factory=list)
    triggered_rules: list[dict[str, Any]] = Field(default_factory=list)
    matched_field_groups: list[dict[str, Any]] = Field(default_factory=list)
    filtered_noise_count: int = 0
    recall_trace: dict[str, Any] = Field(default_factory=dict)


class PromptPreviewRequest(BaseModel):
    question: str = Field(min_length=1)
    previous_dsl: dict[str, Any] | str | None = None
    prompt_mode: str = "FULL"
    top_k: int = Field(default=15, ge=1, le=100)


class PromptPreviewResponse(BaseModel):
    system_prompt: str
    user_prompt: str
    estimated_tokens: int
    prompt_mode: str = "FULL"
    triggered_rules: list[dict[str, Any]] = Field(default_factory=list)
    matched_field_groups: list[dict[str, Any]] = Field(default_factory=list)
    filtered_noise_count: int = 0


class EntityGroundRequest(BaseModel):
    entity_index_key: str = Field(min_length=1)
    raw_value: str = ""
    top_k: int = Field(default=5, ge=1, le=50)


class EntityCandidate(BaseModel):
    code: str
    name: str
    score: float


class EntityGroundResponse(BaseModel):
    match_status: Literal["EXACT_MATCH", "AMBIGUOUS", "NOT_FOUND"]
    resolved_code: str | None = None
    resolved_name: str | None = None
    candidates: list[EntityCandidate] = Field(default_factory=list)


class NlgStreamRequest(BaseModel):
    trace_id: str
    question: str
    caliber_card: dict[str, Any] = Field(default_factory=dict)
    columns: list[str] = Field(default_factory=list)
    rows_preview: list[Any] = Field(default_factory=list)


class SummaryStreamRequest(BaseModel):
    """受控 NLG 流式总结入参：仅脱敏回译后的 Fact Pack，不接收任何数据库连接信息。"""

    fact_pack: dict[str, Any] = Field(default_factory=dict)
    model_version: str | None = None
    correction_feedback: str | list[str] | None = None


class ChartRecommendRequest(BaseModel):
    question: str = ""
    columns: list[str] = Field(default_factory=list)
    rows: list[Any] = Field(default_factory=list)
    rows_preview: list[Any] | None = None
    caliber_card: dict[str, Any] = Field(default_factory=dict)


class GenerateAnalysisCodeRequest(BaseModel):
    objective: str = ""
    question: str = ""
    columns: list[str] = Field(default_factory=list)
    rows_preview: list[Any] = Field(default_factory=list)


class GenerateAnalysisCodeResponse(BaseModel):
    code: str
    analysis_code: str
    language: str = "python"


class RagEncodeRequest(BaseModel):
    texts: list[str] = Field(default_factory=list)
    model_name: str | None = None


class RagEncodeResponse(BaseModel):
    vectors: list[list[float]]
    dim: int
    model_name: str


class RagDebugRecallRequest(BaseModel):
    question: str = Field(min_length=1)
    es_index_name: str | None = None
    top_k: int = Field(default=15, ge=1, le=100)
    bm25_weight: float | None = None
    vector_weight: float | None = None
    value_weight: float | None = None
    rrf_k: int | None = None


class RagDebugRecallResponse(BaseModel):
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
    recall_trace: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    total_ms: float = 0.0


@router.post(
    "/index/reload",
    response_model=ReloadResponse,
    dependencies=[Depends(verify_internal_token)],
)
async def reload_index(payload: ReloadRequest) -> ReloadResponse:
    """刷新内存快照索引并同步实体索引；全量为空时主动向 cokecatalog 回拉语义字段快照。"""
    domains = payload.domains or []
    pools = payload.pools or []
    broken_pools = payload.broken_pools or []
    few_shots = payload.few_shots or []
    entities = payload.entities or []
    relations = payload.relations or []
    objects = payload.objects or []
    dictionaries = payload.dictionaries or []
    master_value_sources = payload.master_value_sources or []
    master_aliases = payload.master_aliases or []
    entity_relations = payload.entity_relations or []
    field_groups = payload.field_groups or []
    business_rules = payload.business_rules or []
    active_es_alias = payload.active_es_alias
    rag_config = payload.rag_config or {}
    model_routes = payload.model_routes
    should_fetch_pools = not (
        domains or pools or few_shots or entities or field_groups or business_rules
    )
    sync_entity_index = payload.entities is not None

    if should_fetch_pools:
        try:
            snapshot = await fetch_meta_snapshot()
            domains = snapshot.get("domains") or []
            pools = snapshot.get("pools") or []
            broken_pools = snapshot.get("broken_pools") or []
            few_shots = snapshot.get("few_shots") or []
            entities = snapshot.get("entities") or []
            relations = snapshot.get("relations") or []
            objects = snapshot.get("objects") or []
            dictionaries = snapshot.get("dictionaries") or []
            master_value_sources = snapshot.get("master_value_sources") or []
            master_aliases = snapshot.get("master_aliases") or []
            entity_relations = snapshot.get("entity_relations") or []
            field_groups = snapshot.get("field_groups") or []
            business_rules = snapshot.get("business_rules") or []
            active_es_alias = snapshot.get("active_es_alias") or active_es_alias
            if not rag_config:
                rag_config = snapshot.get("rag_config") or {}
            if model_routes is None:
                model_routes = snapshot.get("model_routes") or []
            sync_entity_index = True
        except CoreServiceClientError:
            try:
                pools = await fetch_pools_snapshot()
            except CoreServiceClientError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            domains = []
            broken_pools = []
            few_shots = []
            entities = []
            relations = []
            objects = []
            dictionaries = []
            master_value_sources = []
            master_aliases = []
            entity_relations = []
            field_groups = []
            business_rules = []
            sync_entity_index = False

    if model_routes is not None:
        model_router.reload_routes(model_routes)
    elif should_fetch_pools:
        model_router.reload_routes([])

    indexed_count = recall_service.reload_snapshot(
        domains=domains,
        pools=pools,
        broken_pools=broken_pools,
        few_shots=few_shots,
        entities=entities if sync_entity_index else [],
        relations=relations,
        objects=objects,
        active_es_alias=active_es_alias,
        rag_config=rag_config,
        dictionaries=dictionaries,
        master_value_sources=master_value_sources,
        master_aliases=master_aliases,
        entity_relations=entity_relations,
        field_groups=field_groups,
        business_rules=business_rules,
    )
    if sync_entity_index:
        try:
            await entity_service.sync_entities(entities)
        except entity_service.EntityServiceError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ReloadResponse(status="ok", indexed_count=indexed_count)


@router.post(
    "/rag/encode",
    response_model=RagEncodeResponse,
    dependencies=[Depends(verify_internal_token)],
)
def rag_encode(payload: RagEncodeRequest) -> RagEncodeResponse:
    """三轨 Embedding 编码接口：返回 L2 归一化向量、维度与实际模型名。"""
    try:
        vectors, dim, model_name = embedding_service.encode(
            payload.texts,
            model_name=payload.model_name,
        )
    except embedding_service.EmbeddingServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return RagEncodeResponse(vectors=vectors, dim=dim, model_name=model_name)


@router.post(
    "/rag/debug-recall",
    response_model=RagDebugRecallResponse,
    dependencies=[Depends(verify_internal_token)],
)
def rag_debug_recall(payload: RagDebugRecallRequest) -> RagDebugRecallResponse:
    """三路混合召回 + RRF + Rerank + 图补全在线调试接口。"""
    try:
        result = recall_service.debug_recall(
            payload.question,
            es_index_name=payload.es_index_name,
            top_k=payload.top_k,
            bm25_weight=payload.bm25_weight,
            vector_weight=payload.vector_weight,
            value_weight=payload.value_weight,
            rrf_k=payload.rrf_k,
        )
    except recall_service.RecallError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"召回调试失败：{exc}") from exc
    return RagDebugRecallResponse(**result)


@router.post(
    "/semantic/parse-dsl",
    response_model=ParseDslResponse,
    dependencies=[Depends(verify_internal_token)],
)
async def parse_dsl(payload: ParseDslRequest) -> ParseDslResponse:
    """业务域识别 + 语义字段加权召回 + 动态 Few-Shot + 受控 QueryDSL 语义解析。"""
    question = payload.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="question 不能为空")

    rewrite_result = await rewrite_service.rewrite_question(
        question,
        previous_dsl=payload.previous_dsl,
        previous_question=payload.previous_question,
        history_brief=payload.history_brief,
    )
    rewritten_question = str(rewrite_result.rewritten_question or "").strip() or question
    effective_question = (
        rewritten_question
        if str(rewrite_result.intent_type or "").upper() == "MODIFY_PREVIOUS"
        else question
    )
    matched_domains = recall_service.match_domains(effective_question)
    recall_context = recall_service.recall_with_context(
        effective_question, top_k=payload.top_k, domains=matched_domains
    )
    recalled_pools = recall_context.get("pools") or []
    matched_few_shots = recall_service.recall_few_shots(
        effective_question, domains=matched_domains, top_k=3
    )
    started = time.perf_counter()
    result = await llm_service.parse_dsl_with_intent(
        question,
        recalled_pools,
        domains=matched_domains,
        few_shots=matched_few_shots,
        previous_dsl=payload.previous_dsl,
        previous_question=payload.previous_question,
        history_brief=payload.history_brief,
        force_model_version=payload.force_model_version,
        routing_key=payload.routing_key or payload.trace_id,
        engine_mode=payload.engine_mode,
        sc_votes=payload.sc_votes,
        _rewrite_result=rewrite_result,
        triggered_rules=recall_context.get("triggered_rules") or [],
        matched_field_groups=recall_context.get("matched_field_groups") or [],
        filtered_noise_count=int(recall_context.get("filtered_noise_count") or 0),
        recall_trace=recall_context.get("recall_trace") or {},
    )
    elapsed = time.perf_counter() - started
    llm_latency_ms = int(elapsed * 1000)
    observe_llm_latency(elapsed)
    observe_llm_call(
        model_version=result.model_version,
        prompt_mode=result.prompt_mode,
        status="success",
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        latency_seconds=elapsed,
    )
    return ParseDslResponse(
        trace_id=payload.trace_id,
        recalled_pools=recalled_pools,
        matched_domains=matched_domains,
        matched_few_shots=matched_few_shots,
        dsl=result.dsl.model_dump(mode="json"),
        rewritten_question=result.rewritten_question or rewritten_question,
        alternative_interpretations=[
            alt.model_dump(mode="json")
            for alt in result.alternative_interpretations
        ],
        llm_latency_ms=llm_latency_ms,
        intent_type=result.intent_type,
        change_notes=list(result.change_notes),
        model_version=result.model_version,
        adapter_model_name=result.adapter_model_name,
        prompt_mode=result.prompt_mode,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        value_grounding=(
            result.value_grounding.model_dump(mode="json")
            if result.value_grounding is not None
            else None
        ),
        role_options=[
            option.model_dump(mode="json") if hasattr(option, "model_dump") else dict(option)
            for option in result.role_options
        ],
        entity_value=result.entity_value,
        engine_mode=result.engine_mode,
        sc_votes=result.sc_votes,
        parsed_s2sql=result.parsed_s2sql,
        corrected_s2sql=result.corrected_s2sql,
        sc_consensus_score=result.sc_consensus_score,
        rule_corrections=list(result.rule_corrections),
        triggered_rules=list(result.triggered_rules),
        matched_field_groups=list(result.matched_field_groups),
        filtered_noise_count=int(result.filtered_noise_count),
        recall_trace=dict(result.recall_trace or {}),
    )


@router.post(
    "/prompt/preview",
    response_model=PromptPreviewResponse,
    dependencies=[Depends(verify_internal_token)],
)
async def preview_prompt(payload: PromptPreviewRequest) -> PromptPreviewResponse:
    """返回与线上推理一致的 system_prompt / user_prompt（供微调 JSONL 导出）。"""
    try:
        preview = prompt_builder.build_prompt_for_question(
            payload.question,
            previous_dsl=payload.previous_dsl,
            prompt_mode=payload.prompt_mode,
            top_k=payload.top_k,
        )
    except prompt_builder.PromptBuilderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PromptPreviewResponse(
        system_prompt=str(preview.get("system_prompt") or ""),
        user_prompt=str(preview.get("user_prompt") or ""),
        estimated_tokens=int(preview.get("estimated_tokens") or 0),
        prompt_mode=str(preview.get("prompt_mode") or "FULL"),
        triggered_rules=list(preview.get("triggered_rules") or []),
        matched_field_groups=list(preview.get("matched_field_groups") or []),
        filtered_noise_count=int(preview.get("filtered_noise_count") or 0),
    )


@router.post(
    "/entity/ground",
    response_model=EntityGroundResponse,
    dependencies=[Depends(verify_internal_token)],
)
async def ground_entity(payload: EntityGroundRequest) -> EntityGroundResponse:
    """高基数实体值对齐：EXACT_MATCH / AMBIGUOUS / NOT_FOUND。"""
    try:
        result = await entity_service.ground_entity(
            payload.entity_index_key, payload.raw_value, payload.top_k
        )
    except entity_service.EntityServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return EntityGroundResponse(**result)


@router.post(
    "/semantic/nlg-stream",
    dependencies=[Depends(verify_internal_token)],
)
async def nlg_stream(payload: NlgStreamRequest) -> StreamingResponse:
    """流式 NLG 解读：SSE 推送 data: {"delta": "..."} 直至 data: [DONE]。"""

    async def event_generator():
        started = time.perf_counter()
        try:
            async for delta in llm_service.stream_nlg_summary(
                payload.question,
                caliber_card=payload.caliber_card,
                columns=payload.columns,
                rows_preview=payload.rows_preview,
            ):
                if not delta:
                    continue
                data = json.dumps({"delta": delta}, ensure_ascii=False)
                yield f"data: {data}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            observe_llm_latency(time.perf_counter() - started)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post(
    "/summary/stream",
    dependencies=[Depends(verify_internal_token)],
)
async def summary_stream(payload: SummaryStreamRequest) -> StreamingResponse:
    """受控 NLG 流式总结：基于 Fact Pack 逐句 SSE 推送，严格零数据库/零 Redis。"""

    async def event_generator():
        started = time.perf_counter()
        try:
            async for delta in summary_service.stream_summary(
                payload.fact_pack,
                model_version=payload.model_version,
                correction_feedback=payload.correction_feedback,
            ):
                if not delta:
                    continue
                data = json.dumps({"delta": delta}, ensure_ascii=False)
                yield f"data: {data}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            observe_llm_latency(time.perf_counter() - started)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post(
    "/chart/recommend",
    dependencies=[Depends(verify_internal_token)],
)
async def chart_recommend(payload: ChartRecommendRequest) -> dict[str, Any]:
    """确定性规则图表推荐（可选 27B 标题润色）。"""
    rows = payload.rows if payload.rows else list(payload.rows_preview or [])
    return await chart_service.recommend_chart_async(
        question=payload.question,
        columns=payload.columns,
        rows=rows,
        caliber_card=payload.caliber_card,
    )


@router.post(
    "/semantic/generate-analysis-code",
    response_model=GenerateAnalysisCodeResponse,
    dependencies=[Depends(verify_internal_token)],
)
async def generate_analysis_code(
    payload: GenerateAnalysisCodeRequest,
) -> GenerateAnalysisCodeResponse:
    """基于脱敏数据预览与归因目标生成受限沙箱可执行的 analyze(df) 脚本。"""
    objective = (payload.objective or payload.question or "").strip()
    if not objective:
        raise HTTPException(status_code=400, detail="objective 不能为空")
    code = await llm_service.generate_analysis_code(
        objective, rows_preview=payload.rows_preview, columns=payload.columns
    )
    return GenerateAnalysisCodeResponse(code=code, analysis_code=code, language="python")
