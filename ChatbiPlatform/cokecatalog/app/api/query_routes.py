"""问数、反馈、用户与审计日志 API 路由（含 SSE 流式问数）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.models.meta import (
    AskRequest,
    AskResponse,
    AuditLogItem,
    FeedbackRequest,
    FeedbackResponse,
    RerunDslRequest,
    UserInfo,
)
from app.models.query import (
    ExecuteRequest,
    ExecuteResponse,
    ParseRequest,
    ParseResponse,
)
from app.security.auth import AuthUser, get_current_user, require_admin
from app.services import meta_service, query_orchestrator
from app.services.query_orchestrator import (
    FeedbackNotFoundError,
    FeedbackValidationError,
    ParseArtifactForbiddenError,
    ParseArtifactNotExecutableError,
    ParseArtifactNotFoundError,
    ask,
    list_audit_logs,
    list_users,
    update_feedback,
)
from app.services.s2sql_translator import S2SQLTranslationError
from app.services.sql_compiler import CompileError
from app.services.sql_router import RoutingError

router = APIRouter(prefix="/api/v1", tags=["query"])

_TERM_ADDITIVITY_HINTS = {
    "SEMI_ADDITIVE_LAST": "半可加时点指标 · 默认取最新交易日",
    "SEMI_ADDITIVE_AVG": "半可加均值指标 · 默认取最新交易日",
    "NON_ADDITIVE": "不可加指标 · 按口径直接计算",
    "ADDITIVE": "可加指标 · 支持聚合汇总",
}


def _suggest_term_hint(pool: dict[str, Any]) -> str:
    pool_kind = str(pool.get("pool_kind") or "BASE").upper()
    if pool_kind == "FORMULA":
        desc = str(pool.get("pool_desc") or "").strip()
        if desc:
            return f"衍生公式 · {desc}"
        expr = str(pool.get("formula_expr") or "").strip()
        return f"衍生公式 · {expr or pool.get('pool_name') or pool.get('pool_id')}"
    if bool(pool.get("is_time_axis")):
        return "时间轴字段 · 用于时间范围与水位线对齐"
    additivity = str(pool.get("additivity") or "ADDITIVE").upper()
    return _TERM_ADDITIVITY_HINTS.get(additivity, "指标字段 · 支持筛选与聚合")


def _suggest_match_score(pool: dict[str, Any], keyword: str) -> int | None:
    if not keyword:
        return 0
    label = str(pool.get("pool_name") or "").strip().lower()
    synonyms = [
        str(item).strip().lower()
        for item in (pool.get("synonyms") or [])
        if str(item).strip()
    ]
    pool_id = str(pool.get("pool_id") or "").strip().lower()
    domain_name = str(pool.get("domain_name") or "").strip().lower()
    if label == keyword:
        return 0
    if label.startswith(keyword):
        return 1
    if keyword in label:
        return 2
    if any(synonym == keyword for synonym in synonyms):
        return 3
    if any(keyword in synonym for synonym in synonyms):
        return 4
    if keyword in pool_id:
        return 5
    if keyword in domain_name:
        return 6
    return None


def _resolve_question(payload: Any) -> str:
    question = str(getattr(payload, "question", "") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="question 不能为空")
    return question


def _format_sse(event_name: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False, default=str)
    return f"event: {event_name}\ndata: {data}\n\n"


@router.post("/query/ask", response_model=AskResponse)
async def ask_query(
    payload: AskRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> AskResponse:
    question = _resolve_question(payload)
    return await ask(
        question,
        current_user,
        session_id=payload.session_id,
        force_model_version=payload.force_model_version,
        routing_key=payload.routing_key,
        force_engine_mode=payload.force_engine_mode,
        force_sc_votes=payload.force_sc_votes,
    )


@router.post("/query/parse", response_model=ParseResponse)
async def parse_query_two_stage(
    payload: ParseRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> ParseResponse:
    """两段式第一阶段：只解析并持久化候选 SQL/白盒口径，不执行数仓查询。"""
    question = _resolve_question(payload)
    try:
        result = await query_orchestrator.parse_query(
            question,
            current_user,
            session_id=payload.session_id,
            force_model_version=payload.force_model_version,
            routing_key=payload.routing_key,
            force_engine_mode=payload.force_engine_mode,
            force_sc_votes=payload.force_sc_votes,
        )
    except (RoutingError, CompileError, S2SQLTranslationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ParseResponse(**result)


@router.post("/query/execute", response_model=ExecuteResponse)
async def execute_query_two_stage(
    payload: ExecuteRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> ExecuteResponse:
    """两段式第二阶段：凭 query_id + parse_id 校验归属后执行持久化安全物理 SQL。"""
    try:
        result = await query_orchestrator.execute_parse_artifact(
            payload.query_id,
            payload.parse_id,
            current_user,
        )
    except ParseArtifactForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ParseArtifactNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ParseArtifactNotExecutableError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ExecuteResponse(**result)


@router.get("/query/suggest-terms")
def suggest_terms(
    q: str = Query(default=""),
    limit: int = Query(default=15, ge=1),
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """输入框 `/` 快捷联想：仅返回当前用户可见且未熔断的健康指标/公式语义字段。"""
    capped_limit = min(int(limit), 30)
    keyword = str(q or "").strip().lower()
    pools = meta_service.list_active_healthy_pools()
    scored: list[tuple[int, str, str, dict[str, Any]]] = []
    for pool in pools:
        score = _suggest_match_score(pool, keyword)
        if score is None:
            continue
        pool_kind = str(pool.get("pool_kind") or "BASE").upper()
        item = {
            "term_type": "FORMULA" if pool_kind == "FORMULA" else "METRIC",
            "label": str(pool.get("pool_name") or pool.get("pool_id") or ""),
            "pool_id": str(pool.get("pool_id") or ""),
            "domain_name": str(pool.get("domain_name") or pool.get("domain_id") or ""),
            "hint": _suggest_term_hint(pool),
        }
        scored.append((score, item["label"], item["pool_id"], item))
    scored.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    return {"items": [entry[3] for entry in scored[:capped_limit]]}


@router.post("/query/ask/stream")
async def ask_query_stream(
    payload: AskRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> StreamingResponse:
    question = _resolve_question(payload)

    async def event_generator():
        async for event_name, data in query_orchestrator.stream_ask_events(
            question,
            current_user,
            session_id=payload.session_id,
            force_model_version=payload.force_model_version,
            routing_key=payload.routing_key,
            force_engine_mode=payload.force_engine_mode,
            force_sc_votes=payload.force_sc_votes,
        ):
            yield _format_sse(event_name, data)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/query/rerun-dsl")
async def rerun_query_dsl(
    payload: RerunDslRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> StreamingResponse:
    """免 LLM 确定性重查：直接按传入 DSL 路由 -> 编译（强注入 RLS）-> 执行。"""

    async def event_generator():
        async for event_name, data in query_orchestrator.stream_rerun_events(
            payload.dsl,
            user_id=current_user,
            source_trace_id=payload.source_trace_id,
            reason=payload.reason,
            session_id=payload.session_id,
        ):
            yield _format_sse(event_name, data)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/query/feedback", response_model=FeedbackResponse)
def submit_feedback(
    payload: FeedbackRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> FeedbackResponse:
    try:
        result = update_feedback(payload.trace_id, payload.feedback)
    except FeedbackNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FeedbackValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return FeedbackResponse(**result)


@router.get("/users", response_model=list[UserInfo])
def get_users(current_user: AuthUser = Depends(get_current_user)) -> list[dict]:
    return list_users()


@router.get("/audit/logs", response_model=list[AuditLogItem])
def get_audit_logs(
    limit: int = Query(default=20, ge=1, le=100),
    current_user: AuthUser = Depends(require_admin),
) -> list[dict]:
    return list_audit_logs(limit=limit)
