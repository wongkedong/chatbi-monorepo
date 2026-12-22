"""Phase 10A Task 2：第 7 个资产模块「业务口径与规则」服务。

覆盖三类规则：
- NAMED_FILTER：命名筛选（如「存续产品」），必须包含非空 trigger_keywords 与 rule_prompt_text；
- DEFAULT_SCOPE：实体默认防坑条件（如未指定日期默认最新交易日），必须绑定 entity_id；
- TERM_CONVENTION：业务术语与时间口径（如今年以来 YTD）；
- 若提供 filter_expr_json，递归校验其中引用的所有 pool_id 均存在于 meta_field_pool。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.db.database import get_meta_conn

ALLOWED_RULE_TYPES = {"NAMED_FILTER", "DEFAULT_SCOPE", "TERM_CONVENTION"}
_POOL_ID_KEYS = {"pool_id", "time_pool_id", "value_pool_id", "target_pool_id"}
_POOL_IDS_KEYS = {"pool_ids", "time_pool_ids", "target_pool_ids"}


class BusinessRuleNotFoundError(LookupError):
    """业务口径规则不存在。"""


class BusinessRuleValidationError(ValueError):
    """业务口径规则校验失败。"""


def _to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _normalize_keywords(raw: Any) -> list[str]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = [item.strip() for item in text.split(",") if item.strip()]
        raw = parsed if isinstance(parsed, list) else []
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for item in raw:
        word = str(item).strip()
        if word and word not in result:
            result.append(word)
    return result


def _normalize_filter_expr(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BusinessRuleValidationError(
                "filter_expr_json 必须为合法 JSON 对象"
            ) from exc
    if not isinstance(raw, dict):
        raise BusinessRuleValidationError("filter_expr_json 必须为 JSON 对象")
    return raw


def _collect_pool_ids(expr: Any) -> list[str]:
    """递归提取 filter_expr_json 中引用的所有语义字段 pool_id。"""
    found: list[str] = []

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in found:
            found.append(text)

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            key_text = str(key or "").strip().lower()
            if key_text in _POOL_ID_KEYS or key_text.endswith("_pool_id"):
                if isinstance(value, str):
                    _add(value)
            elif key_text in _POOL_IDS_KEYS or key_text.endswith("_pool_ids"):
                if isinstance(value, str):
                    _add(value)
                elif isinstance(value, list):
                    for item in value:
                        _add(item)
            _walk(value)

    _walk(expr)
    return found


def _row_to_rule(row: Any) -> dict[str, Any]:
    raw_expr = row.get("filter_expr_json")
    if isinstance(raw_expr, str):
        try:
            raw_expr = json.loads(raw_expr)
        except json.JSONDecodeError:
            raw_expr = {}
    return {
        "rule_id": str(row["rule_id"]),
        "rule_name": str(row.get("rule_name") or ""),
        "rule_type": str(row.get("rule_type") or ""),
        "domain_id": row.get("domain_id"),
        "entity_id": row.get("entity_id"),
        "trigger_keywords": [
            str(item) for item in (row.get("trigger_keywords") or [])
        ],
        "filter_expr_json": raw_expr if isinstance(raw_expr, dict) else {},
        "rule_prompt_text": str(row.get("rule_prompt_text") or ""),
        "is_active": bool(row.get("is_active", True)),
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _validate_rule(conn: Any, rule: dict[str, Any]) -> None:
    rule_name = str(rule.get("rule_name") or "").strip()
    if not rule_name:
        raise BusinessRuleValidationError("rule_name 不能为空")
    rule_type = str(rule.get("rule_type") or "").strip().upper()
    if rule_type not in ALLOWED_RULE_TYPES:
        raise BusinessRuleValidationError(
            "rule_type 仅支持 NAMED_FILTER / DEFAULT_SCOPE / TERM_CONVENTION"
        )
    prompt_text = str(rule.get("rule_prompt_text") or "").strip()
    trigger_keywords = _normalize_keywords(rule.get("trigger_keywords"))
    entity_id = str(rule.get("entity_id") or "").strip() or None

    if rule_type == "NAMED_FILTER":
        if not trigger_keywords:
            raise BusinessRuleValidationError(
                "NAMED_FILTER 规则必须包含非空 trigger_keywords"
            )
        if not prompt_text:
            raise BusinessRuleValidationError(
                "NAMED_FILTER 规则必须包含非空 rule_prompt_text"
            )
    if rule_type == "DEFAULT_SCOPE":
        if not entity_id:
            raise BusinessRuleValidationError(
                "DEFAULT_SCOPE 规则必须绑定 entity_id"
            )
    if not prompt_text:
        raise BusinessRuleValidationError("rule_prompt_text 不能为空")
    if entity_id:
        exists = conn.execute(
            "SELECT 1 FROM meta_entity WHERE entity_id = %s", (entity_id,)
        ).fetchone()
        if exists is None:
            raise BusinessRuleValidationError(f"绑定业务实体不存在：{entity_id}")

    filter_expr = _normalize_filter_expr(rule.get("filter_expr_json"))
    pool_ids = _collect_pool_ids(filter_expr)
    missing: list[str] = []
    for pool_id in pool_ids:
        row = conn.execute(
            "SELECT 1 FROM meta_field_pool WHERE pool_id = %s", (pool_id,)
        ).fetchone()
        if row is None:
            missing.append(pool_id)
    if missing:
        raise BusinessRuleValidationError(
            "filter_expr_json 引用了不存在的语义字段 pool_id：" + ", ".join(missing)
        )


def list_business_rules(
    rule_type: str | None = None,
    domain_id: str | None = None,
    entity_id: str | None = None,
    is_active: bool | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if rule_type is not None and str(rule_type).strip():
        type_text = str(rule_type).strip().upper()
        if type_text not in ALLOWED_RULE_TYPES:
            raise BusinessRuleValidationError(
                "rule_type 仅支持 NAMED_FILTER / DEFAULT_SCOPE / TERM_CONVENTION"
            )
        clauses.append("rule_type = %s")
        params.append(type_text)
    if domain_id is not None and str(domain_id).strip():
        clauses.append("domain_id = %s")
        params.append(str(domain_id).strip())
    if entity_id is not None and str(entity_id).strip():
        clauses.append("entity_id = %s")
        params.append(str(entity_id).strip())
    if is_active is not None:
        clauses.append("is_active = %s")
        params.append(bool(is_active))
    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            f"SELECT * FROM meta_business_rule{where_sql} "
            "ORDER BY rule_type, rule_id",
            tuple(params),
        ).fetchall()
        return [_row_to_rule(row) for row in rows]
    finally:
        conn.close()


def get_business_rule(rule_id: str) -> dict[str, Any]:
    rule_key = str(rule_id or "").strip()
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_business_rule WHERE rule_id = %s", (rule_key,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise BusinessRuleNotFoundError(f"业务口径规则不存在：{rule_key}")
    return _row_to_rule(row)


def create_business_rule(payload: Any) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        data = payload.model_dump()
    else:
        data = dict(payload or {})
    rule_id = str(data.get("rule_id") or "").strip() or (
        f"rule_{uuid.uuid4().hex[:12]}"
    )
    rule_name = str(data.get("rule_name") or "").strip()
    rule_type = str(data.get("rule_type") or "").strip().upper()
    domain_id = str(data.get("domain_id") or "").strip() or None
    entity_id = str(data.get("entity_id") or "").strip() or None
    trigger_keywords = _normalize_keywords(data.get("trigger_keywords"))
    filter_expr = _normalize_filter_expr(data.get("filter_expr_json"))
    rule_prompt_text = str(data.get("rule_prompt_text") or "").strip()
    is_active = bool(data.get("is_active", True))

    conn = get_meta_conn()
    try:
        duplicate = conn.execute(
            "SELECT 1 FROM meta_business_rule WHERE rule_id = %s", (rule_id,)
        ).fetchone()
        if duplicate is not None:
            raise BusinessRuleValidationError(f"业务口径规则已存在：{rule_id}")
        _validate_rule(
            conn,
            {
                "rule_name": rule_name,
                "rule_type": rule_type,
                "entity_id": entity_id,
                "trigger_keywords": trigger_keywords,
                "filter_expr_json": filter_expr,
                "rule_prompt_text": rule_prompt_text,
            },
        )
        conn.execute(
            "INSERT INTO meta_business_rule "
            "(rule_id, rule_name, rule_type, domain_id, entity_id, "
            " trigger_keywords, filter_expr_json, rule_prompt_text, is_active) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                rule_id,
                rule_name,
                rule_type,
                domain_id,
                entity_id,
                trigger_keywords,
                Jsonb(filter_expr),
                rule_prompt_text,
                is_active,
            ),
        )
        conn.commit()
    except BusinessRuleValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise BusinessRuleValidationError(f"业务口径规则保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_business_rule(rule_id)


def update_business_rule(rule_id: str, payload: Any) -> dict[str, Any]:
    rule_key = str(rule_id or "").strip()
    if hasattr(payload, "model_dump"):
        data = payload.model_dump(exclude_unset=True)
    else:
        data = dict(payload or {})

    conn = get_meta_conn()
    try:
        existing_row = conn.execute(
            "SELECT * FROM meta_business_rule WHERE rule_id = %s", (rule_key,)
        ).fetchone()
        if existing_row is None:
            raise BusinessRuleNotFoundError(f"业务口径规则不存在：{rule_key}")
        existing = _row_to_rule(existing_row)

        merged = dict(existing)
        if "rule_name" in data and data["rule_name"] is not None:
            merged["rule_name"] = str(data["rule_name"]).strip()
        if "rule_type" in data and data["rule_type"] is not None:
            merged["rule_type"] = str(data["rule_type"]).strip().upper()
        if "domain_id" in data:
            merged["domain_id"] = (
                str(data["domain_id"]).strip()
                if data["domain_id"] not in (None, "")
                else None
            )
        if "entity_id" in data:
            merged["entity_id"] = (
                str(data["entity_id"]).strip()
                if data["entity_id"] not in (None, "")
                else None
            )
        if "trigger_keywords" in data and data["trigger_keywords"] is not None:
            merged["trigger_keywords"] = _normalize_keywords(data["trigger_keywords"])
        if "filter_expr_json" in data:
            merged["filter_expr_json"] = _normalize_filter_expr(
                data["filter_expr_json"]
            )
        if "rule_prompt_text" in data and data["rule_prompt_text"] is not None:
            merged["rule_prompt_text"] = str(data["rule_prompt_text"]).strip()
        if "is_active" in data and data["is_active"] is not None:
            merged["is_active"] = bool(data["is_active"])

        _validate_rule(conn, merged)
        conn.execute(
            "UPDATE meta_business_rule SET "
            "rule_name = %s, rule_type = %s, domain_id = %s, entity_id = %s, "
            "trigger_keywords = %s, filter_expr_json = %s, rule_prompt_text = %s, "
            "is_active = %s, updated_at = now() WHERE rule_id = %s",
            (
                merged["rule_name"],
                merged["rule_type"],
                merged.get("domain_id"),
                merged.get("entity_id"),
                _normalize_keywords(merged.get("trigger_keywords")),
                Jsonb(_normalize_filter_expr(merged.get("filter_expr_json"))),
                merged["rule_prompt_text"],
                bool(merged.get("is_active", True)),
                rule_key,
            ),
        )
        conn.commit()
    except (BusinessRuleNotFoundError, BusinessRuleValidationError):
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise BusinessRuleValidationError(f"业务口径规则更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_business_rule(rule_key)


def delete_business_rule(rule_id: str) -> None:
    rule_key = str(rule_id or "").strip()
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_business_rule WHERE rule_id = %s", (rule_key,)
        ).fetchone()
        if existing is None:
            raise BusinessRuleNotFoundError(f"业务口径规则不存在：{rule_key}")
        conn.execute(
            "DELETE FROM meta_business_rule WHERE rule_id = %s", (rule_key,)
        )
        conn.commit()
    except BusinessRuleNotFoundError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


__all__ = [
    "ALLOWED_RULE_TYPES",
    "BusinessRuleNotFoundError",
    "BusinessRuleValidationError",
    "create_business_rule",
    "delete_business_rule",
    "get_business_rule",
    "list_business_rules",
    "update_business_rule",
]
