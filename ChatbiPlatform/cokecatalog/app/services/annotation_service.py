"""Phase 3B-2 标注与语料导出服务。

职责：
- Bad Case 修正 DSL 干跑校验（Pydantic -> sql_router -> sql_compiler，绝不执行 SQL）；
- 审计日志在线标注，并一键沉淀至黄金标注集 / Few-Shot（异步热刷新 cokeai）；
- 黄金标注集 CRUD 与带 PII 清洗的微调 JSONL 流式导出（openai / sharegpt）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from app.db.database import get_meta_conn
from app.models.dsl import QueryDSL
from app.models.modelops import (
    ALLOWED_ANNOTATION_STATUSES,
    ALLOWED_EXPORT_FORMATS,
    ALLOWED_GOLDEN_SPLITS,
    ALLOWED_GOLDEN_STATUSES,
    ALLOWED_PROMPT_MODES,
)
from app.services import ai_client, meta_service
from app.services.ai_client import AIServiceError
from app.services.sql_compiler import CompileError, compile_sql
from app.services.sql_router import route_query

logger = logging.getLogger(__name__)


class AnnotationNotFoundError(LookupError):
    """审计日志或黄金用例不存在。"""


class AnnotationValidationError(ValueError):
    """标注、黄金集或导出参数校验失败。"""


# ---------------------------------------------------------------------------
# PII 清洗（语料脱敏红线）
# ---------------------------------------------------------------------------

_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

PHONE_TOKEN = "[PHONE_REDACTED]"
ID_CARD_TOKEN = "[ID_REDACTED]"
EMAIL_TOKEN = "[EMAIL_REDACTED]"


def redact_text(text: str) -> str:
    """替换文本中的身份证号、手机号与邮箱为脱敏占位符。"""
    if not isinstance(text, str) or not text:
        return text
    result = _ID_CARD_RE.sub(ID_CARD_TOKEN, text)
    result = _PHONE_RE.sub(PHONE_TOKEN, result)
    result = _EMAIL_RE.sub(EMAIL_TOKEN, result)
    return result


def redact_value(value: Any) -> Any:
    """递归清洗 JSON 值中的敏感字面量（含 int 形式的手机号 / 身份证号）。"""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        raw = str(value)
        if _ID_CARD_RE.fullmatch(raw):
            return ID_CARD_TOKEN
        if _PHONE_RE.fullmatch(raw):
            return PHONE_TOKEN
        return value
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_value(item) for key, item in value.items()}
    return value


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _to_iso(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _as_dict(payload: Any, exclude_unset: bool = False) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        try:
            return payload.model_dump(mode="json", exclude_unset=exclude_unset)
        except TypeError:
            return payload.model_dump(exclude_unset=exclude_unset)
    return dict(payload or {})


def _parse_json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(item) for item in error.get("loc", ()))
        msg = str(error.get("msg") or "非法值")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "；".join(parts) or str(exc)


def _parse_dsl_input(dsl_json: Any) -> dict[str, Any]:
    if isinstance(dsl_json, (dict, list)):
        data = dsl_json
    elif isinstance(dsl_json, str):
        try:
            data = json.loads(dsl_json)
        except json.JSONDecodeError as exc:
            raise AnnotationValidationError(f"dsl_json 不是合法 JSON：{exc}") from exc
    elif dsl_json is None:
        raise AnnotationValidationError("dsl_json 不能为空")
    else:
        raise AnnotationValidationError("dsl_json 必须为 JSON 对象或 JSON 字符串")
    if not isinstance(data, dict):
        raise AnnotationValidationError("dsl_json 必须为 JSON 对象")
    return data


def _validate_dsl_structure(dsl_json: Any) -> dict[str, Any]:
    data = _parse_dsl_input(dsl_json)
    try:
        QueryDSL.model_validate(data)
    except ValidationError as exc:
        raise AnnotationValidationError(
            f"DSL 结构校验失败：{_format_validation_error(exc)}"
        ) from exc
    return data


def _row_to_golden(row: Any) -> dict[str, Any]:
    previous = _parse_json_value(row["previous_dsl_json"])
    expected = _parse_json_value(row["expected_dsl_json"])
    return {
        "case_id": str(row["case_id"]),
        "domain_id": str(row.get("domain_id") or "dom_product"),
        "question": row["question"] or "",
        "previous_dsl_json": previous if isinstance(previous, dict) else None,
        "expected_dsl_json": expected if isinstance(expected, dict) else {},
        "source_audit_id": row.get("source_audit_id"),
        "tags": [str(item) for item in (row.get("tags") or [])],
        "split": str(row.get("split") or "TRAIN"),
        "status": str(row.get("status") or "DRAFT"),
        "created_by": str(row.get("created_by") or ""),
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


# ---------------------------------------------------------------------------
# DSL 干跑校验
# ---------------------------------------------------------------------------


def validate_dsl_dryrun(
    dsl_json: Any, sample_user: str | Any = "admin"
) -> dict[str, Any]:
    """DSL 干跑校验：Pydantic -> sql_router -> sql_compiler，不执行任何业务 SQL。"""
    result: dict[str, Any] = {
        "valid": False,
        "compiled_sql": None,
        "dialect": None,
        "datasource_id": None,
        "error": None,
    }
    try:
        data = _parse_dsl_input(dsl_json)
    except AnnotationValidationError as exc:
        result["error"] = str(exc)
        return result

    try:
        dsl = QueryDSL.model_validate(data)
    except ValidationError as exc:
        result["error"] = f"DSL 结构校验失败：{_format_validation_error(exc)}"
        return result

    try:
        user_for_compile = sample_user or "admin"
        plan = route_query(dsl, user_for_compile)
    except Exception as exc:  # noqa: BLE001 - 路由失败精确返回错误信息
        result["error"] = str(exc) or exc.__class__.__name__
        return result

    try:
        compiled = compile_sql(dsl, plan, user_for_compile)
    except CompileError as exc:
        result["error"] = f"SQL 编译失败：{exc}"
        return result
    except Exception as exc:  # noqa: BLE001 - 编译异常统一结构化返回
        result["error"] = f"SQL 编译失败：{exc}"
        return result

    result.update(
        {
            "valid": True,
            "compiled_sql": compiled.sql,
            "dialect": compiled.dialect,
            "datasource_id": compiled.datasource_id,
            "error": None,
        }
    )
    return result


def _load_audit_row(conn: psycopg.Connection, audit_id: Any) -> Any:
    raw = str(audit_id or "").strip()
    if not raw:
        raise AnnotationNotFoundError("audit_id 不能为空")
    row = None
    if raw.lstrip("-").isdigit():
        row = conn.execute(
            "SELECT * FROM query_audit_log WHERE log_id = %s", (int(raw),)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM query_audit_log WHERE trace_id = %s "
            "ORDER BY log_id DESC LIMIT 1",
            (raw,),
        ).fetchone()
    if row is None:
        raise AnnotationNotFoundError(f"审计日志不存在：{audit_id}")
    return row


def validate_audit_dsl(
    audit_id: Any,
    dsl_json: Any = None,
    sample_user: str = "admin",
) -> dict[str, Any]:
    """对审计日志修正 DSL 执行干跑校验（未传 dsl_json 时读取审计日志中的 DSL）。"""
    target = dsl_json
    if target is None:
        conn = get_meta_conn()
        try:
            row = _load_audit_row(conn, audit_id)
            target = _parse_json_value(row.get("corrected_dsl_json"))
            if target is None:
                target = _parse_json_value(row.get("dsl"))
        finally:
            conn.close()
    return validate_dsl_dryrun(target, sample_user)


# ---------------------------------------------------------------------------
# 在线标注与一键沉淀
# ---------------------------------------------------------------------------


def _infer_domain_id(question: str) -> str:
    text = str(question or "")
    if any(k in text for k in ("限额", "敞口限额", "使用率", "集中度")):
        return "dom_limit"
    if any(k in text for k in ("发行人", "评级", "信用", "VaR", "风险价值")):
        return "dom_credit_risk"
    if any(k in text for k in ("成交", "交易台", "资金流", "台桌", "逐笔")):
        return "dom_trade_flow"
    return "dom_product"


def _ensure_domain_id(
    conn: psycopg.Connection, requested: Any, question: str
) -> str:
    rows = conn.execute("SELECT domain_id FROM meta_domain").fetchall()
    existing = {str(row["domain_id"]) for row in rows}
    if requested is not None and str(requested).strip():
        domain_id = str(requested).strip()
        if domain_id not in existing:
            raise AnnotationValidationError(f"业务域不存在：{domain_id}")
        return domain_id
    guessed = _infer_domain_id(question)
    if guessed in existing:
        return guessed
    if "dom_product" in existing:
        return "dom_product"
    return sorted(existing)[0] if existing else "dom_product"


async def _notify_ai_refresh_async() -> None:
    try:
        await meta_service.notify_ai_index_changed()
    except Exception:  # noqa: BLE001 - 辅助刷新失败不阻断标注
        logger.warning("标注沉淀后热刷新 cokeai 失败", exc_info=True)


def _schedule_ai_refresh() -> None:
    """Fire-and-forget 热刷新 cokeai 全量快照索引。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        threading.Thread(
            target=lambda: asyncio.run(_notify_ai_refresh_async()), daemon=True
        ).start()
        return
    try:
        asyncio.get_running_loop().create_task(_notify_ai_refresh_async())
    except RuntimeError:
        threading.Thread(
            target=lambda: asyncio.run(_notify_ai_refresh_async()), daemon=True
        ).start()


def annotate_audit_log(
    audit_id: Any, payload: Any, admin_user: Any
) -> dict[str, Any]:
    """更新审计日志标注状态，并可选沉淀至黄金集 / Few-Shot。"""
    data = _as_dict(payload)
    admin_id = str(getattr(admin_user, "user_id", None) or admin_user or "admin")

    annotation_status = str(
        data.get("annotation_status") or "CORRECTED"
    ).strip().upper()
    if annotation_status not in ALLOWED_ANNOTATION_STATUSES:
        raise AnnotationValidationError(
            f"annotation_status 非法：{annotation_status}，"
            f"仅支持 {'/'.join(sorted(ALLOWED_ANNOTATION_STATUSES))}"
        )

    corrected_raw = data.get("corrected_dsl_json")
    corrected_dsl: dict[str, Any] | None = None
    if corrected_raw is not None:
        corrected_dsl = _validate_dsl_structure(corrected_raw)

    promote_to_golden = bool(data.get("promote_to_golden"))
    promote_to_few_shot = bool(data.get("promote_to_few_shot"))
    split = str(data.get("split") or "TRAIN").strip().upper()
    if split not in ALLOWED_GOLDEN_SPLITS:
        raise AnnotationValidationError("split 仅支持 TRAIN / EVAL")
    tags: list[str] = []
    for item in data.get("tags") or []:
        text = str(item).strip()
        if text and text not in tags:
            tags.append(text)

    conn = get_meta_conn()
    try:
        audit_row = _load_audit_row(conn, audit_id)
        log_id = int(audit_row["log_id"])
        audit_question = str(audit_row.get("question") or "")
        audit_dsl = _parse_json_value(audit_row.get("dsl"))

        updated = conn.execute(
            "UPDATE query_audit_log SET annotation_status = %s, "
            " corrected_dsl_json = %s, annotated_by = %s, annotated_at = now() "
            "WHERE log_id = %s RETURNING *",
            (
                annotation_status,
                Jsonb(corrected_dsl) if corrected_dsl is not None else None,
                admin_id,
                log_id,
            ),
        ).fetchone()

        golden_row = None
        few_shot_row = None

        if promote_to_golden or promote_to_few_shot:
            expected_dsl = corrected_dsl
            if expected_dsl is None:
                expected_dsl = _parse_json_value(data.get("expected_dsl_json"))
                if expected_dsl is None and isinstance(audit_dsl, dict):
                    expected_dsl = audit_dsl
            if not isinstance(expected_dsl, dict):
                raise AnnotationValidationError(
                    "沉淀黄金集 / Few-Shot 必须提供合法的 corrected_dsl_json"
                )
            expected_dsl = _validate_dsl_structure(expected_dsl)
            question = str(data.get("question") or audit_question).strip()
            if not question:
                raise AnnotationValidationError("question 不能为空")
            domain_id = _ensure_domain_id(conn, data.get("domain_id"), question)

            if promote_to_golden:
                previous_dsl = audit_dsl if isinstance(audit_dsl, dict) else None
                golden_row = conn.execute(
                    "INSERT INTO ai_golden_dataset "
                    "(domain_id, question, previous_dsl_json, expected_dsl_json, "
                    " source_audit_id, tags, split, status, created_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'VERIFIED', %s) "
                    "RETURNING *",
                    (
                        domain_id,
                        question,
                        Jsonb(previous_dsl) if previous_dsl is not None else None,
                        Jsonb(expected_dsl),
                        log_id,
                        tags,
                        split,
                        admin_id,
                    ),
                ).fetchone()

            if promote_to_few_shot:
                shot_id = (
                    str(data.get("shot_id") or "").strip()
                    or f"shot_audit_{log_id}"
                )
                note = str(
                    data.get("note")
                    or data.get("golden_note")
                    or f"由审计日志 {log_id} 在线校正沉淀"
                )
                few_shot_row = conn.execute(
                    "INSERT INTO meta_few_shot "
                    "(shot_id, domain_id, question, dsl_json, note, status) "
                    "VALUES (%s, %s, %s, %s, %s, 'ACTIVE') "
                    "ON CONFLICT (shot_id) DO UPDATE SET "
                    " domain_id = EXCLUDED.domain_id, "
                    " question = EXCLUDED.question, "
                    " dsl_json = EXCLUDED.dsl_json, "
                    " note = EXCLUDED.note, "
                    " status = 'ACTIVE', "
                    " updated_at = now() "
                    "RETURNING *",
                    (shot_id, domain_id, question, Jsonb(expected_dsl), note),
                ).fetchone()

        conn.commit()
    except AnnotationValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise AnnotationValidationError(f"标注保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if few_shot_row is not None:
        _schedule_ai_refresh()

    golden_out = _row_to_golden(golden_row) if golden_row is not None else None
    return {
        "audit_id": log_id,
        "annotation_status": annotation_status,
        "annotated_by": admin_id,
        "annotated_at": _to_iso(updated.get("annotated_at")),
        "corrected_dsl_json": corrected_dsl,
        "golden_case": golden_out,
        "golden_case_id": golden_out["case_id"] if golden_out else None,
        "few_shot_id": (
            str(few_shot_row["shot_id"]) if few_shot_row is not None else None
        ),
        "few_shot_created": few_shot_row is not None,
    }


# ---------------------------------------------------------------------------
# 黄金标注集 CRUD
# ---------------------------------------------------------------------------


def list_golden_cases(
    domain_id: str | None = None,
    split: str | None = None,
    status: str | None = None,
    tag: str | None = None,
) -> list[dict[str, Any]]:
    """筛选查询黄金标注集。"""
    clauses: list[str] = []
    params: list[Any] = []
    if domain_id:
        clauses.append("domain_id = %s")
        params.append(str(domain_id).strip())
    if split:
        split_value = str(split).strip().upper()
        if split_value not in ALLOWED_GOLDEN_SPLITS:
            raise AnnotationValidationError("split 仅支持 TRAIN / EVAL")
        clauses.append("split = %s")
        params.append(split_value)
    if status:
        status_value = str(status).strip().upper()
        if status_value not in ALLOWED_GOLDEN_STATUSES:
            raise AnnotationValidationError(
                "status 仅支持 DRAFT / VERIFIED / ARCHIVED"
            )
        clauses.append("status = %s")
        params.append(status_value)
    if tag:
        clauses.append("tags @> ARRAY[%s]::TEXT[]")
        params.append(str(tag).strip())
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            f"SELECT * FROM ai_golden_dataset {where}"
            "ORDER BY created_at DESC, case_id",
            params,
        ).fetchall()
        return [_row_to_golden(row) for row in rows]
    finally:
        conn.close()


def get_golden_case(case_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM ai_golden_dataset WHERE case_id::text = %s",
            (str(case_id),),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise AnnotationNotFoundError(f"黄金用例不存在：{case_id}")
    return _row_to_golden(row)


def create_golden_case(payload: Any, admin_user: Any = "admin") -> dict[str, Any]:
    data = _as_dict(payload)
    question = str(data.get("question") or "").strip()
    if not question:
        raise AnnotationValidationError("question 不能为空")
    domain_id = str(data.get("domain_id") or "dom_product").strip() or "dom_product"
    expected_dsl = _validate_dsl_structure(data.get("expected_dsl_json"))
    previous_raw = data.get("previous_dsl_json")
    previous_dsl: dict[str, Any] | None = None
    if previous_raw is not None:
        parsed_previous = _parse_dsl_input(previous_raw)
        previous_dsl = parsed_previous
    split = str(data.get("split") or "TRAIN").strip().upper()
    if split not in ALLOWED_GOLDEN_SPLITS:
        raise AnnotationValidationError("split 仅支持 TRAIN / EVAL")
    status = str(data.get("status") or "VERIFIED").strip().upper()
    if status not in ALLOWED_GOLDEN_STATUSES:
        raise AnnotationValidationError("status 仅支持 DRAFT / VERIFIED / ARCHIVED")
    tags: list[str] = []
    for item in data.get("tags") or []:
        text = str(item).strip()
        if text and text not in tags:
            tags.append(text)
    created_by = str(
        data.get("created_by")
        or getattr(admin_user, "user_id", None)
        or admin_user
        or "admin"
    )
    source_audit_id = data.get("source_audit_id")
    if source_audit_id in ("", None):
        source_audit_id = None
    elif not str(source_audit_id).lstrip("-").isdigit():
        raise AnnotationValidationError("source_audit_id 必须为整数")
    else:
        source_audit_id = int(source_audit_id)

    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO ai_golden_dataset "
            "(domain_id, question, previous_dsl_json, expected_dsl_json, "
            " source_audit_id, tags, split, status, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                domain_id,
                question,
                Jsonb(previous_dsl) if previous_dsl is not None else None,
                Jsonb(expected_dsl),
                source_audit_id,
                tags,
                split,
                status,
                created_by,
            ),
        ).fetchone()
        conn.commit()
        return _row_to_golden(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise AnnotationValidationError(f"黄金用例保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_golden_case(case_id: str, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    if hasattr(payload, "model_fields_set"):
        data = {
            key: value
            for key, value in _as_dict(payload).items()
            if key in payload.model_fields_set
        }
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM ai_golden_dataset WHERE case_id::text = %s",
            (str(case_id),),
        ).fetchone()
        if existing is None:
            raise AnnotationNotFoundError(f"黄金用例不存在：{case_id}")

        updates: dict[str, Any] = {}
        if "domain_id" in data and data["domain_id"] is not None:
            domain_id = str(data["domain_id"]).strip()
            if not domain_id:
                raise AnnotationValidationError("domain_id 不能为空")
            updates["domain_id"] = domain_id
        if "question" in data and data["question"] is not None:
            question = str(data["question"]).strip()
            if not question:
                raise AnnotationValidationError("question 不能为空")
            updates["question"] = question
        if "expected_dsl_json" in data and data["expected_dsl_json"] is not None:
            updates["expected_dsl_json"] = Jsonb(
                _validate_dsl_structure(data["expected_dsl_json"])
            )
        if "previous_dsl_json" in data:
            previous_raw = data["previous_dsl_json"]
            updates["previous_dsl_json"] = (
                Jsonb(_parse_dsl_input(previous_raw))
                if previous_raw is not None
                else None
            )
        if "split" in data and data["split"] is not None:
            split = str(data["split"]).strip().upper()
            if split not in ALLOWED_GOLDEN_SPLITS:
                raise AnnotationValidationError("split 仅支持 TRAIN / EVAL")
            updates["split"] = split
        if "status" in data and data["status"] is not None:
            status = str(data["status"]).strip().upper()
            if status not in ALLOWED_GOLDEN_STATUSES:
                raise AnnotationValidationError(
                    "status 仅支持 DRAFT / VERIFIED / ARCHIVED"
                )
            updates["status"] = status
        if "tags" in data and data["tags"] is not None:
            tags: list[str] = []
            for item in data["tags"] or []:
                text = str(item).strip()
                if text and text not in tags:
                    tags.append(text)
            updates["tags"] = tags

        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [str(case_id)]
            row = conn.execute(
                f"UPDATE ai_golden_dataset SET {set_clause}, updated_at = now() "
                "WHERE case_id::text = %s RETURNING *",
                params,
            ).fetchone()
            conn.commit()
            return _row_to_golden(row)
        return _row_to_golden(existing)
    except (AnnotationValidationError, AnnotationNotFoundError):
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise AnnotationValidationError(f"黄金用例更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_golden_case(case_id: str) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM ai_golden_dataset WHERE case_id::text = %s",
            (str(case_id),),
        ).fetchone()
        if existing is None:
            raise AnnotationNotFoundError(f"黄金用例不存在：{case_id}")
        conn.execute(
            "DELETE FROM ai_golden_dataset WHERE case_id::text = %s",
            (str(case_id),),
        )
        conn.commit()
    except AnnotationNotFoundError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 微调 JSONL 流式导出（PII 清洗 + 训推一致 Prompt）
# ---------------------------------------------------------------------------


def _fallback_prompt(
    question: str,
    previous_dsl: dict[str, Any] | None,
    prompt_mode: str,
) -> tuple[str, str]:
    """cokeai Prompt 预览暂不可用时的确定性兜底模板。"""
    if prompt_mode == "COMPACT_LORA":
        system_prompt = (
            "你是金融问数语义解析器。仅输出符合动态 JSON Schema 的 QueryDSL JSON，"
            "禁止输出 SQL 或解释文字。"
        )
    else:
        system_prompt = (
            "你是金融智能问数平台的语义解析器。你只能输出一个符合 QueryDSL JSON Schema "
            "的 JSON 对象，严禁输出 SQL、严禁输出任何解释文字。\n"
            "1. 所有 pool_id、time_pool_id 必须严格取自召回语义字段清单，禁止编造不存在的语义字段。\n"
            "2. 不输出 group_by 字段（由确定性编译器自动推导）；filters.conditions[].value 必须为数组。\n"
            "3. 时间范围 type 只能为 LATEST、RELATIVE、YTD、ABSOLUTE。\n"
            "4. 衍生公式池直接引用其 pool_id，不要再套聚合函数。"
        )
    user_prompt = question
    if isinstance(previous_dsl, dict) and previous_dsl:
        user_prompt = (
            f"{question}\n\n【上一轮 DSL】\n"
            f"{json.dumps(previous_dsl, ensure_ascii=False)}"
        )
    return system_prompt, user_prompt


def _resolve_prompts(
    question: str,
    previous_dsl: dict[str, Any] | None,
    prompt_mode: str,
) -> tuple[str, str]:
    try:
        preview = ai_client.preview_prompt_sync(
            question,
            previous_dsl=previous_dsl,
            prompt_mode=prompt_mode,
            top_k=15,
        )
        system_prompt = str(preview.get("system_prompt") or "").strip()
        user_prompt = str(preview.get("user_prompt") or "").strip()
        if system_prompt and user_prompt:
            return system_prompt, user_prompt
    except AIServiceError as exc:
        logger.warning("cokeai Prompt 预览不可用，降级本地模板导出：%s", exc)
    except Exception as exc:  # noqa: BLE001 - 预览失败不阻断导出
        logger.warning("cokeai Prompt 预览异常，降级本地模板导出：%s", exc)
    return _fallback_prompt(question, previous_dsl, prompt_mode)


def _build_export_line(
    row: Any,
    *,
    fmt: str,
    prompt_mode: str,
) -> str:
    question_redacted = redact_text(str(row["question"] or ""))
    previous_dsl = _parse_json_value(row.get("previous_dsl_json"))
    if not isinstance(previous_dsl, dict):
        previous_dsl = None
    if previous_dsl is not None:
        previous_dsl = redact_value(previous_dsl)

    expected_dsl = _parse_json_value(row.get("expected_dsl_json"))
    expected_dsl = redact_value(expected_dsl if isinstance(expected_dsl, dict) else {})

    system_prompt, user_prompt = _resolve_prompts(
        question_redacted, previous_dsl, prompt_mode
    )
    # 兜底二次清洗，确保 Prompt 中绝不残留明文敏感信息
    system_prompt = redact_text(system_prompt)
    user_prompt = redact_text(user_prompt)
    assistant_content = json.dumps(
        expected_dsl, ensure_ascii=False, separators=(",", ":")
    )

    if fmt == "openai":
        record: dict[str, Any] = {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
                {"role": "assistant", "content": assistant_content},
            ]
        }
    else:
        record = {
            "conversations": [
                {"from": "system", "value": system_prompt},
                {"from": "human", "value": user_prompt},
                {"from": "gpt", "value": assistant_content},
            ]
        }
    line = json.dumps(record, ensure_ascii=False)
    # 最终输出行再做一次脱敏防御（占位符位于 JSON 字符串内，不破坏 JSON 合法性）
    return redact_text(line)


def export_training_jsonl(
    domain_id: str | None = None,
    split: str | None = None,
    fmt: str = "openai",
    prompt_mode: str = "FULL",
) -> Iterator[str]:
    """按业务域 / split 流式导出带 PII 清洗的微调 JSONL。"""
    fmt_value = str(fmt or "openai").strip().lower()
    if fmt_value not in ALLOWED_EXPORT_FORMATS:
        raise AnnotationValidationError("导出格式仅支持 openai / sharegpt")
    mode_value = str(prompt_mode or "FULL").strip().upper()
    if mode_value not in ALLOWED_PROMPT_MODES:
        raise AnnotationValidationError("prompt_mode 仅支持 FULL / COMPACT_LORA")
    split_value: str | None = None
    if split is not None and str(split).strip():
        split_value = str(split).strip().upper()
        if split_value not in ALLOWED_GOLDEN_SPLITS:
            raise AnnotationValidationError("split 仅支持 TRAIN / EVAL")

    clauses = ["status <> 'ARCHIVED'"]
    params: list[Any] = []
    if domain_id and str(domain_id).strip():
        clauses.append("domain_id = %s")
        params.append(str(domain_id).strip())
    if split_value:
        clauses.append("split = %s")
        params.append(split_value)
    where = " AND ".join(clauses)

    conn = get_meta_conn()
    try:
        rows = conn.execute(
            f"SELECT * FROM ai_golden_dataset WHERE {where} "
            "ORDER BY created_at ASC, case_id ASC",
            params,
        ).fetchall()
    finally:
        conn.close()

    def _generate() -> Iterator[str]:
        for row in rows:
            yield _build_export_line(row, fmt=fmt_value, prompt_mode=mode_value) + "\n"

    return _generate()
