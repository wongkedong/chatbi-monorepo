"""Phase 8 记忆回流服务：PII 脱敏的 PENDING 候选记忆与人工审核转正。

- 成功问答结果经 Phase 3B-2 PII 清洗器脱敏后写入 ``ai_memory_candidate``，
  ``status='PENDING'``，按脱敏后问句去重；
- 管理员审核：``approve`` 一键写入 ``meta_few_shot`` 并热刷新 cokeai 内存索引；
  ``reject`` 标记拒绝；
- 所有落库文本（问句、schema_summary、dsl_json、s2sql）均严格脱敏，绝不保存明文手机号。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.db.database import get_meta_conn
from app.services import annotation_service, meta_service

logger = logging.getLogger(__name__)

_ALLOWED_ENGINE_MODES = {"DSL", "S2SQL", "AUTO"}
_ALLOWED_MEMORY_STATUSES = {"PENDING", "APPROVED", "REJECTED"}


class MemoryNotFoundError(LookupError):
    """候选记忆不存在。"""


class MemoryValidationError(ValueError):
    """候选记忆状态或参数非法。"""


def _to_iso(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _json_value(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return value


def _normalize_engine_mode(value: Any) -> str:
    mode = str(value or "DSL").strip().upper()
    return mode if mode in _ALLOWED_ENGINE_MODES else "DSL"


def _row_to_memory(row: Any) -> dict[str, Any]:
    return {
        "memory_id": str(row["memory_id"]),
        "domain_id": str(row.get("domain_id") or "dom_product"),
        "engine_mode": str(row.get("engine_mode") or "DSL"),
        "question": str(row.get("question") or ""),
        "schema_summary": str(row.get("schema_summary") or ""),
        "dsl_json": _json_value(row.get("dsl_json"), None),
        "s2sql": row.get("s2sql"),
        "status": str(row.get("status") or "PENDING"),
        "source_audit_id": int(row["source_audit_id"])
        if row.get("source_audit_id") is not None
        else None,
        "reviewed_by": row.get("reviewed_by"),
        "created_at": _to_iso(row.get("created_at")),
    }


def sanitize_memory_payload(
    question: str,
    engine_mode: str = "DSL",
    dsl_json: Any = None,
    corrected_s2sql: str | None = None,
    *,
    schema_summary: str = "",
) -> dict[str, Any]:
    """Phase 3B-2 PII 清洗器：问句 / DSL / S2SQL / 摘要全部脱敏。"""
    clean_question = annotation_service.redact_value(str(question or "")).strip()
    clean_dsl = annotation_service.redact_value(dsl_json if isinstance(dsl_json, dict) else ({} if dsl_json is None else dsl_json))
    if not isinstance(clean_dsl, dict):
        clean_dsl = {"value": clean_dsl}
    clean_s2sql = (
        annotation_service.redact_text(str(corrected_s2sql))
        if corrected_s2sql
        else None
    )
    summary_source = str(schema_summary or "").strip()
    if not summary_source:
        summary_source = (
            f"engine_mode={_normalize_engine_mode(engine_mode)}"
            + (f" · s2sql={clean_s2sql}" if clean_s2sql else "")
        )
    clean_summary = annotation_service.redact_text(summary_source)
    return {
        "question": clean_question,
        "engine_mode": _normalize_engine_mode(engine_mode),
        "dsl_json": clean_dsl,
        "s2sql": clean_s2sql,
        "schema_summary": clean_summary,
    }


async def record_memory_candidate(
    question: str,
    engine_mode: str = "DSL",
    dsl_json: dict[str, Any] | None = None,
    corrected_s2sql: str | None = None,
    *,
    domain_id: str = "dom_product",
    schema_summary: str = "",
    source_audit_id: int | None = None,
) -> dict[str, Any]:
    """成功问答后异步写入脱敏 PENDING 候选记忆（按脱敏问句去重）。"""
    payload = sanitize_memory_payload(
        question,
        engine_mode,
        dsl_json,
        corrected_s2sql,
        schema_summary=schema_summary,
    )
    if not payload["question"]:
        raise MemoryValidationError("question 不能为空")
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM ai_memory_candidate WHERE question = %s "
            "ORDER BY created_at ASC LIMIT 1",
            (payload["question"],),
        ).fetchone()
        if existing is not None:
            result = _row_to_memory(existing)
            result["created"] = False
            return result
        row = conn.execute(
            "INSERT INTO ai_memory_candidate "
            "(domain_id, engine_mode, question, schema_summary, dsl_json, s2sql, "
            " status, source_audit_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'PENDING', %s) RETURNING *",
            (
                str(domain_id or "dom_product"),
                payload["engine_mode"],
                payload["question"],
                payload["schema_summary"],
                Jsonb(payload["dsl_json"]) if payload["dsl_json"] is not None else None,
                payload["s2sql"],
                source_audit_id,
            ),
        ).fetchone()
        conn.commit()
        result = _row_to_memory(row)
        result["created"] = True
        return result
    except psycopg.IntegrityError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_memories(
    status: str | None = None,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """查询候选记忆列表（默认新到旧，可按状态过滤）。"""
    clauses: list[str] = []
    params: list[Any] = []
    status_text = str(status or "").strip().upper()
    if status_text:
        if status_text not in _ALLOWED_MEMORY_STATUSES:
            raise MemoryValidationError("status 仅支持 PENDING / APPROVED / REJECTED")
        clauses.append("status = %s")
        params.append(status_text)
    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    capped = max(1, min(int(limit or 100), 500))
    params.append(capped)
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            f"SELECT * FROM ai_memory_candidate{where_sql} "
            "ORDER BY created_at DESC, memory_id DESC LIMIT %s",
            tuple(params),
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_memory(row) for row in rows]


def get_memory(memory_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM ai_memory_candidate WHERE memory_id::text = %s",
            (str(memory_id),),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise MemoryNotFoundError(f"候选记忆不存在：{memory_id}")
    return _row_to_memory(row)


async def approve_memory(
    memory_id: str,
    reviewer: str = "admin",
) -> dict[str, Any]:
    """审核通过：候选记忆转正写入 meta_few_shot 并热刷新 cokeai。"""
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM ai_memory_candidate WHERE memory_id::text = %s FOR UPDATE",
            (str(memory_id),),
        ).fetchone()
        if existing is None:
            raise MemoryNotFoundError(f"候选记忆不存在：{memory_id}")
        status = str(existing.get("status") or "PENDING").upper()
        if status == "REJECTED":
            raise MemoryValidationError("已拒绝的候选记忆不可转正")
        memory = _row_to_memory(existing)
        dsl_payload = memory.get("dsl_json")
        if not isinstance(dsl_payload, dict):
            dsl_payload = {}
        clean_question = annotation_service.redact_text(memory["question"])
        clean_note = annotation_service.redact_text(
            f"Phase 8 脱敏记忆回流转正（engine_mode={memory['engine_mode']}）"
            + (f" · {memory['schema_summary']}" if memory.get("schema_summary") else "")
        )
        shot_id = f"shot_mem_{uuid.UUID(memory['memory_id']).hex[:20]}"
        conn.execute(
            "INSERT INTO meta_few_shot "
            "(shot_id, domain_id, question, dsl_json, note, status) "
            "VALUES (%s, %s, %s, %s, %s, 'ACTIVE') "
            "ON CONFLICT (shot_id) DO UPDATE SET "
            " domain_id = EXCLUDED.domain_id, "
            " question = EXCLUDED.question, "
            " dsl_json = EXCLUDED.dsl_json, "
            " note = EXCLUDED.note, "
            " status = 'ACTIVE', "
            " updated_at = now()",
            (
                shot_id,
                memory.get("domain_id") or "dom_product",
                clean_question,
                Jsonb(annotation_service.redact_value(dsl_payload)),
                clean_note,
            ),
        )
        updated = conn.execute(
            "UPDATE ai_memory_candidate SET status = 'APPROVED', reviewed_by = %s "
            "WHERE memory_id::text = %s RETURNING *",
            (str(reviewer or "admin"), str(memory_id)),
        ).fetchone()
        conn.commit()
    except (MemoryNotFoundError, MemoryValidationError):
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MemoryValidationError(f"候选记忆转正失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    try:
        await meta_service.notify_ai_index_changed()
    except Exception:  # noqa: BLE001 - 热刷新失败不阻断已提交转正
        logger.warning("记忆转正后 hot refresh cokeai 失败", exc_info=True)
    result = _row_to_memory(updated)
    result.update(
        {"success": True, "shot_id": shot_id, "few_shot_id": shot_id}
    )
    return result


async def schedule_memory_candidate(
    question: str,
    engine_mode: str = "DSL",
    dsl_json: dict[str, Any] | None = None,
    corrected_s2sql: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """异步调度别名：写入脱敏 PENDING 候选记忆。"""
    return await record_memory_candidate(
        question, engine_mode, dsl_json, corrected_s2sql, **kwargs
    )


async def reject_memory(
    memory_id: str,
    reviewer: str = "admin",
) -> dict[str, Any]:
    """审核拒绝：仅更新候选状态，不写入 Few-Shot。"""
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM ai_memory_candidate WHERE memory_id::text = %s FOR UPDATE",
            (str(memory_id),),
        ).fetchone()
        if existing is None:
            raise MemoryNotFoundError(f"候选记忆不存在：{memory_id}")
        if str(existing.get("status") or "").upper() == "APPROVED":
            raise MemoryValidationError("已转正的候选记忆不可拒绝")
        updated = conn.execute(
            "UPDATE ai_memory_candidate SET status = 'REJECTED', reviewed_by = %s "
            "WHERE memory_id::text = %s RETURNING *",
            (str(reviewer or "admin"), str(memory_id)),
        ).fetchone()
        conn.commit()
    except (MemoryNotFoundError, MemoryValidationError):
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    result = _row_to_memory(updated)
    result["success"] = True
    return result


__all__ = [
    "MemoryNotFoundError",
    "MemoryValidationError",
    "approve_memory",
    "get_memory",
    "list_memories",
    "record_memory_candidate",
    "reject_memory",
    "sanitize_memory_payload",
    "schedule_memory_candidate",
    "create_memory_candidate",
]

create_memory_candidate = record_memory_candidate
record_success_memory = record_memory_candidate
approve_candidate = approve_memory
reject_candidate = reject_memory
