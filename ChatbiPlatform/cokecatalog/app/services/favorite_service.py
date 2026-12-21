"""常用问数收藏服务（严格用户级归属隔离）。"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from psycopg.types.json import Jsonb

from app.db.database import get_meta_conn
from app.security.auth import AuthUser, resolve_auth_user


class FavoriteServiceError(RuntimeError):
    """收藏服务异常基类。"""


class FavoriteNotFoundError(FavoriteServiceError, LookupError):
    """收藏不存在。"""


class FavoriteOwnershipError(FavoriteServiceError, PermissionError):
    """收藏不属于当前用户。"""


class FavoriteValidationError(FavoriteServiceError, ValueError):
    """收藏参数非法。"""


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _refresh_lineage() -> None:
    """收藏写操作后自动刷新全量血缘（失败不阻断收藏主流程）。"""
    try:
        from app.services import lineage_service

        lineage_service.rebuild_lineage()
    except Exception:  # noqa: BLE001 - 血缘刷新失败不阻断收藏操作
        import logging

        logging.getLogger(__name__).warning("收藏变更后刷新血缘失败", exc_info=True)


def _parse_uuid(raw: Any, *, not_found: bool = True) -> uuid.UUID:
    try:
        return raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError) as exc:
        if not_found:
            raise FavoriteNotFoundError(f"收藏不存在：{raw}") from exc
        raise FavoriteValidationError(f"非法收藏 ID：{raw}") from exc


def serialize_favorite(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "fav_id": str(row["fav_id"]),
        "user_id": str(row["user_id"]),
        "fav_name": str(row.get("fav_name") or ""),
        "question": str(row.get("question") or ""),
        "dsl_json": _json_safe(row.get("dsl_json")),
        "chart_spec_json": _json_safe(row.get("chart_spec_json")),
        "created_at": _json_safe(row.get("created_at")),
    }


def create_favorite(
    user: AuthUser | dict[str, Any] | str,
    *,
    fav_name: str,
    question: str,
    dsl_json: dict[str, Any] | None = None,
    chart_spec_json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    auth_user = resolve_auth_user(user)
    name = str(fav_name or "").strip()
    q = str(question or "").strip()
    if not name:
        raise FavoriteValidationError("fav_name 不能为空")
    if not q:
        raise FavoriteValidationError("question 不能为空")
    if dsl_json is not None and not isinstance(dsl_json, dict):
        raise FavoriteValidationError("dsl_json 必须为 JSON 对象")
    if chart_spec_json is not None and not isinstance(chart_spec_json, dict):
        raise FavoriteValidationError("chart_spec_json 必须为 JSON 对象")
    dsl_payload = _json_safe(dsl_json or {})
    chart_payload = _json_safe(chart_spec_json) if chart_spec_json is not None else None

    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO user_favorite_query "
            "(user_id, fav_name, question, dsl_json, chart_spec_json) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING *",
            (
                auth_user.user_id,
                name,
                q,
                Jsonb(dsl_payload),
                Jsonb(chart_payload) if chart_payload is not None else None,
            ),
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
    _refresh_lineage()
    return serialize_favorite(dict(row))


def list_favorites(
    user: AuthUser | dict[str, Any] | str,
) -> list[dict[str, Any]]:
    auth_user = resolve_auth_user(user)
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM user_favorite_query WHERE user_id = %s "
            "ORDER BY created_at DESC, fav_id DESC",
            (auth_user.user_id,),
        ).fetchall()
    finally:
        conn.close()
    return [serialize_favorite(dict(row)) for row in rows]


def delete_favorite(
    fav_id: str,
    user: AuthUser | dict[str, Any] | str,
) -> dict[str, Any]:
    auth_user = resolve_auth_user(user)
    parsed_id = _parse_uuid(fav_id)
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM user_favorite_query WHERE fav_id = %s", (parsed_id,)
        ).fetchone()
        if row is None:
            raise FavoriteNotFoundError(f"收藏不存在：{fav_id}")
        if str(row["user_id"]) != auth_user.user_id:
            raise FavoriteOwnershipError("无权删除他人收藏")
        conn.execute("DELETE FROM user_favorite_query WHERE fav_id = %s", (parsed_id,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()
    _refresh_lineage()
    return {"success": True, "fav_id": str(parsed_id)}


__all__ = [
    "FavoriteServiceError",
    "FavoriteNotFoundError",
    "FavoriteOwnershipError",
    "FavoriteValidationError",
    "serialize_favorite",
    "create_favorite",
    "list_favorites",
    "delete_favorite",
]
