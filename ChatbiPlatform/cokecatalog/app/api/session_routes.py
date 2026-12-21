"""多轮会话 API：创建/列出会话、轮次历史、上下文重置与指定轮次回溯。"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel

from app.models.session import SessionBatchRequest, SessionUpdateRequest
from app.security.auth import AuthUser, get_current_user
from app.services import session_service
from app.services.session_service import (
    SessionNotFoundError,
    SessionOwnershipError,
    SessionValidationError,
)

router = APIRouter(prefix="/api/v1", tags=["sessions"])


class SessionCreateRequest(BaseModel):
    title: str | None = None


def _call(service_func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return service_func(*args, **kwargs)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SessionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _session_response(session: dict[str, Any], **extra: Any) -> dict[str, Any]:
    turns = session.get("turns") or []
    turn_count = session.get("turn_count")
    if turn_count is None:
        turn_count = len(turns)
    payload = {
        "session_id": session["session_id"],
        "user_id": session.get("user_id"),
        "title": session.get("title") or "新对话",
        "active_dsl": session.get("active_dsl"),
        "active_question": session.get("active_question"),
        "active_turn_index": session.get("active_turn_index"),
        "turns": turns,
        "turn_count": int(turn_count or 0),
        "first_question": session.get("first_question"),
        "is_archived": bool(session.get("is_archived")),
        "archived_at": session.get("archived_at"),
        "is_pinned": bool(session.get("is_pinned")),
        "deleted_at": session.get("deleted_at"),
        "created_at": session.get("created_at"),
        "updated_at": session.get("updated_at"),
    }
    payload.update(extra)
    return payload


@router.post("/sessions")
def create_session(
    payload: SessionCreateRequest | None = Body(default=None),
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    session = _call(
        session_service.create_session,
        current_user,
        payload.title if payload is not None else None,
    )
    return _session_response(session, success=True)


@router.get("/sessions")
def list_sessions(
    status: str = Query(default="active"),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: AuthUser = Depends(get_current_user),
) -> list[dict[str, Any]]:
    sessions = _call(
        session_service.list_sessions,
        current_user,
        status=status,
        q=q,
        limit=limit,
        offset=offset,
    )
    return [_session_response(session) for session in sessions]


@router.patch("/sessions/{session_id}")
def update_session(
    session_id: str,
    payload: SessionUpdateRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    session = _call(
        session_service.update_session,
        current_user,
        session_id,
        title=payload.title,
        is_pinned=payload.is_pinned,
        is_archived=payload.is_archived,
    )
    return _session_response(session, success=True, message="会话已更新")


@router.post("/sessions/batch")
def batch_manage_sessions(
    payload: SessionBatchRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    return _call(
        session_service.batch_manage_sessions,
        current_user,
        payload.session_ids,
        payload.action,
    )


@router.get("/sessions/{session_id}")
def get_session(
    session_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    session = _call(session_service.get_session, session_id, current_user)
    return _session_response(session)


@router.get("/sessions/{session_id}/turns")
def list_session_turns(
    session_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> list[dict[str, Any]]:
    return _call(session_service.list_turns, session_id, current_user)


@router.post("/sessions/{session_id}/reset")
def reset_session_context(
    session_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    session = _call(session_service.reset_context, session_id, current_user)
    return _session_response(
        session,
        success=True,
        message="当前上下文已重置，下一轮将按新查询处理",
    )


@router.post("/sessions/{session_id}/rollback/{turn_index}")
def rollback_session(
    session_id: str,
    turn_index: int,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    session = _call(
        session_service.rollback_to_turn,
        session_id,
        current_user,
        turn_index,
    )
    return _session_response(
        session,
        success=True,
        message=f"已回溯到第 {turn_index} 轮上下文",
    )
