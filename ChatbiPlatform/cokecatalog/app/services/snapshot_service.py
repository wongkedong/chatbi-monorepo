"""结果快照服务：不可篡改冻结问数结果，默认 30 天有效，按归属鉴权读取。"""

from __future__ import annotations

import math
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from psycopg.types.json import Jsonb

from app.db.database import get_meta_conn
from app.security.auth import AuthUser, resolve_auth_user


class SnapshotServiceError(RuntimeError):
    """快照服务异常基类。"""


class SnapshotNotFoundError(SnapshotServiceError, LookupError):
    """快照不存在或已过期。"""


class SnapshotOwnershipError(SnapshotServiceError, PermissionError):
    """无权限访问他人快照。"""


class SnapshotValidationError(SnapshotServiceError, ValueError):
    """快照参数非法。"""


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        as_float = float(value)
        return as_float if math.isfinite(as_float) else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def serialize_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    columns = _json_safe(row.get("columns_json")) or []
    rows = _json_safe(row.get("rows_json")) or []
    caliber_card = _json_safe(row.get("caliber_card_json")) or {}
    chart_spec = _json_safe(row.get("chart_spec_json"))
    return {
        "snapshot_id": str(row["snapshot_id"]),
        "owner_user_id": str(row["owner_user_id"]),
        "question": str(row.get("question") or ""),
        "dsl_json": _json_safe(row.get("dsl_json")),
        "caliber_card_json": caliber_card,
        "caliber_card": caliber_card,
        "columns_json": columns,
        "columns": columns,
        "rows_json": rows,
        "rows": rows,
        "chart_spec_json": chart_spec,
        "chart_spec": chart_spec,
        "summary": str(row.get("summary") or ""),
        "summary_text": str(row.get("summary_text") or row.get("summary") or ""),
        "summary_mode": row.get("summary_mode"),
        "is_truncated": bool(row.get("is_truncated", False)),
        "aggregation_scope": row.get("aggregation_scope"),
        "rls_scope_text": row.get("rls_scope_text"),
        "analysis_mode": str(row.get("analysis_mode") or "SQL"),
        "sandbox_code": row.get("sandbox_code"),
        "created_at": _json_safe(row.get("created_at")),
        "expires_at": _json_safe(row.get("expires_at")),
    }


def create_snapshot(
    owner_user_id: AuthUser | dict[str, Any] | str,
    question: str,
    dsl_json: dict[str, Any] | None = None,
    caliber_card_json: dict[str, Any] | None = None,
    columns: list[str] | None = None,
    rows: list[dict[str, Any]] | None = None,
    chart_spec_json: dict[str, Any] | None = None,
    summary: str = "",
    analysis_mode: str = "SQL",
    sandbox_code: str | None = None,
    *,
    expires_days: int = 30,
) -> dict[str, Any]:
    """写入一条冻结快照并返回完整记录（默认 30 天有效）。"""
    if isinstance(owner_user_id, (AuthUser, dict)):
        owner_id = resolve_auth_user(owner_user_id).user_id
    else:
        owner_id = str(owner_user_id or "").strip()
    if not owner_id:
        raise SnapshotValidationError("owner_user_id 不能为空")
    q = str(question or "").strip()
    if not q:
        raise SnapshotValidationError("question 不能为空")
    snapshot_id = uuid.uuid4()
    expires_at = datetime.now(timezone.utc) + timedelta(days=max(1, int(expires_days)))
    dsl_payload = _json_safe(dsl_json)
    caliber_payload = _json_safe(caliber_card_json)
    columns_payload = _json_safe(list(columns or []))
    rows_payload = _json_safe(list(rows or []))
    chart_payload = _json_safe(chart_spec_json) if chart_spec_json is not None else None

    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO query_snapshot "
            "(snapshot_id, owner_user_id, question, dsl_json, caliber_card_json, "
            " columns_json, rows_json, chart_spec_json, summary, analysis_mode, "
            " sandbox_code, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                snapshot_id,
                owner_id,
                q,
                Jsonb(dsl_payload) if dsl_payload is not None else None,
                Jsonb(caliber_payload) if caliber_payload is not None else None,
                Jsonb(columns_payload),
                Jsonb(rows_payload),
                Jsonb(chart_payload) if chart_payload is not None else None,
                str(summary or ""),
                str(analysis_mode or "SQL"),
                sandbox_code,
                expires_at,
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
    return serialize_snapshot(dict(row))


def update_snapshot_summary(
    snapshot_id: str,
    summary: str,
    *,
    summary_mode: str | None = None,
    is_truncated: bool | None = None,
    aggregation_scope: str | None = None,
    rls_scope_text: str | None = None,
) -> None:
    """补写流式问数生成完成后的摘要与 Phase 9 核验/RLS 元数据（不修改冻结数据）。"""
    try:
        parsed_id = uuid.UUID(str(snapshot_id))
    except (TypeError, ValueError, AttributeError):
        return
    summary_value = str(summary or "")
    conn = get_meta_conn()
    try:
        assignments = ["summary = %s", "summary_text = %s"]
        params: list[Any] = [summary_value, summary_value]
        if summary_mode is not None:
            assignments.append("summary_mode = %s")
            params.append(str(summary_mode))
        if is_truncated is not None:
            assignments.append("is_truncated = %s")
            params.append(bool(is_truncated))
        if aggregation_scope is not None:
            assignments.append("aggregation_scope = %s")
            params.append(str(aggregation_scope))
        if rls_scope_text is not None:
            assignments.append("rls_scope_text = %s")
            params.append(str(rls_scope_text))
        params.append(parsed_id)
        conn.execute(
            f"UPDATE query_snapshot SET {', '.join(assignments)} WHERE snapshot_id = %s",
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


def get_snapshot(
    snapshot_id: str,
    user: AuthUser | dict[str, Any] | str,
) -> dict[str, Any]:
    """按 ID 读取快照：仅 owner 或 ADMIN 可访问，越权抛 SnapshotOwnershipError。"""
    auth_user = resolve_auth_user(user)
    try:
        parsed_id = uuid.UUID(str(snapshot_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise SnapshotNotFoundError(f"快照不存在：{snapshot_id}") from exc
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM query_snapshot WHERE snapshot_id = %s", (parsed_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise SnapshotNotFoundError(f"快照不存在：{snapshot_id}")
    owner_id = str(row.get("owner_user_id") or "")
    if owner_id != auth_user.user_id and not auth_user.has_role("ADMIN"):
        raise SnapshotOwnershipError("无权访问他人快照")
    expires_at = row.get("expires_at")
    if isinstance(expires_at, datetime):
        now = datetime.now(timezone.utc)
        exp = expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=timezone.utc)
        if exp <= now:
            raise SnapshotNotFoundError(f"快照已过期：{snapshot_id}")
    return serialize_snapshot(dict(row))


def list_snapshots(user: AuthUser | dict[str, Any] | str) -> list[dict[str, Any]]:
    auth_user = resolve_auth_user(user)
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM query_snapshot WHERE owner_user_id = %s "
            "ORDER BY created_at DESC, snapshot_id DESC LIMIT 100",
            (auth_user.user_id,),
        ).fetchall()
    finally:
        conn.close()
    return [serialize_snapshot(dict(row)) for row in rows]


__all__ = [
    "SnapshotServiceError",
    "SnapshotNotFoundError",
    "SnapshotOwnershipError",
    "SnapshotValidationError",
    "serialize_snapshot",
    "create_snapshot",
    "update_snapshot_summary",
    "get_snapshot",
    "list_snapshots",
]
