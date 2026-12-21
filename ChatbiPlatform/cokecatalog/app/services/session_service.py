"""多轮对话 DSL 状态机（PostgreSQL 持久化治理 + Redis 热缓存/活跃上下文）。

- PostgreSQL ``chat_session`` 表保存会话完整内容与治理字段（归档/置顶/软删/
  轮次数/首轮问题/首轮时间），是会话列表、筛选、搜索与批量治理的权威数据源；
- Redis 继续保存活跃会话 JSON 与 24h 滑动 TTL，供多轮上下文继承、回溯与重置使用；
- 归档与软删除会清理 Redis 活跃上下文 Key，但绝不级联删除 ``query_audit_log``
  与 ``query_snapshot``。
- 严格校验会话归属当前登录用户。
"""

from __future__ import annotations

import copy
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from psycopg.types.json import Jsonb

from app.db import redis_client
from app.db.database import get_meta_conn
from app.security.auth import AuthUser, resolve_auth_user

logger = logging.getLogger(__name__)


class SessionServiceError(RuntimeError):
    """会话服务异常。"""


class SessionNotFoundError(SessionServiceError, LookupError):
    """会话不存在（或已过期/已删除）。"""


class SessionOwnershipError(SessionServiceError, PermissionError):
    """会话不属于当前登录用户。"""


class SessionValidationError(SessionServiceError, ValueError):
    """会话参数或轮次非法。"""


_SESSION_LOCK = threading.RLock()
_ALLOWED_LIST_STATUSES = {"active", "archived", "all"}
_ALLOWED_BATCH_ACTIONS = {"ARCHIVE", "UNARCHIVE", "DELETE"}


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_user(user: AuthUser | dict[str, Any] | str) -> AuthUser:
    return resolve_auth_user(user)


def _to_db_ts(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _to_iso_ts(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _json_value(value: Any, fallback: Any) -> Any:
    if value is None:
        return fallback
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return fallback
        if fallback is not None and not isinstance(parsed, type(fallback)):
            return fallback
        return parsed
    if fallback is not None and not isinstance(value, type(fallback)):
        return fallback
    return value


def _row_to_session(row: dict[str, Any]) -> dict[str, Any]:
    turns = _json_value(row.get("turns"), [])
    if not isinstance(turns, list):
        turns = []
    active_dsl = _json_value(row.get("active_dsl"), None)
    turn_count = row.get("turn_count")
    if turn_count is None:
        turn_count = len(turns)
    return {
        "session_id": str(row.get("session_id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "title": str(row.get("title") or "新对话"),
        "active_dsl": active_dsl,
        "active_question": row.get("active_question"),
        "active_turn_index": row.get("active_turn_index"),
        "turns": turns,
        "is_archived": bool(row.get("is_archived")),
        "archived_at": _to_iso_ts(row.get("archived_at")),
        "is_pinned": bool(row.get("is_pinned")),
        "deleted_at": _to_iso_ts(row.get("deleted_at")),
        "turn_count": int(turn_count or 0),
        "first_question": row.get("first_question"),
        "created_at": _to_iso_ts(row.get("created_at")),
        "updated_at": _to_iso_ts(row.get("updated_at")),
    }


def _persist_session(session: dict[str, Any]) -> None:
    """将会话当前完整状态 UPSERT 至 PostgreSQL chat_session。"""
    turns_raw = session.get("turns") or []
    turns = turns_raw if isinstance(turns_raw, list) else []
    active_dsl = session.get("active_dsl")
    first_question = session.get("first_question")
    if not first_question and turns and isinstance(turns[0], dict):
        first_question = str(turns[0].get("question") or "").strip() or None
    turn_count = session.get("turn_count")
    if turn_count is None:
        turn_count = len(turns)
    params = (
        str(session.get("session_id") or ""),
        str(session.get("user_id") or ""),
        str(session.get("title") or "新对话"),
        Jsonb(active_dsl) if active_dsl is not None else None,
        session.get("active_question"),
        session.get("active_turn_index"),
        Jsonb(turns),
        bool(session.get("is_archived", False)),
        _to_db_ts(session.get("archived_at")),
        bool(session.get("is_pinned", False)),
        _to_db_ts(session.get("deleted_at")),
        int(turn_count or 0),
        first_question,
        _to_db_ts(session.get("created_at")) or _now_dt(),
        _to_db_ts(session.get("updated_at")) or _now_dt(),
    )
    conn = get_meta_conn()
    try:
        conn.execute(
            "INSERT INTO chat_session ("
            " session_id, user_id, title, active_dsl, active_question, "
            " active_turn_index, turns, is_archived, archived_at, is_pinned, "
            " deleted_at, turn_count, first_question, created_at, updated_at"
            ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (session_id) DO UPDATE SET "
            " user_id = EXCLUDED.user_id,"
            " title = EXCLUDED.title,"
            " active_dsl = EXCLUDED.active_dsl,"
            " active_question = EXCLUDED.active_question,"
            " active_turn_index = EXCLUDED.active_turn_index,"
            " turns = EXCLUDED.turns,"
            " is_archived = EXCLUDED.is_archived,"
            " archived_at = EXCLUDED.archived_at,"
            " is_pinned = EXCLUDED.is_pinned,"
            " deleted_at = EXCLUDED.deleted_at,"
            " turn_count = EXCLUDED.turn_count,"
            " first_question = EXCLUDED.first_question,"
            " updated_at = EXCLUDED.updated_at",
            params,
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()


def _fetch_session_row(session_id: str) -> dict[str, Any] | None:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM chat_session WHERE session_id = %s",
            (str(session_id or ""),),
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row is not None else None


def _backfill_redis_sessions(
    user_id: str, session_ids: list[str] | None = None
) -> None:
    """将 Redis 中尚未落库的存量会话回填至 PostgreSQL chat_session。

    仅在 chat_session 完全没有该 session_id 时回填，避免覆盖已归档/已置顶/
    已软删除等数据库治理状态。
    """
    uid = str(user_id or "")
    if not uid:
        return
    if session_ids is None:
        try:
            candidates = redis_client.list_user_session_ids(uid)
        except Exception as exc:  # noqa: BLE001 - 回填失败不阻断列表查询
            logger.warning("读取 Redis 会话列表回填数据库失败：%s", exc)
            return
    else:
        candidates = [str(item).strip() for item in session_ids if str(item).strip()]
    candidates = [sid for sid in dict.fromkeys(candidates) if sid]
    if not candidates:
        return
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT session_id FROM chat_session WHERE session_id = ANY(%s)",
            (candidates,),
        ).fetchall()
        existing = {str(row["session_id"]) for row in rows}
    finally:
        conn.close()
    missing = [sid for sid in candidates if sid not in existing]
    for sid in missing:
        try:
            session = redis_client.load_session(sid, touch=False)
        except Exception:  # noqa: BLE001
            continue
        if not session or str(session.get("user_id") or "") != uid:
            continue
        turns = session.get("turns") if isinstance(session.get("turns"), list) else []
        session.setdefault("is_archived", False)
        session.setdefault("archived_at", None)
        session.setdefault("is_pinned", False)
        session.setdefault("deleted_at", None)
        session["turn_count"] = len(turns)
        if not session.get("first_question") and turns and isinstance(turns[0], dict):
            session["first_question"] = str(turns[0].get("question") or "").strip() or None
        try:
            _persist_session(session)
        except Exception as exc:  # noqa: BLE001 - 单条回填失败不影响其它会话
            logger.warning("回填历史会话 %s 至数据库失败：%s", sid, exc)


def _history_brief(session: dict[str, Any], limit: int = 6) -> list[dict[str, Any]]:
    turns = session.get("turns") or []
    brief: list[dict[str, Any]] = []
    for turn in turns[-limit:]:
        if not isinstance(turn, dict):
            continue
        brief.append(
            {
                "turn_index": turn.get("turn_index"),
                "question": turn.get("question") or "",
                "intent_type": turn.get("intent_type") or "NEW_QUERY",
                "summary": str(turn.get("summary") or "")[:120],
            }
        )
    return brief


def _save_session_both(session: dict[str, Any]) -> None:
    redis_client.save_session(session)
    _persist_session(session)


def create_session(
    user: AuthUser | dict[str, Any] | str,
    title: str | None = None,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """创建新会话并同时写入 PostgreSQL 持久化表与 Redis 活跃缓存（24h 滑动 TTL）。"""
    auth_user = _resolve_user(user)
    now = _now_iso()
    sid = str(session_id or uuid.uuid4().hex)
    session: dict[str, Any] = {
        "session_id": sid,
        "user_id": auth_user.user_id,
        "title": str(title or "新对话").strip() or "新对话",
        "active_dsl": None,
        "active_question": None,
        "active_turn_index": None,
        "turns": [],
        "is_archived": False,
        "archived_at": None,
        "is_pinned": False,
        "deleted_at": None,
        "turn_count": 0,
        "first_question": None,
        "created_at": now,
        "updated_at": now,
    }
    _save_session_both(session)
    return copy.deepcopy(session)


def _load_owned_session(
    session_id: str,
    user: AuthUser | dict[str, Any] | str,
    *,
    touch: bool = True,
) -> tuple[dict[str, Any], AuthUser]:
    auth_user = _resolve_user(user)
    sid = str(session_id or "")
    session = redis_client.load_session(sid, touch=touch)
    if session is None:
        row = _fetch_session_row(sid)
        if row is None or row.get("deleted_at") is not None:
            raise SessionNotFoundError(f"会话不存在或已过期：{session_id}")
        session = _row_to_session(row)
    owner = str(session.get("user_id") or "")
    if owner != auth_user.user_id:
        raise SessionOwnershipError(f"无权访问他人会话：{session_id}")
    return session, auth_user


def get_session(
    session_id: str, user: AuthUser | dict[str, Any] | str
) -> dict[str, Any]:
    """读取会话完整内容（含 turns）并校验归属。"""
    session, _ = _load_owned_session(session_id, user)
    return copy.deepcopy(session)


def list_sessions(
    user: AuthUser | dict[str, Any] | str,
    status: str = "active",
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """按状态/关键词/分页列出当前用户会话（置顶优先，最近更新优先）。"""
    auth_user = _resolve_user(user)
    normalized_status = str(status or "active").strip().lower()
    if normalized_status not in _ALLOWED_LIST_STATUSES:
        raise SessionValidationError(
            "status 仅支持 active / archived / all"
        )
    try:
        limit_value = int(limit)
        offset_value = int(offset)
    except (TypeError, ValueError) as exc:
        raise SessionValidationError("limit / offset 必须为整数") from exc
    if limit_value <= 0:
        raise SessionValidationError("limit 必须为正整数")
    if offset_value < 0:
        raise SessionValidationError("offset 不能为负数")

    # 兼容存量历史会话：旧版本仅写入 Redis，首次列表查询时自动回填 PG 治理表
    _backfill_redis_sessions(auth_user.user_id)
    conditions = ["user_id = %s"]
    params: list[Any] = [auth_user.user_id]
    if normalized_status == "active":
        conditions.append("deleted_at IS NULL AND is_archived = FALSE")
    elif normalized_status == "archived":
        conditions.append("deleted_at IS NULL AND is_archived = TRUE")
    else:
        conditions.append("deleted_at IS NULL")
    keyword = str(q or "").strip()
    if keyword:
        conditions.append(
            "(title ILIKE %s OR COALESCE(first_question, '') ILIKE %s)"
        )
        pattern = f"%{keyword}%"
        params.extend([pattern, pattern])
    params.extend([limit_value, offset_value])
    sql = (
        "SELECT * FROM chat_session WHERE "
        + " AND ".join(conditions)
        + " ORDER BY is_pinned DESC, updated_at DESC, session_id DESC "
        "LIMIT %s OFFSET %s"
    )
    conn = get_meta_conn()
    try:
        rows = conn.execute(sql, tuple(params)).fetchall()
    finally:
        conn.close()
    return [copy.deepcopy(_row_to_session(dict(row))) for row in rows]


def get_active_context(
    session_id: str, user: AuthUser | dict[str, Any] | str
) -> dict[str, Any]:
    """返回当前激活 DSL、上一轮问题与历史摘要，供 cokeai 多轮解析使用。"""
    session, auth_user = _load_owned_session(session_id, user)
    if session.get("is_archived") or session.get("deleted_at"):
        raise SessionNotFoundError(f"会话已归档或删除：{session_id}")
    active_dsl = copy.deepcopy(session.get("active_dsl"))
    active_question = session.get("active_question")
    return {
        "session_id": session["session_id"],
        "user_id": auth_user.user_id,
        "active_dsl": active_dsl,
        "active_question": active_question,
        # 兼容别名字段
        "previous_dsl": active_dsl,
        "previous_question": active_question,
        "active_turn_index": session.get("active_turn_index"),
        "history_brief": _history_brief(session),
        "turn_count": len(session.get("turns") or []),
    }


def append_turn(
    session_id: str,
    user: AuthUser | dict[str, Any] | str,
    *,
    question: str,
    dsl: dict[str, Any] | None,
    intent_type: str = "NEW_QUERY",
    change_notes: list[str] | str | None = None,
    summary: str = "",
    trace_id: str = "",
    cache_hit: bool = False,
    update_active: bool | None = None,
) -> dict[str, Any]:
    """追加一轮对话历史，并更新 active_dsl_json（默认 READY 时更新）。"""
    if isinstance(change_notes, str):
        notes = [change_notes] if change_notes.strip() else []
    elif isinstance(change_notes, (list, tuple)):
        notes = [str(item) for item in change_notes if str(item).strip()]
    else:
        notes = []

    with _SESSION_LOCK:
        session, _ = _load_owned_session(session_id, user)
        turns = list(session.get("turns") or [])
        turn_index = len(turns) + 1
        now = _now_iso()
        turn: dict[str, Any] = {
            "turn_index": turn_index,
            "question": question,
            "dsl": copy.deepcopy(dsl),
            "intent_type": str(intent_type or "NEW_QUERY"),
            "change_notes": notes,
            "summary": str(summary or ""),
            "trace_id": str(trace_id or ""),
            "cache_hit": bool(cache_hit),
            "created_at": now,
        }
        turns.append(turn)
        session["turns"] = turns
        session["turn_count"] = len(turns)
        if not session.get("first_question"):
            session["first_question"] = str(question or "").strip() or None
        if update_active is None:
            status = (
                str((dsl or {}).get("status") or "").upper()
                if isinstance(dsl, dict)
                else ""
            )
            update_active = status == "READY"
        if update_active and isinstance(dsl, dict):
            session["active_dsl"] = copy.deepcopy(dsl)
            session["active_question"] = question
            session["active_turn_index"] = turn_index
        if not session.get("title") or session.get("title") == "新对话":
            title_text = question.strip()
            if title_text:
                session["title"] = title_text[:40]
        session["updated_at"] = now
        _save_session_both(session)
        return copy.deepcopy(turn)


def update_turn_summary(
    session_id: str,
    user: AuthUser | dict[str, Any] | str,
    turn_index: int,
    summary: str,
) -> None:
    """回填指定轮次的 NLG 摘要。"""
    with _SESSION_LOCK:
        session, _ = _load_owned_session(session_id, user)
        turns = list(session.get("turns") or [])
        for turn in turns:
            if int(turn.get("turn_index") or 0) == int(turn_index):
                turn["summary"] = str(summary or "")
                session["updated_at"] = _now_iso()
                session["turns"] = turns
                _save_session_both(session)
                return


def update_active_dsl(
    session_id: str,
    user: AuthUser | dict[str, Any] | str,
    dsl: dict[str, Any],
    *,
    question: str | None = None,
) -> dict[str, Any]:
    """同步写回当前会话 active_dsl_json（/rerun-dsl 微调结果写回）。"""
    with _SESSION_LOCK:
        session, _ = _load_owned_session(session_id, user)
        session["active_dsl"] = copy.deepcopy(dsl)
        if question is not None:
            session["active_question"] = question
        elif session.get("active_question") is None:
            session["active_question"] = session.get("title") or ""
        session["updated_at"] = _now_iso()
        _save_session_both(session)
        return copy.deepcopy(session)


def reset_context(
    session_id: str, user: AuthUser | dict[str, Any] | str
) -> dict[str, Any]:
    """清空当前激活上下文（active_dsl），保留完整轮次历史供查看。"""
    with _SESSION_LOCK:
        session, _ = _load_owned_session(session_id, user)
        now = _now_iso()
        session["active_dsl"] = None
        session["active_question"] = None
        session["active_turn_index"] = None
        session["context_reset_at"] = now
        session["updated_at"] = now
        _save_session_both(session)
        return copy.deepcopy(session)


def rollback_to_turn(
    session_id: str,
    user: AuthUser | dict[str, Any] | str,
    turn_index: int,
) -> dict[str, Any]:
    """回溯到指定轮次（包含该轮）：截断后续轮次并恢复其 DSL 为活动上下文。"""
    try:
        target_index = int(turn_index)
    except (TypeError, ValueError) as exc:
        raise SessionValidationError(f"非法轮次索引：{turn_index}") from exc
    if target_index <= 0:
        raise SessionValidationError("turn_index 必须为正整数（从 1 开始）")

    with _SESSION_LOCK:
        session, _ = _load_owned_session(session_id, user)
        turns = list(session.get("turns") or [])
        retained = [
            turn
            for turn in turns
            if int(turn.get("turn_index") or 0) <= target_index
        ]
        if not retained or int(retained[-1].get("turn_index") or 0) != target_index:
            raise SessionValidationError(f"轮次不存在：{turn_index}")
        selected = retained[-1]
        session["turns"] = retained
        session["turn_count"] = len(retained)
        session["active_dsl"] = copy.deepcopy(selected.get("dsl"))
        session["active_question"] = selected.get("question")
        session["active_turn_index"] = selected.get("turn_index")
        if not session.get("first_question") and retained:
            session["first_question"] = retained[0].get("question")
        session["updated_at"] = _now_iso()
        _save_session_both(session)
        return copy.deepcopy(session)


def update_session(
    user: AuthUser | dict[str, Any] | str,
    session_id: str,
    title: str | None = None,
    is_pinned: bool | None = None,
    is_archived: bool | None = None,
) -> dict[str, Any]:
    """单条会话治理：重命名、置顶/取消置顶、归档/取消归档。"""
    auth_user = _resolve_user(user)
    if title is None and is_pinned is None and is_archived is None:
        raise SessionValidationError("至少需要提供一个更新字段")
    normalized_title: str | None = None
    if title is not None:
        normalized_title = str(title).strip()
        if not normalized_title:
            raise SessionValidationError("title 不能为空")

    with _SESSION_LOCK:
        row = _fetch_session_row(str(session_id or ""))
        if row is None:
            _backfill_redis_sessions(auth_user.user_id, [str(session_id or "")])
            row = _fetch_session_row(str(session_id or ""))
        if row is None or row.get("deleted_at") is not None:
            raise SessionNotFoundError(f"会话不存在：{session_id}")
        if str(row.get("user_id") or "") != auth_user.user_id:
            raise SessionOwnershipError(f"无权访问他人会话：{session_id}")
        was_archived = bool(row.get("is_archived"))

        sets: list[str] = []
        params: list[Any] = []
        if normalized_title is not None:
            sets.append("title = %s")
            params.append(normalized_title)
        if is_pinned is not None:
            sets.append("is_pinned = %s")
            params.append(bool(is_pinned))
        if is_archived is True:
            sets.extend(
                [
                    "is_archived = TRUE",
                    "archived_at = COALESCE(archived_at, NOW())",
                    "active_dsl = NULL",
                    "active_question = NULL",
                    "active_turn_index = NULL",
                ]
            )
        elif is_archived is False:
            sets.extend(["is_archived = FALSE", "archived_at = NULL"])
        sets.append("updated_at = NOW()")
        params.append(str(session_id))
        conn = get_meta_conn()
        try:
            updated = conn.execute(
                "UPDATE chat_session SET "
                + ", ".join(sets)
                + " WHERE session_id = %s AND user_id = %s RETURNING *",
                tuple(params + [auth_user.user_id]),
            ).fetchone()
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            conn.close()
        if updated is None:
            raise SessionNotFoundError(f"会话不存在：{session_id}")
        session = _row_to_session(dict(updated))

        if is_archived is True:
            redis_client.delete_session(session["session_id"], auth_user.user_id)
        else:
            existing_redis = redis_client.load_session(
                session["session_id"], touch=False
            )
            should_rehydrate = is_archived is False and was_archived
            if existing_redis is not None or should_rehydrate:
                redis_client.save_session(session)
        return copy.deepcopy(session)


def batch_manage_sessions(
    user: AuthUser | dict[str, Any] | str,
    session_ids: list[str],
    action: str,
) -> dict[str, Any]:
    """批量归档 / 取消归档 / 软删除会话，并清理对应的 Redis 活跃上下文 Key。"""
    auth_user = _resolve_user(user)
    normalized_action = str(action or "").strip().upper()
    if normalized_action not in _ALLOWED_BATCH_ACTIONS:
        raise SessionValidationError(
            "action 仅支持 ARCHIVE / UNARCHIVE / DELETE"
        )
    ids = [str(item).strip() for item in (session_ids or []) if str(item).strip()]
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise SessionValidationError("session_ids 不能为空")

    with _SESSION_LOCK:
        _backfill_redis_sessions(auth_user.user_id, ids)
        conn = get_meta_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM chat_session WHERE session_id = ANY(%s)",
                (ids,),
            ).fetchall()
            by_id = {str(row["session_id"]): dict(row) for row in rows}
            for sid in ids:
                row = by_id.get(sid)
                if row is None:
                    raise SessionNotFoundError(f"会话不存在：{sid}")
                if str(row.get("user_id") or "") != auth_user.user_id:
                    raise SessionOwnershipError(f"无权访问他人会话：{sid}")
            if normalized_action == "ARCHIVE":
                updated_rows = conn.execute(
                    "UPDATE chat_session SET "
                    " is_archived = TRUE,"
                    " archived_at = COALESCE(archived_at, NOW()),"
                    " active_dsl = NULL,"
                    " active_question = NULL,"
                    " active_turn_index = NULL,"
                    " updated_at = NOW()"
                    " WHERE session_id = ANY(%s) AND user_id = %s RETURNING *",
                    (ids, auth_user.user_id),
                ).fetchall()
            elif normalized_action == "UNARCHIVE":
                updated_rows = conn.execute(
                    "UPDATE chat_session SET "
                    " is_archived = FALSE,"
                    " archived_at = NULL,"
                    " updated_at = NOW()"
                    " WHERE session_id = ANY(%s) AND user_id = %s RETURNING *",
                    (ids, auth_user.user_id),
                ).fetchall()
            else:
                updated_rows = conn.execute(
                    "UPDATE chat_session SET "
                    " deleted_at = COALESCE(deleted_at, NOW()),"
                    " updated_at = NOW()"
                    " WHERE session_id = ANY(%s) AND user_id = %s RETURNING *",
                    (ids, auth_user.user_id),
                ).fetchall()
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            conn.close()

        updated_sessions = [
            _row_to_session(dict(row)) for row in updated_rows or []
        ]
        if normalized_action in {"ARCHIVE", "DELETE"}:
            for sid in ids:
                redis_client.delete_session(sid, auth_user.user_id)
        else:
            for session in updated_sessions:
                if session.get("deleted_at") is None:
                    redis_client.save_session(session)
        return {
            "success": True,
            "action": normalized_action,
            "session_ids": ids,
            "updated_count": len(ids),
            "affected_count": len(ids),
            "count": len(ids),
            "message": {
                "ARCHIVE": "会话已归档",
                "UNARCHIVE": "会话已取消归档",
                "DELETE": "会话已删除",
            }[normalized_action],
            "sessions": updated_sessions,
        }


def list_turns(
    session_id: str, user: AuthUser | dict[str, Any] | str
) -> list[dict[str, Any]]:
    session = get_session(session_id, user)
    return list(session.get("turns") or [])


def clear_query_cache() -> int:
    """清空热点查询结果缓存（元数据变更时调用）。"""
    return redis_client.clear_result_cache()


__all__ = [
    "SessionServiceError",
    "SessionNotFoundError",
    "SessionOwnershipError",
    "SessionValidationError",
    "create_session",
    "get_session",
    "list_sessions",
    "get_active_context",
    "append_turn",
    "update_turn_summary",
    "update_active_dsl",
    "reset_context",
    "rollback_to_turn",
    "update_session",
    "batch_manage_sessions",
    "list_turns",
    "clear_query_cache",
]
