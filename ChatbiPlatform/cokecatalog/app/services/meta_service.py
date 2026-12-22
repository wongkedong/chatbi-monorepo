"""元数据 CRUD 服务（PostgreSQL chatbi_meta）：语义字段、数据对象、池映射、关联拓扑边。

- 数据对象保存前通过 ``wh_ro_pool`` 执行 PostgreSQL ``EXPLAIN`` 预检并读取返回列；
- 映射保存时强制校验同一语义字段只能存在一条主映射（服务层 + 部分唯一索引双保险）；
- 语义字段增删改后通过 ``ai_client`` 异步通知 cokeai 刷新内存召回索引。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.security.crypto import CryptoError, encrypt_secret
from app.services import ai_client, sql_expander

logger = logging.getLogger(__name__)


class MetaNotFoundError(LookupError):
    """元数据记录不存在。"""


class MetaValidationError(ValueError):
    """元数据校验失败。"""


_ALLOWED_LOCK_LEVELS = {"HARD", "SOFT"}
_ALLOWED_CARDINALITIES = {"1:1", "1:N", "N:1", "N:M"}
_ALLOWED_JOIN_TYPES = {"LEFT", "INNER"}
_ALLOWED_TIME_ALIGN_MODES = {"NONE", "COMMON_WATERMARK"}
_ALLOWED_ROUTE_PRIORITIES = {"NORMAL", "PREFERRED"}
_ALLOWED_POOL_KINDS = {"BASE", "FORMULA"}
_ALLOWED_ADDITIVITIES = {
    "ADDITIVE",
    "SEMI_ADDITIVE_LAST",
    "SEMI_ADDITIVE_AVG",
    "NON_ADDITIVE",
}
_FORMULA_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ALLOWED_MASKING_RULES = {"NONE", "PHONE", "ID_CARD", "NAME", "EMAIL", "HASH"}
_ALLOWED_RLS_VALUE_TYPES = {"STRING", "NUMBER"}
_ALLOWED_SCOPE_TYPES = {"LOCAL_FIELD", "SHARED_POOL"}
_DEFAULT_DATASOURCE_PORTS = {"postgres": 5432, "mysql": 3306, "clickhouse": 8123}


def _as_dict(payload: Any, exclude_unset: bool = False) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        return payload.model_dump(exclude_unset=exclude_unset)
    return dict(payload)


def _to_iso(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _parse_optional_date(value: Any, field_name: str = "latest_biz_date") -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise MetaValidationError(f"{field_name} 必须为 YYYY-MM-DD 格式日期") from exc


def _row_to_pool(row: Any) -> dict[str, Any]:
    enum_values = row["enum_values"]
    if isinstance(enum_values, str):
        try:
            enum_values = json.loads(enum_values)
        except json.JSONDecodeError:
            enum_values = None
    formula_deps = row.get("formula_deps")
    if isinstance(formula_deps, str):
        try:
            parsed = json.loads(formula_deps)
            formula_deps = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            formula_deps = [item.strip() for item in formula_deps.split(",") if item.strip()]
    return {
        "pool_id": row["pool_id"],
        "pool_name": row["pool_name"],
        "pool_desc": row["pool_desc"] or "",
        "data_type": row["data_type"] or "STRING",
        "unit": row["unit"],
        "lock_level": row["lock_level"],
        "is_time_axis": bool(row["is_time_axis"]),
        "synonyms": [str(item) for item in (row["synonyms"] or [])],
        "enum_values": enum_values if isinstance(enum_values, dict) else None,
        "status": row["status"],
        "domain_id": str(row.get("domain_id") or ""),
        "pool_kind": str(row.get("pool_kind") or "BASE"),
        "formula_expr": row.get("formula_expr"),
        "formula_deps": [str(item) for item in (formula_deps or [])],
        "additivity": str(row.get("additivity") or "ADDITIVE"),
        "entity_index_key": row.get("entity_index_key"),
        "masking_rule": str(row.get("masking_rule") or "NONE"),
        "unmask_roles": [str(item) for item in (row.get("unmask_roles") or [])],
        "scope_type": str(row.get("scope_type") or "SHARED_POOL"),
        "owner_object_id": row.get("owner_object_id"),
        "column_comment": str(row.get("column_comment") or ""),
        "entity_id": row.get("entity_id"),
        "dict_id": row.get("dict_id"),
        "group_id": row.get("group_id"),
        "ai_visible": bool(row.get("ai_visible", True)),
        "is_join_only": bool(row.get("is_join_only", False)),
        "created_at": _to_iso(row["created_at"]),
        "updated_at": _to_iso(row["updated_at"]),
    }


def _row_to_object(row: Any) -> dict[str, Any]:
    return {
        "obj_id": row["obj_id"],
        "obj_name": row["obj_name"],
        "obj_desc": row["obj_desc"] or "",
        "table_name": row["table_name"] or "",
        "sql_template": row["sql_template"],
        "grain": row["grain"],
        "layer_weight": int(row["layer_weight"]),
        "latest_biz_date": _to_iso(row["latest_biz_date"]),
        "rls_policy_key": row["rls_policy_key"],
        "status": row["status"],
        "domain_id": str(row.get("domain_id") or "dom_product"),
        "datasource_id": str(row.get("datasource_id") or "ds_default_pg"),
        "created_at": _to_iso(row["created_at"]),
        "updated_at": _to_iso(row["updated_at"]),
    }


def _row_to_mapping(row: Any) -> dict[str, Any]:
    keys = row.keys()
    result: dict[str, Any] = {
        "mapping_id": row["mapping_id"],
        "pool_id": row["pool_id"],
        "obj_id": row["obj_id"],
        "field_name": row["field_name"],
        "is_primary": bool(row["is_primary"]),
        "created_at": _to_iso(row["created_at"]),
    }
    if "pool_name" in keys:
        result["pool_name"] = row["pool_name"]
    if "obj_name" in keys:
        result["obj_name"] = row["obj_name"]
    return result


def _row_to_edge(row: Any) -> dict[str, Any]:
    raw_keys = row["join_keys"]
    if isinstance(raw_keys, str):
        try:
            join_keys = json.loads(raw_keys)
        except json.JSONDecodeError:
            join_keys = []
    else:
        join_keys = raw_keys
    if not isinstance(join_keys, list):
        join_keys = []
    return {
        "edge_id": row["edge_id"],
        "left_obj_id": row["left_obj_id"],
        "right_obj_id": row["right_obj_id"],
        "cardinality": row["cardinality"],
        "join_keys": join_keys,
        "join_keys_json": json.dumps(join_keys, ensure_ascii=False),
        "description": row["description"] or "",
        "relation_label": str(row.get("relation_label") or ""),
        "time_align_mode": str(row.get("time_align_mode") or "NONE"),
        "route_priority": str(row.get("route_priority") or "NORMAL"),
        "join_type": str(row.get("join_type") or "INNER"),
        "created_at": _to_iso(row["created_at"]),
    }


def _enum_param(enum_values: Any) -> Jsonb | None:
    if enum_values is None:
        return None
    if not isinstance(enum_values, dict):
        raise MetaValidationError("enum_values 必须为对象或 null")
    return Jsonb(enum_values)


# ---------------------------------------------------------------------------
# 语义字段 CRUD
# ---------------------------------------------------------------------------


def list_pools() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute("SELECT * FROM meta_field_pool ORDER BY pool_id").fetchall()
        return [_row_to_pool(row) for row in rows]
    finally:
        conn.close()


def get_active_pools_snapshot() -> list[dict[str, Any]]:
    """返回所有 ACTIVE 语义字段精简列表，供 cokeai 内存索引同步（兼容旧接口）。"""
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_field_pool WHERE status = 'ACTIVE' ORDER BY pool_id"
        ).fetchall()
        pools = [_row_to_pool(row) for row in rows]
    finally:
        conn.close()
    return [
        {
            "pool_id": pool["pool_id"],
            "pool_name": pool["pool_name"],
            "pool_desc": pool["pool_desc"],
            "data_type": pool["data_type"],
            "unit": pool["unit"],
            "lock_level": pool["lock_level"],
            "is_time_axis": pool["is_time_axis"],
            "synonyms": pool["synonyms"],
            "enum_values": pool["enum_values"],
            "status": pool["status"],
            "domain_id": pool["domain_id"],
            "pool_kind": pool["pool_kind"],
            "formula_expr": pool["formula_expr"],
            "formula_deps": pool["formula_deps"],
            "additivity": pool["additivity"],
            "entity_index_key": pool["entity_index_key"],
            "masking_rule": pool["masking_rule"],
            "unmask_roles": pool["unmask_roles"],
            "scope_type": pool["scope_type"],
            "owner_object_id": pool["owner_object_id"],
            "column_comment": pool["column_comment"],
            "entity_id": pool.get("entity_id"),
            "dict_id": pool.get("dict_id"),
            "group_id": pool.get("group_id"),
            "ai_visible": bool(pool.get("ai_visible", True)),
            "is_join_only": bool(pool.get("is_join_only", False)),
        }
        for pool in pools
    ]


async def notify_ai_index_changed() -> bool:
    """元数据变更后向 cokeai 推送全量快照（失败不阻断 CRUD）。"""
    try:
        snapshot = get_full_snapshot()
    except Exception:  # noqa: BLE001
        logger.warning("构建全量元数据快照失败，跳过 AI 索引热同步", exc_info=True)
        return False
    return await ai_client.notify_reload(snapshot)


def get_pool(pool_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_field_pool WHERE pool_id = %s", (pool_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise MetaNotFoundError(f"语义字段不存在：{pool_id}")
    return _row_to_pool(row)


def _normalize_formula_deps(raw: Any, formula_expr: str) -> list[str]:
    deps: list[str] = []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = [item.strip() for item in raw.split(",") if item.strip()]
    elif isinstance(raw, (list, tuple, set)):
        parsed = raw
    else:
        parsed = []
    if isinstance(parsed, (list, tuple, set)):
        for item in parsed:
            text = str(item).strip()
            if text and text not in deps:
                deps.append(text)
    for item in _FORMULA_PLACEHOLDER_RE.findall(formula_expr or ""):
        if item not in deps:
            deps.append(item)
    return deps


def _validate_formula_pool_config(
    conn: Any,
    pool_id: str,
    pool_kind: str,
    formula_expr: Any,
    formula_deps: Any,
) -> tuple[str | None, list[str]]:
    """校验 FORMULA 语义字段：依赖存在、不能自依赖、无循环依赖。"""
    if pool_kind != "FORMULA":
        return None, []
    expr = str(formula_expr or "").strip()
    if not expr:
        raise MetaValidationError("FORMULA 语义字段必须提供 formula_expr")
    deps = _normalize_formula_deps(formula_deps, expr)
    if not deps:
        raise MetaValidationError("FORMULA 语义字段必须提供公式依赖 formula_deps")

    rows = conn.execute(
        "SELECT pool_id, pool_kind, formula_expr, formula_deps FROM meta_field_pool"
    ).fetchall()
    all_pool_ids = {row["pool_id"] for row in rows}
    graph: dict[str, list[str]] = {}
    for row in rows:
        row_id = row["pool_id"]
        if row_id == pool_id:
            continue
        if str(row.get("pool_kind") or "BASE").upper() == "FORMULA":
            graph[row_id] = _normalize_formula_deps(
                row.get("formula_deps"), str(row.get("formula_expr") or "")
            )
    graph[pool_id] = deps

    for dep in deps:
        if dep == pool_id:
            raise MetaValidationError(f"衍生公式池 {pool_id} 不能依赖自身")
        if dep not in all_pool_ids and dep not in graph:
            raise MetaValidationError(f"衍生公式池 {pool_id} 依赖的语义字段不存在：{dep}")

    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> None:
        if node in visiting:
            raise MetaValidationError(f"衍生公式存在循环依赖：{node}")
        if node in visited:
            return
        visiting.add(node)
        for next_node in graph.get(node, []):
            if next_node in graph:
                dfs(next_node)
        visiting.remove(node)
        visited.add(node)

    dfs(pool_id)
    return expr, deps


def create_pool(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    pool_id = str(data.get("pool_id") or "").strip()
    pool_name = str(data.get("pool_name") or "").strip()
    if not pool_id:
        raise MetaValidationError("pool_id 不能为空")
    if not pool_name:
        raise MetaValidationError("pool_name 不能为空")
    lock_level = str(data.get("lock_level") or "SOFT").upper()
    if lock_level not in _ALLOWED_LOCK_LEVELS:
        raise MetaValidationError("lock_level 只能是 HARD 或 SOFT")
    synonyms = data.get("synonyms") or []
    if not isinstance(synonyms, list):
        raise MetaValidationError("synonyms 必须为字符串数组")
    enum_param = _enum_param(data.get("enum_values"))
    domain_id = str(data.get("domain_id") or "dom_product").strip()
    if not domain_id:
        raise MetaValidationError("domain_id 不能为空")
    pool_kind = str(data.get("pool_kind") or "BASE").strip().upper()
    if pool_kind not in _ALLOWED_POOL_KINDS:
        raise MetaValidationError("pool_kind 只能是 BASE 或 FORMULA")
    additivity = str(data.get("additivity") or "ADDITIVE").strip().upper()
    if additivity not in _ALLOWED_ADDITIVITIES:
        raise MetaValidationError(
            "additivity 只能是 ADDITIVE / SEMI_ADDITIVE_LAST / "
            "SEMI_ADDITIVE_AVG / NON_ADDITIVE"
        )
    entity_index_key = str(data.get("entity_index_key") or "").strip() or None
    masking_rule = str(data.get("masking_rule") or "NONE").strip().upper()
    if masking_rule not in _ALLOWED_MASKING_RULES:
        raise MetaValidationError(
            "masking_rule 只能是 NONE / PHONE / ID_CARD / NAME / EMAIL / HASH"
        )
    unmask_roles_raw = data.get("unmask_roles") or []
    if not isinstance(unmask_roles_raw, list):
        raise MetaValidationError("unmask_roles 必须为字符串数组")
    unmask_roles = [
        str(item).strip().upper() for item in unmask_roles_raw if str(item).strip()
    ]
    scope_type = str(data.get("scope_type") or "SHARED_POOL").strip().upper()
    if scope_type not in _ALLOWED_SCOPE_TYPES:
        raise MetaValidationError("scope_type 只能是 LOCAL_FIELD 或 SHARED_POOL")
    owner_object_id = str(data.get("owner_object_id") or "").strip() or None
    if scope_type == "LOCAL_FIELD":
        if not owner_object_id:
            raise MetaValidationError("LOCAL_FIELD 语义字段必须指定 owner_object_id")
    else:
        owner_object_id = None
    column_comment = str(data.get("column_comment") or "").strip()
    entity_id = str(data.get("entity_id") or "").strip() or None
    dict_id = str(data.get("dict_id") or "").strip() or None
    group_id = str(data.get("group_id") or "").strip() or None
    fields_set = set(getattr(payload, "model_fields_set", data.keys()))
    is_join_only = bool(data.get("is_join_only", False))
    if is_join_only and "ai_visible" not in fields_set:
        ai_visible = False
    else:
        ai_visible = bool(data.get("ai_visible", True))

    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_field_pool WHERE pool_id = %s", (pool_id,)
        ).fetchone()
        if exists:
            raise MetaValidationError(f"语义字段已存在：{pool_id}")
        if entity_id:
            entity_exists = conn.execute(
                "SELECT 1 FROM meta_entity WHERE entity_id = %s", (entity_id,)
            ).fetchone()
            if entity_exists is None:
                raise MetaValidationError(f"所属业务实体不存在：{entity_id}")
        if dict_id:
            dict_exists = conn.execute(
                "SELECT 1 FROM meta_dictionary WHERE dict_id = %s", (dict_id,)
            ).fetchone()
            if dict_exists is None:
                raise MetaValidationError(f"标准字典不存在：{dict_id}")
        if group_id:
            group_exists = conn.execute(
                "SELECT 1 FROM meta_field_group WHERE group_id = %s", (group_id,)
            ).fetchone()
            if group_exists is None:
                raise MetaValidationError(f"字段分组不存在：{group_id}")
        if owner_object_id:
            owner_exists = conn.execute(
                "SELECT 1 FROM meta_data_object WHERE obj_id = %s",
                (owner_object_id,),
            ).fetchone()
            if owner_exists is None:
                raise MetaValidationError(f"所属数据对象不存在：{owner_object_id}")
        formula_expr, formula_deps = _validate_formula_pool_config(
            conn,
            pool_id,
            pool_kind,
            data.get("formula_expr"),
            data.get("formula_deps") or [],
        )
        row = conn.execute(
            "INSERT INTO meta_field_pool "
            "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, is_time_axis, "
            " synonyms, enum_values, status, domain_id, pool_kind, formula_expr, "
            " formula_deps, additivity, entity_index_key, masking_rule, unmask_roles, "
            " scope_type, owner_object_id, column_comment, entity_id, dict_id, "
            " group_id, ai_visible, is_join_only) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            " %s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING *",
            (
                pool_id,
                pool_name,
                str(data.get("pool_desc") or ""),
                str(data.get("data_type") or "STRING"),
                data.get("unit"),
                lock_level,
                bool(data.get("is_time_axis")),
                [str(item) for item in synonyms],
                enum_param,
                str(data.get("status") or "ACTIVE"),
                domain_id,
                pool_kind,
                formula_expr,
                formula_deps,
                additivity,
                entity_index_key,
                masking_rule,
                unmask_roles,
                scope_type,
                owner_object_id,
                column_comment,
                entity_id,
                dict_id,
                group_id,
                ai_visible,
                is_join_only,
            ),
        ).fetchone()
        conn.commit()
        return _row_to_pool(row)
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"语义字段保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_pool(pool_id: str, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_field_pool WHERE pool_id = %s", (pool_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"语义字段不存在：{pool_id}")

        updates: dict[str, Any] = {}
        for key in ("pool_name", "pool_desc", "data_type", "unit", "status", "domain_id"):
            if key not in data:
                continue
            value = data[key]
            if key != "unit":
                if value is None or not str(value).strip():
                    raise MetaValidationError(f"{key} 不能为空")
                value = str(value).strip()
            updates[key] = value
        if "lock_level" in data:
            lock_level = str(data["lock_level"] or "").upper()
            if lock_level not in _ALLOWED_LOCK_LEVELS:
                raise MetaValidationError("lock_level 只能是 HARD 或 SOFT")
            updates["lock_level"] = lock_level
        if "is_time_axis" in data:
            updates["is_time_axis"] = bool(data["is_time_axis"])
        if "synonyms" in data:
            synonyms = data["synonyms"] or []
            if not isinstance(synonyms, list):
                raise MetaValidationError("synonyms 必须为字符串数组")
            updates["synonyms"] = [str(item) for item in synonyms]
        if "enum_values" in data:
            updates["enum_values"] = _enum_param(data["enum_values"])
        if "entity_index_key" in data:
            value = data["entity_index_key"]
            updates["entity_index_key"] = str(value).strip() if value and str(value).strip() else None
        if "column_comment" in data:
            updates["column_comment"] = str(data.get("column_comment") or "").strip()
        if "scope_type" in data:
            scope_type = str(data["scope_type"] or "").strip().upper()
            if scope_type not in _ALLOWED_SCOPE_TYPES:
                raise MetaValidationError(
                    "scope_type 只能是 LOCAL_FIELD 或 SHARED_POOL"
                )
            updates["scope_type"] = scope_type
        if "owner_object_id" in data:
            value = data["owner_object_id"]
            updates["owner_object_id"] = (
                str(value).strip() if value is not None and str(value).strip() else None
            )
        effective_scope = str(
            updates.get("scope_type")
            or existing.get("scope_type")
            or "SHARED_POOL"
        ).strip().upper()
        if effective_scope not in _ALLOWED_SCOPE_TYPES:
            raise MetaValidationError("scope_type 只能是 LOCAL_FIELD 或 SHARED_POOL")
        effective_owner = (
            updates.get("owner_object_id")
            if "owner_object_id" in updates
            else existing.get("owner_object_id")
        )
        if effective_scope == "SHARED_POOL":
            if "scope_type" in updates or "owner_object_id" in updates:
                updates["owner_object_id"] = None
        else:
            if not effective_owner:
                raise MetaValidationError(
                    "LOCAL_FIELD 语义字段必须指定 owner_object_id"
                )
            if "owner_object_id" in updates or "scope_type" in updates:
                owner_exists = conn.execute(
                    "SELECT 1 FROM meta_data_object WHERE obj_id = %s",
                    (effective_owner,),
                ).fetchone()
                if owner_exists is None:
                    raise MetaValidationError(f"所属数据对象不存在：{effective_owner}")
            updates.setdefault("owner_object_id", str(effective_owner))
        if "entity_id" in data:
            value = data["entity_id"]
            entity_id_value = str(value).strip() if value is not None and str(value).strip() else None
            if entity_id_value:
                entity_exists = conn.execute(
                    "SELECT 1 FROM meta_entity WHERE entity_id = %s", (entity_id_value,)
                ).fetchone()
                if entity_exists is None:
                    raise MetaValidationError(f"所属业务实体不存在：{entity_id_value}")
            updates["entity_id"] = entity_id_value
        if "dict_id" in data:
            value = data["dict_id"]
            dict_id_value = str(value).strip() if value is not None and str(value).strip() else None
            if dict_id_value:
                dict_exists = conn.execute(
                    "SELECT 1 FROM meta_dictionary WHERE dict_id = %s", (dict_id_value,)
                ).fetchone()
                if dict_exists is None:
                    raise MetaValidationError(f"标准字典不存在：{dict_id_value}")
            updates["dict_id"] = dict_id_value
        if "group_id" in data:
            value = data["group_id"]
            group_id_value = (
                str(value).strip() if value is not None and str(value).strip() else None
            )
            if group_id_value:
                group_exists = conn.execute(
                    "SELECT 1 FROM meta_field_group WHERE group_id = %s",
                    (group_id_value,),
                ).fetchone()
                if group_exists is None:
                    raise MetaValidationError(f"字段分组不存在：{group_id_value}")
            updates["group_id"] = group_id_value
        if "ai_visible" in data:
            updates["ai_visible"] = bool(data["ai_visible"])
        if "is_join_only" in data:
            join_only = bool(data["is_join_only"])
            updates["is_join_only"] = join_only
            if join_only and "ai_visible" not in data:
                updates["ai_visible"] = False

        effective_kind = str(
            data.get("pool_kind", existing.get("pool_kind")) or "BASE"
        ).strip().upper()
        if "pool_kind" in data and effective_kind not in _ALLOWED_POOL_KINDS:
            raise MetaValidationError("pool_kind 只能是 BASE 或 FORMULA")
        effective_additivity = str(
            data.get("additivity", existing.get("additivity")) or "ADDITIVE"
        ).strip().upper()
        if "additivity" in data and effective_additivity not in _ALLOWED_ADDITIVITIES:
            raise MetaValidationError(
                "additivity 只能是 ADDITIVE / SEMI_ADDITIVE_LAST / "
                "SEMI_ADDITIVE_AVG / NON_ADDITIVE"
            )
        effective_expr = (
            data.get("formula_expr") if "formula_expr" in data else existing.get("formula_expr")
        )
        effective_deps = (
            data.get("formula_deps") if "formula_deps" in data else existing.get("formula_deps")
        )
        formula_expr, formula_deps = _validate_formula_pool_config(
            conn, pool_id, effective_kind, effective_expr, effective_deps
        )
        if "pool_kind" in data or "formula_expr" in data or "formula_deps" in data:
            updates["pool_kind"] = effective_kind
            updates["formula_expr"] = formula_expr
            updates["formula_deps"] = formula_deps
        if "additivity" in data:
            updates["additivity"] = effective_additivity

        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [pool_id]
            row = conn.execute(
                f"UPDATE meta_field_pool SET {set_clause}, updated_at = now() "
                "WHERE pool_id = %s RETURNING *",
                params,
            ).fetchone()
            conn.commit()
            return _row_to_pool(row)
        return _row_to_pool(existing)
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"语义字段更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_pool(pool_id: str) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_field_pool WHERE pool_id = %s", (pool_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"语义字段不存在：{pool_id}")
        conn.execute("DELETE FROM meta_field_pool WHERE pool_id = %s", (pool_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 数据对象 CRUD 与 PostgreSQL EXPLAIN / Dry-Run
# ---------------------------------------------------------------------------


def dry_run_sql(
    sql_template: str, datasource_id: str = "ds_default_pg"
) -> dict[str, Any]:
    """执行 SQL 语法预检并读取返回列名（非默认数据源经只读连接池探测）。"""
    sql = (sql_template or "").strip().rstrip(";").strip()
    if not sql:
        return {"valid": False, "columns": [], "error": "SQL 模板不能为空", "sql_template": sql}
    ds_id = str(datasource_id or "ds_default_pg").strip() or "ds_default_pg"
    if ds_id != "ds_default_pg":
        try:
            from app.db import ds_manager

            # ClickHouse：先 EXPLAIN AST 校验语法（AST 文本走 command 原始通道），
            # 再 LIMIT 0 提取物理列名
            cfg = ds_manager.load_datasource_config(ds_id)
            if cfg.dialect == "clickhouse":
                ds_manager.execute_ck_command(
                    ds_id, f"EXPLAIN AST {sql}", timeout_sec=5
                )
            columns, _ = ds_manager.execute_readonly_query(
                ds_id, f"SELECT * FROM ({sql}) AS _dry_run LIMIT 0", timeout_sec=5
            )
            return {"valid": True, "columns": columns, "error": None, "sql_template": sql}
        except Exception as exc:  # noqa: BLE001 - 探测失败返回结构化错误
            return {
                "valid": False,
                "columns": [],
                "error": str(exc),
                "sql_template": sql,
            }
    conn = get_warehouse_ro_conn()
    try:
        # 1) EXPLAIN 语法预检：不执行真实扫描，仅验证 PostgreSQL 解析与语义
        conn.execute(f"EXPLAIN (FORMAT TEXT) SELECT * FROM ({sql}) AS _dry_run").fetchall()
        # 2) LIMIT 0 获取返回列结构
        cursor = conn.execute(f"SELECT * FROM ({sql}) AS _dry_run LIMIT 0")
        columns = [str(desc.name) for desc in (cursor.description or [])]
        conn.rollback()
        return {"valid": True, "columns": columns, "error": None, "sql_template": sql}
    except psycopg.Error as exc:
        conn.rollback()
        return {"valid": False, "columns": [], "error": str(exc), "sql_template": sql}
    finally:
        conn.close()


def _validated_object_columns(
    sql_template: str, obj_id: str = "", datasource_id: str = "ds_default_pg"
) -> list[str]:
    check = dry_run_sql(sql_template, datasource_id)
    if not check["valid"]:
        prefix = f"数据对象 {obj_id} " if obj_id else ""
        raise MetaValidationError(f"{prefix}SQL Dry-Run 校验失败：{check['error']}")
    return check["columns"]


def _object_dialect(datasource_id: str) -> str:
    try:
        from app.db import ds_manager

        return ds_manager.load_datasource_config(
            datasource_id or "ds_default_pg"
        ).dialect
    except Exception:  # noqa: BLE001 - 数据源不可用时沿用 PostgreSQL 方言解析
        return "postgres"


def _reject_select_star_sql(sql_template: str, datasource_id: str) -> None:
    dialect = _object_dialect(datasource_id)
    if sql_expander.detect_select_star(sql_template, dialect):
        raise MetaValidationError(
            "禁止使用 SELECT *，请使用自动展开功能转换为显式字段"
        )


def inspect_and_expand_sql(
    datasource_id: str, sql_definition: str
) -> dict[str, Any]:
    """三方言 SELECT * 注释展开引擎的元数据服务入口。"""
    try:
        return sql_expander.inspect_and_expand_sql(datasource_id, sql_definition)
    except sql_expander.SqlExpandNotFoundError as exc:
        raise MetaNotFoundError(str(exc)) from exc
    except sql_expander.SqlExpandError as exc:
        raise MetaValidationError(str(exc)) from exc


def list_objects() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute("SELECT * FROM meta_data_object ORDER BY obj_id").fetchall()
        return [_row_to_object(row) for row in rows]
    finally:
        conn.close()


def get_object(obj_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (obj_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise MetaNotFoundError(f"数据对象不存在：{obj_id}")
    return _row_to_object(row)


def create_object(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    obj_id = str(data.get("obj_id") or "").strip()
    obj_name = str(data.get("obj_name") or "").strip()
    sql_template = str(data.get("sql_template") or "").strip()
    if not obj_id:
        raise MetaValidationError("obj_id 不能为空")
    if not obj_name:
        raise MetaValidationError("obj_name 不能为空")
    if not sql_template:
        raise MetaValidationError("sql_template 不能为空")
    datasource_id = str(data.get("datasource_id") or "ds_default_pg").strip() or "ds_default_pg"
    latest_biz_date = _parse_optional_date(data.get("latest_biz_date"))

    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_data_object WHERE obj_id = %s", (obj_id,)
        ).fetchone()
        if exists:
            raise MetaValidationError(f"数据对象已存在：{obj_id}")
        ds_exists = conn.execute(
            "SELECT 1 FROM meta_datasource WHERE ds_id = %s", (datasource_id,)
        ).fetchone()
        if ds_exists is None:
            raise MetaValidationError(f"数据源不存在：{datasource_id}")
        _validated_object_columns(sql_template, obj_id, datasource_id)
        _reject_select_star_sql(sql_template, datasource_id)
        row = conn.execute(
            "INSERT INTO meta_data_object "
            "(obj_id, obj_name, obj_desc, table_name, sql_template, grain, layer_weight, "
            " latest_biz_date, rls_policy_key, status, domain_id, datasource_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                obj_id,
                obj_name,
                str(data.get("obj_desc") or ""),
                str(data.get("table_name") or ""),
                sql_template,
                str(data.get("grain") or "UNKNOWN"),
                int(data.get("layer_weight") if data.get("layer_weight") is not None else 10),
                latest_biz_date,
                data.get("rls_policy_key"),
                str(data.get("status") or "ACTIVE"),
                str(data.get("domain_id") or "dom_product").strip() or "dom_product",
                datasource_id,
            ),
        ).fetchone()
        conn.commit()
        return _row_to_object(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"数据对象保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_object(obj_id: str, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (obj_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"数据对象不存在：{obj_id}")

        effective_datasource_id = str(
            data.get("datasource_id", existing.get("datasource_id")) or "ds_default_pg"
        ).strip() or "ds_default_pg"
        if "datasource_id" in data:
            if data["datasource_id"] is None or not str(data["datasource_id"]).strip():
                raise MetaValidationError("datasource_id 不能为空")
            ds_exists = conn.execute(
                "SELECT 1 FROM meta_datasource WHERE ds_id = %s",
                (effective_datasource_id,),
            ).fetchone()
            if ds_exists is None:
                raise MetaValidationError(f"数据源不存在：{effective_datasource_id}")
            data["datasource_id"] = effective_datasource_id

        if "sql_template" in data:
            if data["sql_template"] is None or not str(data["sql_template"]).strip():
                raise MetaValidationError("sql_template 不能为空")
            sql_template = str(data["sql_template"]).strip()
            _validated_object_columns(sql_template, obj_id, effective_datasource_id)
            _reject_select_star_sql(sql_template, effective_datasource_id)
            data["sql_template"] = sql_template
        elif "datasource_id" in data:
            _validated_object_columns(
                str(existing["sql_template"]), obj_id, effective_datasource_id
            )
        # 存量历史对象仅在编辑保存时触发 SELECT * 合规校验
        if "sql_template" not in data:
            effective_sql = str(existing.get("sql_template") or "").strip()
            if effective_sql:
                _reject_select_star_sql(effective_sql, effective_datasource_id)

        nullable_fields = {"latest_biz_date", "rls_policy_key"}
        updates: dict[str, Any] = {}
        for key in (
            "obj_name",
            "obj_desc",
            "table_name",
            "sql_template",
            "grain",
            "layer_weight",
            "latest_biz_date",
            "rls_policy_key",
            "status",
            "domain_id",
            "datasource_id",
        ):
            if key not in data:
                continue
            value = data[key]
            if value is None and key not in nullable_fields:
                raise MetaValidationError(f"{key} 不能为空")
            if key in ("obj_name", "sql_template", "grain", "status") and not str(value).strip():
                raise MetaValidationError(f"{key} 不能为空")
            if key == "layer_weight":
                value = int(value)
            if key == "latest_biz_date":
                value = _parse_optional_date(value)
            updates[key] = value

        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [obj_id]
            row = conn.execute(
                f"UPDATE meta_data_object SET {set_clause}, updated_at = now() "
                "WHERE obj_id = %s RETURNING *",
                params,
            ).fetchone()
            conn.commit()
            return _row_to_object(row)
        return _row_to_object(existing)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"数据对象更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_object(obj_id: str) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_data_object WHERE obj_id = %s", (obj_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"数据对象不存在：{obj_id}")
        conn.execute("DELETE FROM meta_data_object WHERE obj_id = %s", (obj_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 池-对象映射 CRUD
# ---------------------------------------------------------------------------


def list_mappings() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT m.*, p.pool_name AS pool_name, o.obj_name AS obj_name "
            "FROM meta_pool_mapping m "
            "LEFT JOIN meta_field_pool p ON p.pool_id = m.pool_id "
            "LEFT JOIN meta_data_object o ON o.obj_id = m.obj_id "
            "ORDER BY m.pool_id, m.is_primary DESC, m.mapping_id"
        ).fetchall()
        return [_row_to_mapping(row) for row in rows]
    finally:
        conn.close()


def create_mapping(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    pool_id = str(data.get("pool_id") or "").strip()
    obj_id = str(data.get("obj_id") or "").strip()
    field_name = str(data.get("field_name") or "").strip()
    is_primary = bool(data.get("is_primary", False))
    if not pool_id or not obj_id or not field_name:
        raise MetaValidationError("pool_id、obj_id、field_name 均不能为空")

    conn = get_meta_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM meta_field_pool WHERE pool_id = %s", (pool_id,)
        ).fetchone() is None:
            raise MetaValidationError(f"语义字段不存在：{pool_id}")
        obj_row = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (obj_id,)
        ).fetchone()
        if obj_row is None:
            raise MetaValidationError(f"数据对象不存在：{obj_id}")

        # 校验映射列真实存在于对象 SQL 的返回列中
        columns = _validated_object_columns(
            obj_row["sql_template"],
            obj_id,
            str(obj_row.get("datasource_id") or "ds_default_pg"),
        )
        if field_name not in columns:
            raise MetaValidationError(
                f"字段 {field_name} 不存在于数据对象 {obj_id} 的返回列：{columns}"
            )

        # 主映射唯一性：同一 pool_id 只允许存在一条 is_primary=TRUE 映射
        if is_primary:
            existing_primary = conn.execute(
                "SELECT mapping_id FROM meta_pool_mapping "
                "WHERE pool_id = %s AND is_primary = TRUE",
                (pool_id,),
            ).fetchone()
            if existing_primary is not None:
                raise MetaValidationError(
                    f"语义字段 {pool_id} 已存在主映射（mapping_id="
                    f"{existing_primary['mapping_id']}），同一语义字段只能有 1 条 is_primary=1 映射"
                )

        inserted = conn.execute(
            "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
            "VALUES (%s, %s, %s, %s) RETURNING mapping_id",
            (pool_id, obj_id, field_name, is_primary),
        ).fetchone()
        row = conn.execute(
            "SELECT m.*, p.pool_name AS pool_name, o.obj_name AS obj_name "
            "FROM meta_pool_mapping m "
            "LEFT JOIN meta_field_pool p ON p.pool_id = m.pool_id "
            "LEFT JOIN meta_data_object o ON o.obj_id = m.obj_id "
            "WHERE m.mapping_id = %s",
            (inserted["mapping_id"],),
        ).fetchone()
        conn.commit()
        return _row_to_mapping(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"映射保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_mapping(mapping_id: int) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_pool_mapping WHERE mapping_id = %s", (mapping_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"映射不存在：{mapping_id}")
        conn.execute("DELETE FROM meta_pool_mapping WHERE mapping_id = %s", (mapping_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def batch_create_pools(payload: Any) -> dict[str, Any]:
    """单事务从对象物理列批量创建语义字段与映射（已存在池补充映射或跳过）。"""
    data = _as_dict(payload)
    object_id = str(data.get("object_id") or "").strip()
    domain_id = str(data.get("domain_id") or "dom_product").strip() or "dom_product"
    raw_items = data.get("items")
    if not object_id:
        raise MetaValidationError("object_id 不能为空")
    if not isinstance(raw_items, list) or not raw_items:
        raise MetaValidationError("items 必须为非空数组")

    normalized_items: list[dict[str, Any]] = []
    for raw in raw_items:
        item = _as_dict(raw)
        physical_col = str(item.get("physical_col") or "").strip()
        pool_id = str(item.get("pool_id") or "").strip()
        pool_name = str(item.get("pool_name") or "").strip()
        if not physical_col or not pool_id or not pool_name:
            raise MetaValidationError("items 元素必须包含 physical_col、pool_id 与 pool_name")
        agg_rule = str(
            item.get("agg_rule") or item.get("additivity") or "ADDITIVE"
        ).strip().upper()
        if agg_rule not in _ALLOWED_ADDITIVITIES:
            raise MetaValidationError(
                "agg_rule 只能是 ADDITIVE / SEMI_ADDITIVE_LAST / "
                "SEMI_ADDITIVE_AVG / NON_ADDITIVE"
            )
        lock_level = str(item.get("lock_level") or "SOFT").strip().upper()
        if lock_level not in _ALLOWED_LOCK_LEVELS:
            raise MetaValidationError("lock_level 只能是 HARD 或 SOFT")
        synonyms = item.get("synonyms") or []
        if not isinstance(synonyms, list):
            raise MetaValidationError("synonyms 必须为字符串数组")
        normalized_items.append(
            {
                "physical_col": physical_col,
                "pool_id": pool_id,
                "pool_name": pool_name,
                "pool_desc": str(item.get("pool_desc") or ""),
                "data_type": str(item.get("data_type") or "STRING").strip() or "STRING",
                "unit": item.get("unit"),
                "lock_level": lock_level,
                "is_time_axis": bool(item.get("is_time_axis")),
                "synonyms": [str(entry) for entry in synonyms],
                "agg_rule": agg_rule,
                "is_primary": bool(item.get("is_primary")),
            }
        )

    conn = get_meta_conn()
    try:
        obj_row = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (object_id,)
        ).fetchone()
        if obj_row is None:
            raise MetaValidationError(f"数据对象不存在：{object_id}")
        datasource_id = str(obj_row.get("datasource_id") or "ds_default_pg")
        columns = _validated_object_columns(
            str(obj_row["sql_template"]), object_id, datasource_id
        )
        for item in normalized_items:
            if item["physical_col"] not in columns:
                raise MetaValidationError(
                    f"物理列 {item['physical_col']} 不存在于数据对象 {object_id} 的返回列：{columns}"
                )

        created_pools = 0
        created_mappings = 0
        skipped: list[dict[str, Any]] = []
        for item in normalized_items:
            pool_id = item["pool_id"]
            physical_col = item["physical_col"]
            existing_pool = conn.execute(
                "SELECT pool_id FROM meta_field_pool WHERE pool_id = %s", (pool_id,)
            ).fetchone()
            if existing_pool is None:
                conn.execute(
                    "INSERT INTO meta_field_pool "
                    "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, "
                    " is_time_axis, synonyms, status, domain_id, pool_kind, additivity) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE', %s, 'BASE', %s)",
                    (
                        pool_id,
                        item["pool_name"],
                        item["pool_desc"],
                        item["data_type"],
                        item["unit"],
                        item["lock_level"],
                        item["is_time_axis"],
                        item["synonyms"],
                        domain_id,
                        item["agg_rule"],
                    ),
                )
                created_pools += 1

            existing_mapping = conn.execute(
                "SELECT mapping_id FROM meta_pool_mapping "
                "WHERE pool_id = %s AND obj_id = %s AND field_name = %s",
                (pool_id, object_id, physical_col),
            ).fetchone()
            if existing_mapping is not None:
                skipped.append(
                    {
                        "pool_id": pool_id,
                        "physical_col": physical_col,
                        "reason": "映射已存在",
                    }
                )
                continue
            if item["is_primary"]:
                existing_primary = conn.execute(
                    "SELECT mapping_id FROM meta_pool_mapping "
                    "WHERE pool_id = %s AND is_primary = TRUE",
                    (pool_id,),
                ).fetchone()
                if existing_primary is not None:
                    skipped.append(
                        {
                            "pool_id": pool_id,
                            "physical_col": physical_col,
                            "reason": (
                                f"语义字段已存在主映射（mapping_id="
                                f"{existing_primary['mapping_id']}）"
                            ),
                        }
                    )
                    continue
            conn.execute(
                "INSERT INTO meta_pool_mapping "
                "(pool_id, obj_id, field_name, is_primary) VALUES (%s, %s, %s, %s)",
                (pool_id, object_id, physical_col, item["is_primary"]),
            )
            created_mappings += 1

        conn.commit()
        return {
            "created_pools": created_pools,
            "created_mappings": created_mappings,
            "skipped": skipped,
        }
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"批量建池失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _semantic_pool_data_type(inferred_type: str) -> str:
    normalized = str(inferred_type or "OTHER").upper()
    if normalized == "NUMERIC":
        return "NUMBER"
    if normalized == "DATE":
        return "DATE"
    return "STRING"


def _semantic_local_pool_id(object_id: str, physical_col: str) -> str:
    raw = f"pool_{object_id}_{physical_col}".lower()
    cleaned = re.sub(r"[^a-z0-9_]+", "_", raw).strip("_")
    return (cleaned or f"pool_local_{uuid.uuid4().hex[:8]}")[:64]


def _inspect_object_columns(
    obj_key: str, obj: dict[str, Any], *, allow_star: bool = True
) -> list[dict[str, Any]]:
    datasource_id = str(obj.get("datasource_id") or "ds_default_pg")
    sql_template = str(obj.get("sql_template") or "").strip()
    try:
        inspection = sql_expander.inspect_and_expand_sql(datasource_id, sql_template)
    except sql_expander.SqlExpandNotFoundError as exc:
        raise MetaNotFoundError(str(exc)) from exc
    except sql_expander.SqlExpandError as exc:
        raise MetaValidationError(str(exc)) from exc
    if not allow_star and inspection.get("has_star"):
        raise MetaValidationError(
            "对象 SQL 仍包含 SELECT * / t.*，请先使用自动展开功能转换为显式字段并保存"
        )
    return list(inspection.get("columns") or [])


def _load_object_bindings(conn: Any, object_id: str) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT b.entity_id AS entity_id, b.binding_role AS binding_role, "
            "       b.business_key_col AS business_key_col, "
            "       b.datasource_id AS datasource_id, "
            "       e.entity_name AS entity_name, "
            "       e.business_key_name AS business_key_name, "
            "       e.business_key_type AS business_key_type, "
            "       e.entity_type AS entity_type "
            "FROM meta_entity_object_binding b "
            "JOIN meta_entity e ON e.entity_id = b.entity_id "
            "WHERE b.object_id = %s "
            "ORDER BY CASE b.binding_role WHEN 'ANCHOR' THEN 0 "
            "         WHEN 'SNAPSHOT' THEN 1 ELSE 2 END, b.binding_id",
            (object_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    except Exception:  # noqa: BLE001 - 兼容旧库无绑定表
        return []


def _load_global_entity_keys(conn: Any) -> dict[str, list[dict[str, Any]]]:
    """全局实体业务键物理列映射：physical_col_lower -> 关联实体列表。"""
    key_map: dict[str, list[dict[str, Any]]] = {}

    def _register(col: Any, entity: dict[str, Any]) -> None:
        col_text = str(col or "").strip().lower()
        if not col_text:
            return
        bucket = key_map.setdefault(col_text, [])
        if not any(item.get("entity_id") == entity.get("entity_id") for item in bucket):
            bucket.append(entity)

    try:
        binding_rows = conn.execute(
            "SELECT DISTINCT b.business_key_col AS business_key_col, "
            "       e.entity_id AS entity_id, e.entity_name AS entity_name, "
            "       e.business_key_name AS business_key_name "
            "FROM meta_entity_object_binding b "
            "JOIN meta_entity e ON e.entity_id = b.entity_id "
            "WHERE COALESCE(b.business_key_col, '') <> ''"
        ).fetchall()
        for row in binding_rows:
            _register(
                row.get("business_key_col"),
                {
                    "entity_id": str(row.get("entity_id") or ""),
                    "entity_name": str(row.get("entity_name") or ""),
                    "business_key_name": str(row.get("business_key_name") or ""),
                },
            )
        # 通过语义字段名称匹配实体业务键名称，补充未显式绑定的实体物理键列
        pool_rows = conn.execute(
            "SELECT e.entity_id AS entity_id, e.entity_name AS entity_name, "
            "       e.business_key_name AS business_key_name, "
            "       pm.field_name AS field_name "
            "FROM meta_entity e "
            "JOIN meta_field_pool p ON lower(p.pool_name) = lower(e.business_key_name) "
            "JOIN meta_pool_mapping pm ON pm.pool_id = p.pool_id "
            "WHERE COALESCE(e.business_key_name, '') <> ''"
        ).fetchall()
        for row in pool_rows:
            _register(
                row.get("field_name"),
                {
                    "entity_id": str(row.get("entity_id") or ""),
                    "entity_name": str(row.get("entity_name") or ""),
                    "business_key_name": str(row.get("business_key_name") or ""),
                },
            )
    except Exception:  # noqa: BLE001 - 兼容旧库
        return key_map
    return key_map


def _load_entity_semantic_pools(conn: Any, entity_id: str) -> list[dict[str, Any]]:
    """加载归属指定实体的候选语义字段（含该实体挂载对象上的映射信息）。"""
    try:
        rows = conn.execute(
            "SELECT p.pool_id AS pool_id, p.pool_name AS pool_name, "
            "       p.pool_desc AS pool_desc, p.column_comment AS column_comment, "
            "       p.entity_id AS pool_entity_id, p.group_id AS group_id, "
            "       p.ai_visible AS ai_visible, p.is_join_only AS is_join_only, "
            "       p.scope_type AS scope_type, "
            "       pm.obj_id AS mapped_obj_id, pm.field_name AS mapped_field_name, "
            "       pm.is_primary AS mapped_is_primary "
            "FROM meta_field_pool p "
            "LEFT JOIN meta_pool_mapping pm ON pm.pool_id = p.pool_id "
            "WHERE COALESCE(p.status, 'ACTIVE') = 'ACTIVE' "
            "  AND (p.entity_id = %s OR pm.obj_id IN ("
            "       SELECT object_id FROM meta_entity_object_binding WHERE entity_id = %s"
            "  )) "
            "ORDER BY p.pool_id, pm.mapping_id",
            (entity_id, entity_id),
        ).fetchall()
        return [dict(row) for row in rows]
    except Exception:  # noqa: BLE001 - 兼容旧库
        return []


def _existing_mapping_for_object_column(
    conn: Any, object_id: str, physical_col: str
) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT m.mapping_id AS mapping_id, m.pool_id AS pool_id, "
            "       m.is_primary AS is_primary "
            "FROM meta_pool_mapping m "
            "WHERE m.obj_id = %s AND lower(m.field_name) = lower(%s) "
            "ORDER BY m.is_primary DESC, m.mapping_id LIMIT 1",
            (object_id, physical_col),
        ).fetchone()
        return dict(row) if row is not None else None
    except Exception:  # noqa: BLE001
        return None


_TECHNICAL_JOIN_ONLY_COLUMNS = {
    "id",
    "updated_at",
    "created_at",
    "created_time",
    "update_time",
    "etl_time",
    "load_time",
}


def _pick_entity_semantic_match(
    entity_pools: list[dict[str, Any]],
    physical_col: str,
    comment: str,
    binding_key_col: str,
    entity_key_name: str,
    object_id: str,
) -> tuple[dict[str, Any] | None, bool, bool]:
    """在同实体候选语义字段中为物理列匹配已有字段。

    返回 (候选池映射行, 是否已有映射, 该映射是否主映射)。
    """
    col_lower = physical_col.strip().lower()
    comment_lower = comment.strip().lower()
    key_lower = binding_key_col.strip().lower()
    entity_key_lower = entity_key_name.strip().lower()

    own_rows = [
        row
        for row in entity_pools
        if str(row.get("mapped_obj_id") or "") == object_id
        and str(row.get("mapped_field_name") or "").strip().lower() == col_lower
    ]
    if own_rows:
        best_own = sorted(own_rows, key=lambda r: not bool(r.get("mapped_is_primary")))[0]
        return best_own, True, bool(best_own.get("mapped_is_primary"))

    # 同实体兄弟对象上字段名一致的已有语义字段
    sibling_rows = [
        row
        for row in entity_pools
        if str(row.get("mapped_field_name") or "").strip().lower() == col_lower
        and str(row.get("mapped_obj_id") or "").lower() != ""
        and str(row.get("mapped_obj_id") or "") != object_id
    ]
    if sibling_rows:
        chosen = sorted(
            sibling_rows, key=lambda r: (not bool(r.get("mapped_is_primary")), str(r.get("pool_id")))
        )[0]
        return chosen, False, bool(chosen.get("mapped_is_primary"))

    # 列注释 / 业务键名称与同实体语义字段名称匹配
    if comment_lower:
        by_comment = [
            row
            for row in entity_pools
            if str(row.get("pool_name") or "").strip().lower() == comment_lower
        ]
        if by_comment:
            chosen = sorted(
                by_comment,
                key=lambda r: (
                    str(r.get("mapped_obj_id") or "") != object_id,
                    not bool(r.get("mapped_is_primary")),
                    str(r.get("pool_id")),
                ),
            )[0]
            return chosen, False, bool(chosen.get("mapped_is_primary"))

    if key_lower and col_lower == key_lower:
        by_key = [
            row
            for row in entity_pools
            if str(row.get("mapped_field_name") or "").strip().lower() == key_lower
            or (
                entity_key_lower
                and str(row.get("pool_name") or "").strip().lower() == entity_key_lower
            )
            or (comment_lower and str(row.get("pool_name") or "").strip().lower() == comment_lower)
        ]
        if by_key:
            chosen = sorted(
                by_key,
                key=lambda r: (
                    not bool(r.get("mapped_is_primary")),
                    str(r.get("pool_id")),
                ),
            )[0]
            return chosen, False, bool(chosen.get("mapped_is_primary"))

    return None, False, False


def preview_semantic_import(object_id: str) -> dict[str, Any]:
    """物理列一键导入智能预检：为每一列推荐 BIND_SECONDARY / MARK_JOIN_ONLY / CREATE_NEW。"""
    obj_key = str(object_id or "").strip()
    if not obj_key:
        raise MetaValidationError("object_id 不能为空")
    conn = get_meta_conn()
    try:
        obj_row = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (obj_key,)
        ).fetchone()
        if obj_row is None:
            raise MetaNotFoundError(f"数据对象不存在：{obj_key}")
        obj = dict(obj_row)
        columns = _inspect_object_columns(obj_key, obj, allow_star=True)
        bindings = _load_object_bindings(conn, obj_key)
        global_keys = _load_global_entity_keys(conn)

        # 解析每个列（按实体视角计算推荐动作，优先 BIND_SECONDARY > MARK_JOIN_ONLY > CREATE_NEW）
        entity_ids = [str(b["entity_id"]) for b in bindings]
        binding_by_entity = {str(b["entity_id"]): b for b in bindings}
        pools_by_entity: dict[str, list[dict[str, Any]]] = {
            entity_id: _load_entity_semantic_pools(conn, entity_id)
            for entity_id in entity_ids
        }

        preview_columns: list[dict[str, Any]] = []
        summary = {"BIND_SECONDARY": 0, "MARK_JOIN_ONLY": 0, "CREATE_NEW": 0}
        for column in columns:
            physical_col = str(column.get("physical_col") or "").strip()
            if not physical_col:
                continue
            comment = str(column.get("comment") or "").strip()
            inferred_type = str(column.get("inferred_type") or "OTHER")
            suggested_role = str(column.get("suggested_role") or "DIMENSION")
            col_lower = physical_col.lower()
            existing_mapping = _existing_mapping_for_object_column(
                conn, obj_key, physical_col
            )

            chosen_action = "CREATE_NEW"
            chosen_reason = f"全新业务属性/指标列：{physical_col}"
            chosen_entity: dict[str, Any] | None = None
            chosen_pool_row: dict[str, Any] | None = None
            chosen_existing = False
            chosen_primary = False

            priority = {"BIND_SECONDARY": 0, "MARK_JOIN_ONLY": 1, "CREATE_NEW": 2}

            entity_views = bindings if bindings else [None]
            for binding in entity_views:
                if binding is not None:
                    entity_id = str(binding["entity_id"])
                    entity_name = str(binding.get("entity_name") or entity_id)
                    binding_role = str(binding.get("binding_role") or "")
                    binding_key_col = str(binding.get("business_key_col") or "")
                    entity_key_name = str(binding.get("business_key_name") or "")
                    entity_pools = pools_by_entity.get(entity_id, [])
                    matched_row, matched_existing, matched_primary = (
                        _pick_entity_semantic_match(
                            entity_pools,
                            physical_col,
                            comment,
                            binding_key_col,
                            entity_key_name,
                            obj_key,
                        )
                    )
                    if matched_row is not None:
                        candidate_action = "BIND_SECONDARY"
                        candidate_reason = (
                            f"与实体 {entity_name} 已有语义字段 "
                            f"{matched_row.get('pool_id')} 的物理列/业务键匹配，复用为副映射"
                        )
                        candidate_pool = matched_row
                        candidate_existing = matched_existing or bool(existing_mapping)
                        candidate_primary = matched_primary
                    else:
                        own_key = bool(
                            binding_key_col
                            and col_lower == binding_key_col.strip().lower()
                        )
                        global_owners = global_keys.get(col_lower, [])
                        other_owner = any(
                            str(owner.get("entity_id") or "") != entity_id
                            for owner in global_owners
                        )
                        is_technical = col_lower in _TECHNICAL_JOIN_ONLY_COLUMNS
                        is_fk_suffix = (col_lower.endswith("_id") or col_lower.endswith("_code")) and not own_key
                        if is_technical:
                            candidate_action = "MARK_JOIN_ONLY"
                            candidate_reason = f"技术主键/审计列（{physical_col}），不应进入 AI 召回"
                            candidate_pool = None
                            candidate_existing = bool(existing_mapping)
                            candidate_primary = True
                        elif (other_owner or global_owners) and not own_key:
                            candidate_action = "MARK_JOIN_ONLY"
                            matched_desc = (global_owners or [{}])[0].get("entity_name") or (
                                (global_owners or [{}])[0].get("business_key_name") or ""
                            )
                            candidate_reason = (
                                f"跨实体外键（命中 {matched_desc or '其他实体'} 业务键 "
                                f"{physical_col}），标记为 JOIN_ONLY 技术关联列"
                            )
                            candidate_pool = None
                            candidate_existing = bool(existing_mapping)
                            candidate_primary = True
                        elif is_fk_suffix:
                            candidate_action = "MARK_JOIN_ONLY"
                            candidate_reason = (
                                f"疑似跨实体外键列（{physical_col}），标记为 JOIN_ONLY 技术关联列"
                            )
                            candidate_pool = None
                            candidate_existing = bool(existing_mapping)
                            candidate_primary = True
                        else:
                            candidate_action = "CREATE_NEW"
                            candidate_reason = f"全新业务属性或指标列：{physical_col}"
                            candidate_pool = None
                            candidate_existing = bool(existing_mapping)
                            candidate_primary = True
                    candidate_binding = binding
                else:
                    # 未挂载业务实体的旧对象：已有映射可复用，否则全新创建
                    candidate_binding = None
                    entity_id = None
                    entity_name = None
                    binding_role = None
                    if existing_mapping is not None:
                        pool_id = str(existing_mapping.get("pool_id") or "")
                        candidate_action = "BIND_SECONDARY"
                        candidate_reason = f"复用对象已有语义字段映射：{pool_id}"
                        chosen_pool_row = conn.execute(
                            "SELECT * FROM meta_field_pool WHERE pool_id = %s",
                            (pool_id,),
                        ).fetchone()
                        candidate_pool = dict(chosen_pool_row) if chosen_pool_row else None
                        candidate_existing = True
                        candidate_primary = bool(existing_mapping.get("is_primary"))
                    elif col_lower in _TECHNICAL_JOIN_ONLY_COLUMNS or col_lower in global_keys:
                        candidate_action = "MARK_JOIN_ONLY"
                        candidate_reason = f"外键/技术列（{physical_col}），标记为 JOIN_ONLY"
                        candidate_pool = None
                        candidate_existing = False
                        candidate_primary = True
                    else:
                        candidate_action = "CREATE_NEW"
                        candidate_reason = f"全新业务属性或指标列：{physical_col}"
                        candidate_pool = None
                        candidate_existing = False
                        candidate_primary = True

                if (
                    chosen_entity is None
                    or priority[candidate_action] < priority[chosen_action]
                ):
                    chosen_action = candidate_action
                    chosen_reason = candidate_reason
                    chosen_entity = {
                        "entity_id": str(binding["entity_id"]) if binding else None,
                        "entity_name": (
                            str(binding.get("entity_name") or binding["entity_id"])
                            if binding
                            else None
                        ),
                        "binding_role": (
                            str(binding.get("binding_role") or "") if binding else None
                        ),
                    }
                    chosen_pool_row = candidate_pool
                    chosen_existing = candidate_existing
                    chosen_primary = candidate_primary
                    chosen_binding = candidate_binding

            if chosen_entity is None:
                chosen_entity = {
                    "entity_id": None,
                    "entity_name": None,
                    "binding_role": None,
                }

            item_entity_id = chosen_entity.get("entity_id")
            if chosen_pool_row is not None:
                target_pool_id = str(chosen_pool_row.get("pool_id"))
                target_pool_name = str(chosen_pool_row.get("pool_name") or "")
                group_id = chosen_pool_row.get("group_id")
                ai_visible = bool(chosen_pool_row.get("ai_visible", True))
                is_join_only = bool(chosen_pool_row.get("is_join_only", False))
                if chosen_pool_row.get("_target_pool_id") is not None:
                    target_pool_id = str(chosen_pool_row.get("_target_pool_id"))
            elif chosen_action == "BIND_SECONDARY" and existing_mapping is not None:
                target_pool_id = str(existing_mapping.get("pool_id") or "")
                pool_meta = conn.execute(
                    "SELECT pool_name, group_id, ai_visible, is_join_only "
                    "FROM meta_field_pool WHERE pool_id = %s",
                    (target_pool_id,),
                ).fetchone()
                target_pool_name = (
                    str(pool_meta.get("pool_name") or "") if pool_meta else ""
                )
                group_id = pool_meta.get("group_id") if pool_meta else None
                ai_visible = bool(pool_meta.get("ai_visible", True)) if pool_meta else True
                is_join_only = (
                    bool(pool_meta.get("is_join_only", False)) if pool_meta else False
                )
            else:
                target_pool_id = None
                target_pool_name = None
                group_id = None
                ai_visible = chosen_action != "MARK_JOIN_ONLY"
                is_join_only = chosen_action == "MARK_JOIN_ONLY"

            suggested_pool_id = _semantic_local_pool_id(obj_key, physical_col)
            suggested_pool_name = comment or physical_col
            if chosen_action == "BIND_SECONDARY":
                ai_visible = bool(
                    chosen_pool_row.get("ai_visible", True)
                    if chosen_pool_row is not None
                    else ai_visible
                )
                is_join_only = False
            elif chosen_action == "MARK_JOIN_ONLY":
                ai_visible = False
                is_join_only = True

            summary[chosen_action] = summary.get(chosen_action, 0) + 1
            preview_columns.append(
                {
                    "physical_col": physical_col,
                    "comment": comment,
                    "inferred_type": inferred_type,
                    "suggested_role": suggested_role,
                    "action": chosen_action,
                    "recommended_action": chosen_action,
                    "suggested_action": chosen_action,
                    "reason": chosen_reason,
                    "pool_id": target_pool_id,
                    "pool_name": target_pool_name,
                    "target_pool_id": target_pool_id,
                    "target_pool_name": target_pool_name,
                    "recommended_pool_id": (
                        target_pool_id
                        if target_pool_id is not None
                        else suggested_pool_id
                    ),
                    "existing_pool_id": (
                        str(existing_mapping.get("pool_id"))
                        if existing_mapping is not None
                        else None
                    ),
                    "suggested_pool_id": (
                        suggested_pool_id
                        if chosen_action != "BIND_SECONDARY"
                        else target_pool_id
                    ),
                    "suggested_pool_name": suggested_pool_name,
                    "existing_mapping": chosen_existing,
                    "is_primary": (
                        bool(existing_mapping.get("is_primary"))
                        if existing_mapping is not None
                        else chosen_primary
                    ),
                    "entity_id": item_entity_id,
                    "entity_ids": entity_ids,
                    "entity_name": chosen_entity.get("entity_name"),
                    "binding_role": chosen_entity.get("binding_role"),
                    "ai_visible": ai_visible,
                    "is_join_only": is_join_only,
                    "group_id": group_id,
                }
            )
    finally:
        conn.close()
    return {
        "object_id": obj_key,
        "entity_id": entity_ids[0] if entity_ids else None,
        "entity_ids": entity_ids,
        "entities": bindings,
        "columns": preview_columns,
        "summary": summary,
    }


def _normalize_import_payload_items(payload: Any) -> list[dict[str, Any]] | None:
    """解析前端确认的导入动作列表，兼容 items/actions/columns 及列动作映射写法。"""
    if payload is None:
        return None
    raw_items: Any = None
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        container_keys = (
            "items",
            "actions",
            "columns",
            "confirmations",
            "selections",
            "preview_columns",
        )
        found_container = False
        for key in container_keys:
            value = payload.get(key)
            if isinstance(value, list):
                raw_items = value
                found_container = True
                break
            if isinstance(value, dict):
                if any(
                    sub_key in value
                    for sub_key in (
                        "physical_col",
                        "column",
                        "field_name",
                        "col",
                        "column_name",
                        "physical_column",
                    )
                ):
                    raw_items = [value]
                else:
                    mapped_container: list[dict[str, Any]] = []
                    for col_key, col_value in value.items():
                        if isinstance(col_value, str):
                            mapped_container.append(
                                {"physical_col": col_key, "action": col_value}
                            )
                        elif isinstance(col_value, dict):
                            item = dict(col_value)
                            item.setdefault("physical_col", col_key)
                            mapped_container.append(item)
                    raw_items = mapped_container
                found_container = True
                break
        if not found_container:
            if any(
                key in payload
                for key in (
                    "physical_col",
                    "column",
                    "field_name",
                    "col",
                    "column_name",
                    "physical_column",
                )
            ):
                raw_items = [payload]
            else:
                mapped: list[dict[str, Any]] = []
                for key, value in payload.items():
                    if isinstance(value, str):
                        mapped.append({"physical_col": key, "action": value})
                    elif isinstance(value, dict):
                        item = dict(value)
                        item.setdefault("physical_col", key)
                        mapped.append(item)
                raw_items = mapped
    if raw_items is None:
        return None

    action_aliases = {
        "BIND_SECONDARY": "BIND_SECONDARY",
        "SECONDARY": "BIND_SECONDARY",
        "BIND": "BIND_SECONDARY",
        "MARK_JOIN_ONLY": "MARK_JOIN_ONLY",
        "JOIN_ONLY": "MARK_JOIN_ONLY",
        "MARK": "MARK_JOIN_ONLY",
        "CREATE_NEW": "CREATE_NEW",
        "CREATE": "CREATE_NEW",
        "NEW": "CREATE_NEW",
    }
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump()
        if not isinstance(raw, dict):
            continue
        physical_col = str(
            raw.get("physical_col")
            or raw.get("column")
            or raw.get("field_name")
            or raw.get("col")
            or raw.get("column_name")
            or raw.get("physical_column")
            or ""
        ).strip()
        if not physical_col:
            continue
        action_raw = str(
            raw.get("action")
            or raw.get("recommended_action")
            or raw.get("suggested_action")
            or raw.get("decision")
            or raw.get("type")
            or "CREATE_NEW"
        ).strip().upper()
        action = action_aliases.get(action_raw)
        if action is None:
            raise MetaValidationError(f"不支持的物理列导入动作：{action_raw}")
        item = dict(raw)
        item["physical_col"] = physical_col
        item["action"] = action
        items.append(item)
    return items


def _pool_exists(conn: Any, pool_id: str) -> Any:
    pool_key = str(pool_id or "").strip()
    if not pool_key:
        return None
    return conn.execute(
        "SELECT * FROM meta_field_pool WHERE pool_id = %s", (pool_key,)
    ).fetchone()


def _resolve_bind_target_pool_id(
    item: dict[str, Any], obj_key: str, physical_col: str
) -> str:
    for key in (
        "target_pool_id",
        "recommended_pool_id",
        "pool_id",
        "existing_pool_id",
        "target_pool",
        "semantic_field_id",
        "suggested_pool_id",
    ):
        value = item.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    raise MetaValidationError(
        f"BIND_SECONDARY 动作缺少目标语义字段 pool_id：{physical_col}"
    )


def _ensure_primary_mapping(
    conn: Any, pool_id: str, obj_id: str, physical_col: str
) -> tuple[bool, bool]:
    """建立映射，返回 (是否新建映射, 是否为新建的主映射冲突降级)。"""
    existing = conn.execute(
        "SELECT mapping_id FROM meta_pool_mapping "
        "WHERE pool_id = %s AND obj_id = %s AND field_name = %s",
        (pool_id, obj_id, physical_col),
    ).fetchone()
    if existing is not None:
        return False, False
    conn.execute(
        "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
        "VALUES (%s, %s, %s, TRUE)",
        (pool_id, obj_id, physical_col),
    )
    return True, True


def _ensure_secondary_mapping(
    conn: Any, pool_id: str, obj_id: str, physical_col: str
) -> bool:
    existing = conn.execute(
        "SELECT mapping_id FROM meta_pool_mapping "
        "WHERE pool_id = %s AND obj_id = %s AND field_name = %s",
        (pool_id, obj_id, physical_col),
    ).fetchone()
    if existing is not None:
        return False
    conn.execute(
        "INSERT INTO meta_pool_mapping (pool_id, obj_id, field_name, is_primary) "
        "VALUES (%s, %s, %s, FALSE)",
        (pool_id, obj_id, physical_col),
    )
    return True


def _generate_unique_local_pool_id(
    conn: Any, obj_key: str, physical_col: str, preferred: str | None = None
) -> str:
    if preferred and _pool_exists(conn, preferred) is None:
        return preferred[:64]
    base_pool_id = preferred[:64] if preferred else _semantic_local_pool_id(obj_key, physical_col)
    pool_id = base_pool_id
    suffix = 2
    while _pool_exists(conn, pool_id) is not None:
        pool_id = f"{base_pool_id[:56]}_{suffix}"
        suffix += 1
    return pool_id


def _apply_semantic_import_actions(
    conn: Any,
    obj_key: str,
    obj: dict[str, Any],
    columns: list[dict[str, Any]],
    items: list[dict[str, Any]],
    bindings: list[dict[str, Any]],
) -> dict[str, Any]:
    domain_id = str(obj.get("domain_id") or "dom_product").strip() or "dom_product"
    obj_name = str(obj.get("obj_name") or obj_key)
    columns_by_name = {
        str(col.get("physical_col") or "").strip().lower(): col for col in columns
    }
    entity_ids = [str(b.get("entity_id")) for b in bindings if b.get("entity_id")]
    default_entity_id = entity_ids[0] if entity_ids else None

    created_pools = 0
    updated_pools = 0
    created_mappings = 0
    synced_mappings = 0
    bound_secondary_count = 0
    join_only_count = 0
    imported_columns: list[dict[str, Any]] = []

    for item in items:
        physical_col = str(item.get("physical_col") or "").strip()
        col_meta = columns_by_name.get(physical_col.lower())
        if col_meta is None:
            raise MetaValidationError(
                f"物理列 {physical_col} 不存在于数据对象 {obj_key} 的返回列："
                f"{list(columns_by_name.keys())}"
            )
        action = str(item.get("action") or "CREATE_NEW").strip().upper()
        comment = str(item.get("comment") or col_meta.get("comment") or "").strip()
        inferred_type = str(
            item.get("inferred_type") or col_meta.get("inferred_type") or "OTHER"
        )
        suggested_role = str(
            item.get("suggested_role") or col_meta.get("suggested_role") or "DIMENSION"
        )
        item_entity_id = (
            str(item.get("entity_id") or "").strip() or default_entity_id
        )

        target_pool_id: str | None = None
        target_pool_name: str = ""
        status = "created"
        pool_ai_visible: bool | None = None
        pool_is_join_only: bool | None = None

        if action == "BIND_SECONDARY":
            target_pool_id = _resolve_bind_target_pool_id(item, obj_key, physical_col)
            pool_row = _pool_exists(conn, target_pool_id)
            if pool_row is None:
                raise MetaValidationError(
                    f"BIND_SECONDARY 目标语义字段不存在：{target_pool_id}"
                )
            target_pool_name = str(pool_row.get("pool_name") or target_pool_id)
            if _ensure_secondary_mapping(conn, target_pool_id, obj_key, physical_col):
                created_mappings += 1
            else:
                synced_mappings += 1
            bound_secondary_count += 1
            status = "bound_secondary"
            pool_ai_visible = bool(pool_row.get("ai_visible", True))
            pool_is_join_only = bool(pool_row.get("is_join_only", False))

        elif action == "MARK_JOIN_ONLY":
            preferred_pool_id = (
                str(
                    item.get("suggested_pool_id")
                    or item.get("pool_id")
                    or item.get("target_pool_id")
                    or ""
                ).strip()
                or None
            )
            # 优先复用该对象该列已有的 LOCAL_FIELD 语义字段
            existing_local = conn.execute(
                "SELECT m.mapping_id, m.pool_id, p.pool_name "
                "FROM meta_pool_mapping m "
                "JOIN meta_field_pool p ON p.pool_id = m.pool_id "
                "WHERE m.obj_id = %s AND lower(m.field_name) = lower(%s) "
                "  AND p.scope_type = 'LOCAL_FIELD' "
                "ORDER BY m.mapping_id LIMIT 1",
                (obj_key, physical_col),
            ).fetchone()
            if existing_local is not None:
                target_pool_id = str(existing_local["pool_id"])
                target_pool_name = str(
                    existing_local.get("pool_name") or target_pool_id
                )
                conn.execute(
                    "UPDATE meta_field_pool SET ai_visible = FALSE, is_join_only = TRUE, "
                    "updated_at = now() WHERE pool_id = %s",
                    (target_pool_id,),
                )
                updated_pools += 1
                if _ensure_primary_mapping(conn, target_pool_id, obj_key, physical_col)[0]:
                    created_mappings += 1
                else:
                    synced_mappings += 1
                status = "marked_join_only"
            else:
                target_pool_id = _generate_unique_local_pool_id(
                    conn, obj_key, physical_col, preferred_pool_id
                )
                target_pool_name = comment or physical_col
                data_type = _semantic_pool_data_type(inferred_type)
                is_time_axis = str(inferred_type or "").upper() == "DATE"
                conn.execute(
                    "INSERT INTO meta_field_pool "
                    "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, "
                    " is_time_axis, synonyms, status, domain_id, pool_kind, additivity, "
                    " scope_type, owner_object_id, column_comment, entity_id, "
                    " ai_visible, is_join_only) "
                    "VALUES (%s, %s, %s, %s, NULL, 'SOFT', %s, %s, 'ACTIVE', %s, "
                    " 'BASE', 'ADDITIVE', 'LOCAL_FIELD', %s, %s, %s, FALSE, TRUE)",
                    (
                        target_pool_id,
                        target_pool_name,
                        comment or f"{obj_name} 列 {physical_col}（仅关联外键）",
                        data_type,
                        is_time_axis,
                        [],
                        domain_id,
                        obj_key,
                        comment,
                        item_entity_id,
                    ),
                )
                created_pools += 1
                if _ensure_primary_mapping(conn, target_pool_id, obj_key, physical_col)[0]:
                    created_mappings += 1
                else:
                    synced_mappings += 1
                status = "marked_join_only"
            join_only_count += 1
            pool_ai_visible = False
            pool_is_join_only = True

        else:
            # CREATE_NEW：全新业务属性/指标列
            requested_pool_id = str(
                item.get("pool_id") or item.get("suggested_pool_id") or ""
            ).strip() or None
            existing_pool = (
                _pool_exists(conn, requested_pool_id) if requested_pool_id else None
            )
            if existing_pool is not None:
                target_pool_id = str(existing_pool["pool_id"])
                target_pool_name = str(
                    existing_pool.get("pool_name")
                    or item.get("pool_name")
                    or comment
                    or physical_col
                )
                if _ensure_secondary_mapping(conn, target_pool_id, obj_key, physical_col):
                    created_mappings += 1
                else:
                    synced_mappings += 1
                status = "synced"
                pool_ai_visible = bool(existing_pool.get("ai_visible", True))
                pool_is_join_only = bool(existing_pool.get("is_join_only", False))
            else:
                target_pool_id = _generate_unique_local_pool_id(
                    conn, obj_key, physical_col, requested_pool_id
                )
                target_pool_name = str(
                    item.get("pool_name") or comment or physical_col
                ).strip()
                pool_desc = str(
                    item.get("pool_desc") or comment or f"{obj_name} 列 {physical_col}"
                )
                data_type = str(
                    item.get("data_type") or _semantic_pool_data_type(inferred_type)
                )
                is_time_axis = bool(
                    item.get("is_time_axis")
                    if "is_time_axis" in item
                    else str(inferred_type or "").upper() == "DATE"
                )
                additivity = str(
                    item.get("agg_rule") or item.get("additivity") or "ADDITIVE"
                ).strip().upper()
                if additivity not in _ALLOWED_ADDITIVITIES:
                    additivity = "ADDITIVE"
                synonyms = item.get("synonyms") or []
                if not isinstance(synonyms, list):
                    synonyms = []
                group_id = str(item.get("group_id") or "").strip() or None
                if group_id is not None:
                    group_exists = conn.execute(
                        "SELECT 1 FROM meta_field_group WHERE group_id = %s",
                        (group_id,),
                    ).fetchone()
                    if group_exists is None:
                        group_id = None
                ai_visible = bool(item.get("ai_visible", True))
                is_join_only = bool(item.get("is_join_only", False))
                if is_join_only and "ai_visible" not in item:
                    ai_visible = False
                conn.execute(
                    "INSERT INTO meta_field_pool "
                    "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, "
                    " is_time_axis, synonyms, status, domain_id, pool_kind, additivity, "
                    " scope_type, owner_object_id, column_comment, entity_id, "
                    " group_id, ai_visible, is_join_only) "
                    "VALUES (%s, %s, %s, %s, %s, 'SOFT', %s, %s, 'ACTIVE', %s, "
                    " 'BASE', %s, 'LOCAL_FIELD', %s, %s, %s, %s, %s, %s)",
                    (
                        target_pool_id,
                        target_pool_name,
                        pool_desc,
                        data_type,
                        item.get("unit"),
                        is_time_axis,
                        [str(entry) for entry in synonyms],
                        domain_id,
                        additivity,
                        obj_key,
                        comment,
                        item_entity_id,
                        group_id,
                        ai_visible,
                        is_join_only,
                    ),
                )
                created_pools += 1
                # 新池无主映射冲突，直接建主映射
                conn.execute(
                    "INSERT INTO meta_pool_mapping "
                    "(pool_id, obj_id, field_name, is_primary) "
                    "VALUES (%s, %s, %s, TRUE)",
                    (target_pool_id, obj_key, physical_col),
                )
                created_mappings += 1
                pool_ai_visible = ai_visible
                pool_is_join_only = is_join_only
                status = "created"

        # 显式切换 ai_visible / is_join_only（仅当请求显式携带且目标池存在）
        if target_pool_id is not None and (
            "ai_visible" in item or "is_join_only" in item
        ):
            explicit_updates: dict[str, Any] = {}
            if "ai_visible" in item and item.get("ai_visible") is not None:
                explicit_updates["ai_visible"] = bool(item["ai_visible"])
            if "is_join_only" in item and item.get("is_join_only") is not None:
                join_only = bool(item["is_join_only"])
                explicit_updates["is_join_only"] = join_only
                if join_only and "ai_visible" not in item:
                    explicit_updates["ai_visible"] = False
            if explicit_updates:
                set_clause = ", ".join(f"{column} = %s" for column in explicit_updates)
                conn.execute(
                    f"UPDATE meta_field_pool SET {set_clause}, updated_at = now() "
                    "WHERE pool_id = %s",
                    list(explicit_updates.values()) + [target_pool_id],
                )
                if action != "MARK_JOIN_ONLY" or "ai_visible" in item or "is_join_only" in item:
                    updated_pools += 1
                pool_ai_visible = bool(
                    explicit_updates.get(
                        "ai_visible", pool_ai_visible if pool_ai_visible is not None else True
                    )
                )
                pool_is_join_only = bool(
                    explicit_updates.get(
                        "is_join_only",
                        pool_is_join_only if pool_is_join_only is not None else False,
                    )
                )

        imported_columns.append(
            {
                "physical_col": physical_col,
                "pool_id": str(target_pool_id or ""),
                "pool_name": target_pool_name,
                "comment": comment,
                "inferred_type": inferred_type,
                "suggested_role": suggested_role,
                "status": status,
                "action": action,
                "recommended_action": action,
                "target_pool_id": target_pool_id,
                "ai_visible": pool_ai_visible,
                "is_join_only": pool_is_join_only,
                "entity_id": item_entity_id,
                "group_id": item.get("group_id"),
            }
        )

    return {
        "object_id": obj_key,
        "imported_count": len(imported_columns),
        "created_pools": created_pools,
        "updated_pools": updated_pools,
        "created_mappings": created_mappings,
        "synced_mappings": synced_mappings,
        "bound_secondary_count": bound_secondary_count,
        "join_only_count": join_only_count,
        "columns": imported_columns,
    }


def import_semantic_fields(
    object_id: str, payload: Any = None
) -> dict[str, Any]:
    """解析数据对象显式 SQL 输出列并一键导入/同步 LOCAL_FIELD 语义字段与主映射。"""
    obj_key = str(object_id or "").strip()
    if not obj_key:
        raise MetaValidationError("object_id 不能为空")
    conn = get_meta_conn()
    try:
        obj_row = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (obj_key,)
        ).fetchone()
    finally:
        conn.close()
    if obj_row is None:
        raise MetaNotFoundError(f"数据对象不存在：{obj_key}")
    obj = dict(obj_row)
    payload_items = _normalize_import_payload_items(payload)
    columns = _inspect_object_columns(
        obj_key, obj, allow_star=payload_items is not None
    )
    if payload_items is not None:
        if not columns:
            raise MetaValidationError(f"数据对象 {obj_key} 未返回任何物理列")
        conn = get_meta_conn()
        try:
            bindings = _load_object_bindings(conn, obj_key)
            result = _apply_semantic_import_actions(
                conn, obj_key, obj, columns, payload_items, bindings
            )
            conn.commit()
            return result
        except MetaValidationError:
            conn.rollback()
            raise
        except psycopg.IntegrityError as exc:
            conn.rollback()
            raise MetaValidationError(f"语义字段导入失败：{exc}") from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    datasource_id = str(obj.get("datasource_id") or "ds_default_pg")
    sql_template = str(obj.get("sql_template") or "").strip()
    domain_id = str(obj.get("domain_id") or "dom_product").strip() or "dom_product"
    obj_name = str(obj.get("obj_name") or obj_key)
    created_pools = 0
    updated_pools = 0
    created_mappings = 0
    synced_mappings = 0
    imported_columns: list[dict[str, Any]] = []

    conn = get_meta_conn()
    try:
        for column in columns:
            physical_col = str(column.get("physical_col") or "").strip()
            if not physical_col:
                continue
            comment = str(column.get("comment") or "").strip()
            inferred_type = str(column.get("inferred_type") or "OTHER")
            suggested_role = str(column.get("suggested_role") or "DIMENSION")
            existing_mapping = conn.execute(
                "SELECT m.mapping_id, m.pool_id, m.is_primary, "
                " p.pool_name AS pool_name, p.scope_type AS scope_type, "
                " p.column_comment AS column_comment "
                "FROM meta_pool_mapping m "
                "JOIN meta_field_pool p ON p.pool_id = m.pool_id "
                "WHERE m.obj_id = %s AND m.field_name = %s "
                "ORDER BY m.mapping_id LIMIT 1",
                (obj_key, physical_col),
            ).fetchone()
            if existing_mapping is not None:
                existing_map = dict(existing_mapping)
                pool_id = str(existing_map["pool_id"])
                # 增量同步注释，不覆盖人工维护的同义词与展示配置
                if comment and str(existing_map.get("column_comment") or "") != comment:
                    conn.execute(
                        "UPDATE meta_field_pool SET column_comment = %s, "
                        "updated_at = now() WHERE pool_id = %s",
                        (comment, pool_id),
                    )
                    updated_pools += 1
                if (
                    not bool(existing_map.get("is_primary"))
                    and str(existing_map.get("scope_type") or "SHARED_POOL")
                    == "LOCAL_FIELD"
                ):
                    existing_primary = conn.execute(
                        "SELECT mapping_id FROM meta_pool_mapping "
                        "WHERE pool_id = %s AND is_primary = TRUE",
                        (pool_id,),
                    ).fetchone()
                    if existing_primary is None:
                        conn.execute(
                            "UPDATE meta_pool_mapping SET is_primary = TRUE "
                            "WHERE mapping_id = %s",
                            (existing_map["mapping_id"],),
                        )
                synced_mappings += 1
                imported_columns.append(
                    {
                        "physical_col": physical_col,
                        "pool_id": pool_id,
                        "pool_name": str(
                            existing_map.get("pool_name") or comment or physical_col
                        ),
                        "comment": comment,
                        "inferred_type": inferred_type,
                        "suggested_role": suggested_role,
                        "status": "synced",
                    }
                )
                continue

            base_pool_id = _semantic_local_pool_id(obj_key, physical_col)
            pool_id = base_pool_id
            suffix = 2
            while conn.execute(
                "SELECT 1 FROM meta_field_pool WHERE pool_id = %s", (pool_id,)
            ).fetchone() is not None:
                pool_id = f"{base_pool_id[:56]}_{suffix}"
                suffix += 1
            pool_name = comment or physical_col
            pool_desc = comment or f"{obj_name} 列 {physical_col}"
            data_type = _semantic_pool_data_type(inferred_type)
            is_time_axis = str(inferred_type or "").upper() == "DATE"
            additivity = "ADDITIVE"
            conn.execute(
                "INSERT INTO meta_field_pool "
                "(pool_id, pool_name, pool_desc, data_type, unit, lock_level, "
                " is_time_axis, synonyms, status, domain_id, pool_kind, additivity, "
                " scope_type, owner_object_id, column_comment) "
                "VALUES (%s, %s, %s, %s, NULL, 'SOFT', %s, %s, 'ACTIVE', %s, 'BASE', %s, "
                " 'LOCAL_FIELD', %s, %s)",
                (
                    pool_id,
                    pool_name,
                    pool_desc,
                    data_type,
                    is_time_axis,
                    [],
                    domain_id,
                    additivity,
                    obj_key,
                    comment,
                ),
            )
            conn.execute(
                "INSERT INTO meta_pool_mapping "
                "(pool_id, obj_id, field_name, is_primary) VALUES (%s, %s, %s, TRUE)",
                (pool_id, obj_key, physical_col),
            )
            created_pools += 1
            created_mappings += 1
            imported_columns.append(
                {
                    "physical_col": physical_col,
                    "pool_id": pool_id,
                    "pool_name": pool_name,
                    "comment": comment,
                    "inferred_type": inferred_type,
                    "suggested_role": suggested_role,
                    "status": "created",
                }
            )
        conn.commit()
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"语义字段导入失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "object_id": obj_key,
        "imported_count": len(imported_columns),
        "created_pools": created_pools,
        "updated_pools": updated_pools,
        "created_mappings": created_mappings,
        "synced_mappings": synced_mappings,
        "bound_secondary_count": 0,
        "join_only_count": 0,
        "columns": imported_columns,
    }


# ---------------------------------------------------------------------------
# 关联拓扑边 CRUD
# ---------------------------------------------------------------------------


def list_edges() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute("SELECT * FROM meta_join_edge ORDER BY edge_id").fetchall()
        return [_row_to_edge(row) for row in rows]
    finally:
        conn.close()


def _normalize_join_keys(payload: Any, data: dict[str, Any]) -> list[dict[str, str]]:
    raw_keys: Any = data.get("join_keys")
    if hasattr(payload, "join_keys") and getattr(payload, "join_keys"):
        raw_keys = [item.model_dump() for item in getattr(payload, "join_keys")]
    if not raw_keys and data.get("join_keys_json"):
        try:
            raw_keys = json.loads(data["join_keys_json"])
        except json.JSONDecodeError as exc:
            raise MetaValidationError("join_keys_json 不是合法 JSON") from exc
    if not isinstance(raw_keys, list) or not raw_keys:
        raise MetaValidationError("关联边必须提供至少一组 join_keys")
    normalized: list[dict[str, str]] = []
    for item in raw_keys:
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if not isinstance(item, dict):
            raise MetaValidationError("join_keys 元素必须为对象")
        left_field = str(item.get("left_field") or "").strip()
        right_field = str(item.get("right_field") or "").strip()
        if not left_field or not right_field:
            raise MetaValidationError("join_keys 元素必须包含 left_field 与 right_field")
        normalized.append({"left_field": left_field, "right_field": right_field})
    return normalized


def _normalize_join_type(value: Any) -> str:
    raw = str(value or "LEFT").strip().upper()
    mapping = {
        "LEFT": "LEFT",
        "LEFT JOIN": "LEFT",
        "LEFT OUTER JOIN": "LEFT",
        "INNER": "INNER",
        "INNER JOIN": "INNER",
    }
    normalized = mapping.get(raw, raw)
    if normalized not in _ALLOWED_JOIN_TYPES:
        raise MetaValidationError("join_type 只能是 LEFT 或 INNER")
    return normalized


def _normalize_time_align_mode(value: Any) -> str:
    normalized = str(value or "NONE").strip().upper()
    if normalized not in _ALLOWED_TIME_ALIGN_MODES:
        raise MetaValidationError("time_align_mode 只能是 NONE 或 COMMON_WATERMARK")
    return normalized


def _normalize_route_priority(value: Any) -> str:
    normalized = str(value or "NORMAL").strip().upper()
    if normalized not in _ALLOWED_ROUTE_PRIORITIES:
        raise MetaValidationError("route_priority 只能是 NORMAL 或 PREFERRED")
    return normalized


def _normalize_relation_label(value: Any) -> str:
    label = str(value or "").strip()
    if len(label) > 64:
        raise MetaValidationError("relation_label 长度不能超过 64 个字符")
    return label


def create_edge(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    left_obj_id = str(data.get("left_obj_id") or "").strip()
    right_obj_id = str(data.get("right_obj_id") or "").strip()
    cardinality = str(data.get("cardinality") or "1:1").upper()
    description = str(data.get("description") or "")
    relation_label = _normalize_relation_label(data.get("relation_label"))
    time_align_mode = _normalize_time_align_mode(data.get("time_align_mode"))
    route_priority = _normalize_route_priority(data.get("route_priority"))
    join_type = _normalize_join_type(data.get("join_type"))
    if not left_obj_id or not right_obj_id:
        raise MetaValidationError("left_obj_id 与 right_obj_id 不能为空")
    if left_obj_id == right_obj_id:
        raise MetaValidationError("关联边左右对象不能相同")
    if cardinality not in _ALLOWED_CARDINALITIES:
        raise MetaValidationError(f"不支持的关联基数：{cardinality}")
    join_keys = _normalize_join_keys(payload, data)

    conn = get_meta_conn()
    try:
        left_obj = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (left_obj_id,)
        ).fetchone()
        right_obj = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (right_obj_id,)
        ).fetchone()
        if left_obj is None:
            raise MetaValidationError(f"左对象不存在：{left_obj_id}")
        if right_obj is None:
            raise MetaValidationError(f"右对象不存在：{right_obj_id}")
        left_ds = str(left_obj.get("datasource_id") or "ds_default_pg")
        right_ds = str(right_obj.get("datasource_id") or "ds_default_pg")
        if left_ds != right_ds:
            raise MetaValidationError(
                f"不支持跨物理数据源建立 JOIN 关系：{left_obj_id}({left_ds}) 与 "
                f"{right_obj_id}({right_ds}) 不在同一数据源"
            )

        left_columns = _validated_object_columns(
            left_obj["sql_template"], left_obj_id, left_ds
        )
        right_columns = _validated_object_columns(
            right_obj["sql_template"], right_obj_id, right_ds
        )
        for key in join_keys:
            if key["left_field"] not in left_columns:
                raise MetaValidationError(
                    f"左对象 {left_obj_id} 不存在关联字段：{key['left_field']}"
                )
            if key["right_field"] not in right_columns:
                raise MetaValidationError(
                    f"右对象 {right_obj_id} 不存在关联字段：{key['right_field']}"
                )

        inserted = conn.execute(
            "INSERT INTO meta_join_edge "
            "(left_obj_id, right_obj_id, cardinality, join_keys, description, "
            " relation_label, time_align_mode, route_priority, join_type) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING edge_id",
            (
                left_obj_id,
                right_obj_id,
                cardinality,
                Jsonb(join_keys),
                description,
                relation_label,
                time_align_mode,
                route_priority,
                join_type,
            ),
        ).fetchone()
        row = conn.execute(
            "SELECT * FROM meta_join_edge WHERE edge_id = %s",
            (inserted["edge_id"],),
        ).fetchone()
        conn.commit()
        return _row_to_edge(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"关联边保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_edge(edge_id: int, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_join_edge WHERE edge_id = %s", (edge_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"关联边不存在：{edge_id}")

        updates: dict[str, Any] = {}
        if "cardinality" in data and data["cardinality"] is not None:
            cardinality = str(data["cardinality"]).strip().upper()
            if cardinality not in _ALLOWED_CARDINALITIES:
                raise MetaValidationError(f"不支持的关联基数：{cardinality}")
            updates["cardinality"] = cardinality
        if "join_type" in data and data["join_type"] is not None:
            updates["join_type"] = _normalize_join_type(data["join_type"])
        if "time_align_mode" in data and data["time_align_mode"] is not None:
            updates["time_align_mode"] = _normalize_time_align_mode(
                data["time_align_mode"]
            )
        if "route_priority" in data and data["route_priority"] is not None:
            updates["route_priority"] = _normalize_route_priority(
                data["route_priority"]
            )
        if "relation_label" in data:
            updates["relation_label"] = _normalize_relation_label(
                data.get("relation_label")
            )
        if "description" in data:
            updates["description"] = str(data.get("description") or "")
        if "join_keys" in data or "join_keys_json" in data:
            updates["join_keys"] = Jsonb(_normalize_join_keys(payload, data))

        if not updates:
            return _row_to_edge(existing)
        set_clause = ", ".join(f"{column} = %s" for column in updates)
        params = list(updates.values()) + [edge_id]
        conn.execute(
            f"UPDATE meta_join_edge SET {set_clause} WHERE edge_id = %s",
            params,
        )
        row = conn.execute(
            "SELECT * FROM meta_join_edge WHERE edge_id = %s", (edge_id,)
        ).fetchone()
        conn.commit()
        return _row_to_edge(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"关联边更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_edge(edge_id: int) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_join_edge WHERE edge_id = %s", (edge_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"关联边不存在：{edge_id}")
        conn.execute("DELETE FROM meta_join_edge WHERE edge_id = %s", (edge_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Phase 2A：业务域 / 动态 Few-Shot / 实体索引配置 CRUD
# ---------------------------------------------------------------------------


def _json_object_field(value: Any, field_name: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise MetaValidationError(f"{field_name} 不是合法 JSON") from exc
        if isinstance(parsed, dict):
            return parsed
    raise MetaValidationError(f"{field_name} 必须为 JSON 对象")


def _normalize_alias_cols(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = [item.strip() for item in value.split(",") if item.strip()]
    else:
        parsed = value
    if not isinstance(parsed, (list, tuple, set)):
        raise MetaValidationError("alias_cols 必须为字符串数组")
    result: list[str] = []
    for item in parsed:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result


def _row_to_domain(row: Any) -> dict[str, Any]:
    return {
        "domain_id": row["domain_id"],
        "domain_name": row["domain_name"],
        "entity_name": row.get("entity_name") or "",
        "description": row.get("description") or "",
        "prompt_hints": row.get("prompt_hints") or "",
        "status": row.get("status") or "ACTIVE",
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _row_to_few_shot(row: Any) -> dict[str, Any]:
    raw_dsl = row.get("dsl_json")
    if isinstance(raw_dsl, str):
        try:
            raw_dsl = json.loads(raw_dsl)
        except json.JSONDecodeError:
            raw_dsl = {}
    return {
        "shot_id": row["shot_id"],
        "domain_id": row["domain_id"],
        "question": row["question"],
        "dsl_json": raw_dsl if isinstance(raw_dsl, dict) else {},
        "note": row.get("note") or "",
        "status": row.get("status") or "ACTIVE",
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _row_to_entity_config(row: Any) -> dict[str, Any]:
    alias_cols = row.get("alias_cols") or []
    if isinstance(alias_cols, str):
        alias_cols = _normalize_alias_cols(alias_cols)
    return {
        "entity_index_key": row["entity_index_key"],
        "domain_id": row.get("domain_id") or "dom_product",
        "display_name": row.get("display_name") or "",
        "source_object_id": row.get("source_object_id") or "",
        "code_col": row.get("code_col") or "",
        "name_col": row.get("name_col") or "",
        "alias_cols": [str(item) for item in alias_cols],
        "target_code_pool_id": row.get("target_code_pool_id") or "",
        "status": row.get("status") or "ACTIVE",
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


# ----------------------------- 业务域 -----------------------------


def list_domains() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute("SELECT * FROM meta_domain ORDER BY domain_id").fetchall()
        return [_row_to_domain(row) for row in rows]
    finally:
        conn.close()


def get_domain(domain_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_domain WHERE domain_id = %s", (domain_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise MetaNotFoundError(f"业务域不存在：{domain_id}")
    return _row_to_domain(row)


def create_domain(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    domain_id = str(data.get("domain_id") or "").strip()
    domain_name = str(data.get("domain_name") or "").strip()
    if not domain_id:
        raise MetaValidationError("domain_id 不能为空")
    if not domain_name:
        raise MetaValidationError("domain_name 不能为空")
    entity_name = str(data.get("entity_name") or "").strip()
    description = str(data.get("description") or "")
    prompt_hints = str(data.get("prompt_hints") or "")
    status = str(data.get("status") or "ACTIVE").upper()
    conn = get_meta_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM meta_domain WHERE domain_id = %s", (domain_id,)
        ).fetchone():
            raise MetaValidationError(f"业务域已存在：{domain_id}")
        row = conn.execute(
            "INSERT INTO meta_domain "
            "(domain_id, domain_name, entity_name, description, prompt_hints, status) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (domain_id, domain_name, entity_name, description, prompt_hints, status),
        ).fetchone()
        conn.commit()
        return _row_to_domain(row)
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"业务域保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_domain(domain_id: str, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_domain WHERE domain_id = %s", (domain_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"业务域不存在：{domain_id}")
        updates: dict[str, Any] = {}
        for key in ("domain_name", "entity_name", "description", "prompt_hints", "status"):
            if key not in data:
                continue
            value = data[key]
            if key in ("domain_name", "status") and (
                value is None or not str(value).strip()
            ):
                raise MetaValidationError(f"{key} 不能为空")
            text = str(value or "").strip() if key in ("domain_name", "entity_name", "status") else str(value or "")
            updates[key] = text.upper() if key == "status" else text
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [domain_id]
            row = conn.execute(
                f"UPDATE meta_domain SET {set_clause}, updated_at = now() "
                "WHERE domain_id = %s RETURNING *",
                params,
            ).fetchone()
            conn.commit()
            return _row_to_domain(row)
        return _row_to_domain(existing)
    except MetaValidationError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_domain(domain_id: str) -> None:
    conn = get_meta_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM meta_domain WHERE domain_id = %s", (domain_id,)
        ).fetchone() is None:
            raise MetaNotFoundError(f"业务域不存在：{domain_id}")
        conn.execute("DELETE FROM meta_domain WHERE domain_id = %s", (domain_id,))
        conn.commit()
    except MetaNotFoundError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ----------------------------- 动态 Few-Shot -----------------------------


def list_few_shots(domain_id: str | None = None) -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        if domain_id:
            rows = conn.execute(
                "SELECT * FROM meta_few_shot WHERE domain_id = %s ORDER BY shot_id",
                (domain_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM meta_few_shot ORDER BY shot_id").fetchall()
        return [_row_to_few_shot(row) for row in rows]
    finally:
        conn.close()


def get_few_shot(shot_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_few_shot WHERE shot_id = %s", (shot_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise MetaNotFoundError(f"Few-Shot 样例不存在：{shot_id}")
    return _row_to_few_shot(row)


def create_few_shot(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    shot_id = str(data.get("shot_id") or "").strip() or f"shot_{uuid.uuid4().hex[:12]}"
    domain_id = str(data.get("domain_id") or "").strip()
    question = str(data.get("question") or "").strip()
    note = str(data.get("note") or "")
    status = str(data.get("status") or "ACTIVE").upper()
    if not domain_id:
        raise MetaValidationError("domain_id 不能为空")
    if not question:
        raise MetaValidationError("question 不能为空")
    dsl_json = _json_object_field(data.get("dsl_json"), "dsl_json")

    conn = get_meta_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM meta_few_shot WHERE shot_id = %s", (shot_id,)
        ).fetchone():
            raise MetaValidationError(f"Few-Shot 样例已存在：{shot_id}")
        if conn.execute(
            "SELECT 1 FROM meta_domain WHERE domain_id = %s", (domain_id,)
        ).fetchone() is None:
            raise MetaValidationError(f"业务域不存在：{domain_id}")
        row = conn.execute(
            "INSERT INTO meta_few_shot "
            "(shot_id, domain_id, question, dsl_json, note, status) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (shot_id, domain_id, question, Jsonb(dsl_json), note, status),
        ).fetchone()
        conn.commit()
        return _row_to_few_shot(row)
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"Few-Shot 样例保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_few_shot(shot_id: str, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_few_shot WHERE shot_id = %s", (shot_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"Few-Shot 样例不存在：{shot_id}")
        updates: dict[str, Any] = {}
        if "domain_id" in data:
            domain_id = str(data["domain_id"] or "").strip()
            if not domain_id:
                raise MetaValidationError("domain_id 不能为空")
            if conn.execute(
                "SELECT 1 FROM meta_domain WHERE domain_id = %s", (domain_id,)
            ).fetchone() is None:
                raise MetaValidationError(f"业务域不存在：{domain_id}")
            updates["domain_id"] = domain_id
        if "question" in data:
            question = str(data["question"] or "").strip()
            if not question:
                raise MetaValidationError("question 不能为空")
            updates["question"] = question
        if "dsl_json" in data:
            updates["dsl_json"] = Jsonb(_json_object_field(data["dsl_json"], "dsl_json"))
        if "note" in data:
            updates["note"] = str(data["note"] or "")
        if "status" in data:
            status = str(data["status"] or "").strip().upper()
            if not status:
                raise MetaValidationError("status 不能为空")
            updates["status"] = status
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [shot_id]
            row = conn.execute(
                f"UPDATE meta_few_shot SET {set_clause}, updated_at = now() "
                "WHERE shot_id = %s RETURNING *",
                params,
            ).fetchone()
            conn.commit()
            return _row_to_few_shot(row)
        return _row_to_few_shot(existing)
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"Few-Shot 样例更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_few_shot(shot_id: str) -> None:
    conn = get_meta_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM meta_few_shot WHERE shot_id = %s", (shot_id,)
        ).fetchone() is None:
            raise MetaNotFoundError(f"Few-Shot 样例不存在：{shot_id}")
        conn.execute("DELETE FROM meta_few_shot WHERE shot_id = %s", (shot_id,))
        conn.commit()
    except MetaNotFoundError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ----------------------------- 实体索引配置 -----------------------------


def _validate_entity_config(conn: Any, config: dict[str, Any]) -> None:
    source_object_id = str(config.get("source_object_id") or "").strip()
    code_col = str(config.get("code_col") or "").strip()
    name_col = str(config.get("name_col") or "").strip()
    alias_cols = [str(item) for item in (config.get("alias_cols") or [])]
    target_code_pool_id = str(config.get("target_code_pool_id") or "").strip()
    if not source_object_id:
        raise MetaValidationError("source_object_id 不能为空")
    if not code_col or not name_col:
        raise MetaValidationError("code_col 与 name_col 不能为空")
    if not target_code_pool_id:
        raise MetaValidationError("target_code_pool_id 不能为空")
    obj_row = conn.execute(
        "SELECT * FROM meta_data_object WHERE obj_id = %s", (source_object_id,)
    ).fetchone()
    if obj_row is None:
        raise MetaValidationError(f"实体来源数据对象不存在：{source_object_id}")
    source_datasource_id = str(obj_row.get("datasource_id") or "ds_default_pg")
    columns = _validated_object_columns(
        obj_row["sql_template"], source_object_id, source_datasource_id
    )
    for column in [code_col, name_col, *alias_cols]:
        if column not in columns:
            raise MetaValidationError(
                f"实体配置列 {column} 不存在于数据对象 {source_object_id} 的返回列：{columns}"
            )
    if conn.execute(
        "SELECT 1 FROM meta_field_pool WHERE pool_id = %s", (target_code_pool_id,)
    ).fetchone() is None:
        raise MetaValidationError(f"目标编码语义字段不存在：{target_code_pool_id}")


def list_entity_configs() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_entity_config ORDER BY entity_index_key"
        ).fetchall()
        return [_row_to_entity_config(row) for row in rows]
    finally:
        conn.close()


def get_entity_config(entity_index_key: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_entity_config WHERE entity_index_key = %s",
            (entity_index_key,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise MetaNotFoundError(f"实体索引配置不存在：{entity_index_key}")
    return _row_to_entity_config(row)


def create_entity_config(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    entity_index_key = str(data.get("entity_index_key") or "").strip()
    display_name = str(data.get("display_name") or "").strip()
    if not entity_index_key:
        raise MetaValidationError("entity_index_key 不能为空")
    if not display_name:
        raise MetaValidationError("display_name 不能为空")
    domain_id = str(data.get("domain_id") or "dom_product").strip()
    if not domain_id:
        raise MetaValidationError("domain_id 不能为空")
    alias_cols = _normalize_alias_cols(data.get("alias_cols"))
    status = str(data.get("status") or "ACTIVE").upper()
    config = {
        "entity_index_key": entity_index_key,
        "domain_id": domain_id,
        "display_name": display_name,
        "source_object_id": str(data.get("source_object_id") or "").strip(),
        "code_col": str(data.get("code_col") or "").strip(),
        "name_col": str(data.get("name_col") or "").strip(),
        "alias_cols": alias_cols,
        "target_code_pool_id": str(data.get("target_code_pool_id") or "").strip(),
        "status": status,
    }
    conn = get_meta_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM meta_entity_config WHERE entity_index_key = %s",
            (entity_index_key,),
        ).fetchone():
            raise MetaValidationError(f"实体索引配置已存在：{entity_index_key}")
        _validate_entity_config(conn, config)
        row = conn.execute(
            "INSERT INTO meta_entity_config "
            "(entity_index_key, domain_id, display_name, source_object_id, code_col, "
            " name_col, alias_cols, target_code_pool_id, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                entity_index_key,
                domain_id,
                display_name,
                config["source_object_id"],
                config["code_col"],
                config["name_col"],
                alias_cols,
                config["target_code_pool_id"],
                status,
            ),
        ).fetchone()
        conn.commit()
        return _row_to_entity_config(row)
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"实体索引配置保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_entity_config(entity_index_key: str, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_entity_config WHERE entity_index_key = %s",
            (entity_index_key,),
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"实体索引配置不存在：{entity_index_key}")
        current = _row_to_entity_config(existing)
        for key in (
            "domain_id",
            "display_name",
            "source_object_id",
            "code_col",
            "name_col",
            "target_code_pool_id",
            "status",
        ):
            if key in data:
                value = str(data[key] or "").strip()
                if not value:
                    raise MetaValidationError(f"{key} 不能为空")
                current[key] = value.upper() if key == "status" else value
        if "alias_cols" in data:
            current["alias_cols"] = _normalize_alias_cols(data["alias_cols"])
        _validate_entity_config(conn, current)
        row = conn.execute(
            "UPDATE meta_entity_config SET domain_id = %s, display_name = %s, "
            " source_object_id = %s, code_col = %s, name_col = %s, alias_cols = %s, "
            " target_code_pool_id = %s, status = %s, updated_at = now() "
            "WHERE entity_index_key = %s RETURNING *",
            (
                current["domain_id"],
                current["display_name"],
                current["source_object_id"],
                current["code_col"],
                current["name_col"],
                current["alias_cols"],
                current["target_code_pool_id"],
                current["status"],
                entity_index_key,
            ),
        ).fetchone()
        conn.commit()
        return _row_to_entity_config(row)
    except MetaValidationError:
        conn.rollback()
        raise
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"实体索引配置更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_entity_config(entity_index_key: str) -> None:
    conn = get_meta_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM meta_entity_config WHERE entity_index_key = %s",
            (entity_index_key,),
        ).fetchone() is None:
            raise MetaNotFoundError(f"实体索引配置不存在：{entity_index_key}")
        conn.execute(
            "DELETE FROM meta_entity_config WHERE entity_index_key = %s",
            (entity_index_key,),
        )
        conn.commit()
    except MetaNotFoundError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 全量快照（经 wh_readonly 提取实体记录）
# ---------------------------------------------------------------------------


def _extract_entity_records(
    config: dict[str, Any], source_object: dict[str, Any] | None
) -> list[dict[str, Any]]:
    if not source_object:
        return []
    sql_template = str(source_object.get("sql_template") or "").strip().rstrip(";")
    if not sql_template:
        return []
    code_col = str(config.get("code_col") or "").strip()
    name_col = str(config.get("name_col") or "").strip()
    alias_cols = [str(item) for item in (config.get("alias_cols") or [])]
    if not code_col or not name_col:
        return []
    datasource_id = str(source_object.get("datasource_id") or "ds_default_pg")
    try:
        if datasource_id != "ds_default_pg":
            from app.db import ds_manager

            columns, rows = ds_manager.execute_readonly_query(
                datasource_id, f"SELECT * FROM ({sql_template}) AS _entity_src"
            )
        else:
            conn = get_warehouse_ro_conn()
            try:
                cursor = conn.execute(f"SELECT * FROM ({sql_template}) AS _entity_src")
                columns = [
                    str(getattr(desc, "name", None) or desc[0])
                    for desc in (cursor.description or [])
                ]
                rows = cursor.fetchall()
            finally:
                conn.close()
        required = [code_col, name_col, *alias_cols]
        missing = [column for column in required if column not in columns]
        if missing:
            logger.warning(
                "实体索引 %s 的来源对象 %s 缺少列：%s",
                config.get("entity_index_key"),
                config.get("source_object_id"),
                missing,
            )
            return []
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            code_raw = row.get(code_col)
            if code_raw is None:
                continue
            code = str(code_raw).strip()
            if not code or code in seen:
                continue
            seen.add(code)
            name = str(row.get(name_col) or code).strip() or code
            aliases: list[str] = []
            for alias_col in alias_cols:
                alias_val = row.get(alias_col)
                if alias_val is None:
                    continue
                alias_text = str(alias_val).strip()
                if alias_text and alias_text != name and alias_text not in aliases:
                    aliases.append(alias_text)
            records.append({"code": code, "name": name, "aliases": aliases})
        records.sort(key=lambda item: item["code"])
        return records
    except Exception:  # noqa: BLE001 - 单个实体索引提取失败不阻断整体快照
        logger.warning(
            "提取实体索引记录失败：%s", config.get("entity_index_key"), exc_info=True
        )
        return []


def _snapshot_pool_entry(row: Any) -> dict[str, Any]:
    """将 meta_field_pool 行转换为 AI 快照语义字段结构。"""
    return {
        "pool_id": row["pool_id"],
        "pool_name": row["pool_name"],
        "pool_desc": row["pool_desc"] or "",
        "data_type": row["data_type"] or "STRING",
        "unit": row["unit"],
        "lock_level": row["lock_level"],
        "is_time_axis": bool(row["is_time_axis"]),
        "synonyms": [str(item) for item in (row["synonyms"] or [])],
        "enum_values": row["enum_values"]
        if isinstance(row["enum_values"], dict)
        else _parse_json_or_none(row["enum_values"]),
        "status": row["status"],
        "domain_id": str(row.get("domain_id") or ""),
        "pool_kind": str(row.get("pool_kind") or "BASE"),
        "formula_expr": row.get("formula_expr"),
        "formula_deps": [str(item) for item in (row.get("formula_deps") or [])],
        "additivity": str(row.get("additivity") or "ADDITIVE"),
        "entity_index_key": row.get("entity_index_key"),
        "scope_type": str(row.get("scope_type") or "SHARED_POOL"),
        "owner_object_id": row.get("owner_object_id"),
        "column_comment": str(row.get("column_comment") or ""),
        "entity_id": row.get("entity_id"),
        "dict_id": row.get("dict_id"),
        "group_id": row.get("group_id"),
        "ai_visible": bool(row.get("ai_visible", True)),
        "is_join_only": bool(row.get("is_join_only", False)),
    }


def _evaluate_pool_health(
    pool_rows: list[dict[str, Any]],
    object_rows: list[dict[str, Any]],
    mapping_rows: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """评估 ACTIVE 语义字段有效健康态，返回 (可用池 ID 列表, 熔断池条目列表)。

    - 基础语义字段：至少存在 1 条指向 ACTIVE 且非 BROKEN 数据对象的映射方可用；
    - 衍生公式池：所有 formula_deps 依赖池均可用方可用（递归防循环）。
    """
    pools = {str(row["pool_id"]): dict(row) for row in pool_rows}
    objects = {str(row["obj_id"]): dict(row) for row in object_rows}
    healthy_object_ids = {
        obj_id
        for obj_id, obj in objects.items()
        if str(obj.get("status") or "ACTIVE").upper() == "ACTIVE"
        and str(obj.get("health_status") or "HEALTHY").upper() != "BROKEN"
    }
    broken_object_ids = {
        obj_id
        for obj_id, obj in objects.items()
        if str(obj.get("status") or "ACTIVE").upper() == "ACTIVE"
        and str(obj.get("health_status") or "HEALTHY").upper() == "BROKEN"
    }
    mappings_by_pool: dict[str, list[str]] = {}
    for row in mapping_rows:
        mappings_by_pool.setdefault(str(row["pool_id"]), []).append(
            str(row.get("obj_id") or "")
        )

    availability: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    visiting: set[str] = set()

    def _evaluate(pool_id: str) -> bool:
        if pool_id in availability:
            return availability[pool_id]
        pool = pools.get(pool_id)
        if pool is None:
            availability[pool_id] = False
            reasons[pool_id] = "语义字段不存在或未启用"
            return False
        if pool_id in visiting:
            availability[pool_id] = False
            reasons[pool_id] = "衍生公式存在循环依赖"
            return False
        visiting.add(pool_id)
        kind = str(pool.get("pool_kind") or "BASE").strip().upper()
        if kind == "FORMULA":
            deps = _normalize_formula_deps(
                pool.get("formula_deps"), str(pool.get("formula_expr") or "")
            )
            if not deps:
                available = False
                reason = "衍生公式缺少 formula_deps/formula_expr 依赖"
            else:
                unavailable_deps = [
                    dep for dep in deps if not _evaluate(dep)
                ]
                available = not unavailable_deps
                reason = (
                    ""
                    if available
                    else "依赖语义字段已熔断：" + "、".join(unavailable_deps)
                )
        else:
            mapped_objs = [
                obj_id for obj_id in mappings_by_pool.get(pool_id, []) if obj_id
            ]
            healthy_mappings = [
                obj_id for obj_id in mapped_objs if obj_id in healthy_object_ids
            ]
            if healthy_mappings:
                available = True
                reason = ""
            elif mapped_objs:
                available = False
                broken_mapped = sorted(
                    set(obj_id for obj_id in mapped_objs if obj_id in broken_object_ids)
                )
                if broken_mapped:
                    reason = (
                        "映射的数据对象均已熔断维护："
                        + "、".join(broken_mapped)
                    )
                else:
                    reason = "映射的数据对象均不可用（未启用或不存在）"
            else:
                # 新建尚未配置映射的语义字段不视为熔断，保持既有元数据热同步兼容
                available = True
                reason = ""
        visiting.discard(pool_id)
        availability[pool_id] = available
        if not available:
            reasons[pool_id] = reason or "语义字段不可用"
        return available

    for pool_id in pools:
        _evaluate(pool_id)

    available_ids = sorted(pid for pid in pools if availability.get(pid))
    broken_entries: list[dict[str, Any]] = []
    for pool_id in sorted(pools):
        if availability.get(pool_id):
            continue
        entry = _snapshot_pool_entry(pools[pool_id])
        entry["reason"] = reasons.get(pool_id) or "语义字段不可用"
        broken_entries.append(entry)
    return available_ids, broken_entries


def get_broken_pool_map() -> dict[str, dict[str, Any]]:
    """返回当前不可用（处于熔断维护态）的 ACTIVE 语义字段映射。"""
    conn = get_meta_conn()
    try:
        pool_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM meta_field_pool WHERE status = 'ACTIVE' ORDER BY pool_id"
            ).fetchall()
        ]
        object_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT obj_id, status, health_status FROM meta_data_object"
            ).fetchall()
        ]
        mapping_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT mapping_id, pool_id, obj_id FROM meta_pool_mapping"
            ).fetchall()
        ]
    finally:
        conn.close()
    _available, broken_entries = _evaluate_pool_health(
        pool_rows, object_rows, mapping_rows
    )
    return {str(item["pool_id"]): item for item in broken_entries}


def list_active_healthy_pools() -> list[dict[str, Any]]:
    """返回所有活跃且未熔断的语义字段（含 FORMULA）及业务域名称，供输入框快捷联想。"""
    conn = get_meta_conn()
    try:
        pool_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM meta_field_pool WHERE status = 'ACTIVE' ORDER BY pool_id"
            ).fetchall()
        ]
        object_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT obj_id, status, health_status FROM meta_data_object"
            ).fetchall()
        ]
        mapping_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT mapping_id, pool_id, obj_id FROM meta_pool_mapping"
            ).fetchall()
        ]
        domain_rows = conn.execute(
            "SELECT domain_id, domain_name FROM meta_domain "
            "WHERE status = 'ACTIVE' ORDER BY domain_id"
        ).fetchall()
    finally:
        conn.close()
    available_ids, _broken = _evaluate_pool_health(
        pool_rows, object_rows, mapping_rows
    )
    available_set = set(available_ids)
    domain_names = {
        str(row["domain_id"]): str(row["domain_name"] or row["domain_id"])
        for row in domain_rows
    }
    result: list[dict[str, Any]] = []
    for row in pool_rows:
        pool_id = str(row["pool_id"])
        if pool_id not in available_set:
            continue
        entry = _snapshot_pool_entry(row)
        domain_id = str(entry.get("domain_id") or "")
        result.append(
            {
                "pool_id": pool_id,
                "pool_name": str(entry.get("pool_name") or pool_id),
                "pool_desc": str(entry.get("pool_desc") or ""),
                "synonyms": list(entry.get("synonyms") or []),
                "pool_kind": str(entry.get("pool_kind") or "BASE").upper(),
                "formula_expr": entry.get("formula_expr"),
                "additivity": str(entry.get("additivity") or "ADDITIVE").upper(),
                "is_time_axis": bool(entry.get("is_time_axis")),
                "unit": entry.get("unit"),
                "domain_id": domain_id,
                "domain_name": domain_names.get(domain_id, domain_id),
            }
        )
    return result


def _parse_join_keys_payload(raw: Any) -> list[dict[str, str]]:
    """将 meta_join_edge.join_keys 解析为统一的键对列表。"""
    value = raw
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    result: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        left = (
            item.get("left_field")
            or item.get("source_field")
            or item.get("left")
            or item.get("source")
        )
        right = (
            item.get("right_field")
            or item.get("target_field")
            or item.get("right")
            or item.get("target")
        )
        if not left or not right:
            continue
        result.append({"left_field": str(left), "right_field": str(right)})
    return result


def _snapshot_relation_rows(conn: Any) -> list[dict[str, Any]]:
    """读取活跃对象关系视图（兼容仅存在基础表的环境）。"""
    try:
        rows = conn.execute(
            "SELECT * FROM meta_object_relation ORDER BY edge_id"
        ).fetchall()
    except Exception:  # noqa: BLE001 - 兼容未创建兼容视图的旧库
        rows = conn.execute("SELECT * FROM meta_join_edge ORDER BY edge_id").fetchall()
    return [dict(row) for row in rows]


def _build_snapshot_relations(
    relation_rows: list[dict[str, Any]],
    objects_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """将关系行转换为快照契约结构（仅保留两端对象均活跃的关系）。"""
    relations: list[dict[str, Any]] = []
    for row in sorted(relation_rows, key=lambda item: str(item.get("edge_id") or "")):
        source_id = str(
            row.get("source_object_id")
            or row.get("left_obj_id")
            or row.get("source")
            or ""
        ).strip()
        target_id = str(
            row.get("target_object_id")
            or row.get("right_obj_id")
            or row.get("target")
            or ""
        ).strip()
        if not source_id or not target_id:
            continue
        source_obj = objects_by_id.get(source_id)
        target_obj = objects_by_id.get(target_id)
        if source_obj is None or target_obj is None:
            continue
        if str(source_obj.get("status") or "ACTIVE").upper() != "ACTIVE":
            continue
        if str(target_obj.get("status") or "ACTIVE").upper() != "ACTIVE":
            continue
        edge_id = row.get("edge_id")
        relations.append(
            {
                "edge_id": int(edge_id) if edge_id is not None else None,
                "relation_id": str(edge_id) if edge_id is not None else "",
                "source_object_id": source_id,
                "target_object_id": target_id,
                "left_obj_id": source_id,
                "right_obj_id": target_id,
                "join_keys": _parse_join_keys_payload(row.get("join_keys")),
                "cardinality": str(row.get("cardinality") or "1:N"),
                "relation_label": str(row.get("relation_label") or ""),
                "time_align_mode": str(row.get("time_align_mode") or "NONE"),
                "route_priority": str(row.get("route_priority") or "NORMAL"),
                "join_type": str(row.get("join_type") or "INNER"),
                "description": str(row.get("description") or ""),
            }
        )
    return relations


def _build_snapshot_objects(
    object_rows: list[Any],
    mapping_rows: list[dict[str, Any]],
    pool_rows: list[dict[str, Any]],
    relations: list[dict[str, Any]],
    rls_columns_by_policy: dict[str, str],
) -> list[dict[str, Any]]:
    """构建对象元信息：主键/关联键/时间水位列/RLS 列与语义字段映射。"""
    pool_by_id = {str(row["pool_id"]): dict(row) for row in pool_rows}
    mappings_by_obj: dict[str, list[dict[str, Any]]] = {}
    for row in mapping_rows:
        obj_id = str(row.get("obj_id") or "")
        if not obj_id:
            continue
        pool_id = str(row.get("pool_id") or "")
        pool = pool_by_id.get(pool_id, {})
        field_name = str(row.get("field_name") or "").strip()
        mapping = {
            "obj_id": obj_id,
            "field_name": field_name,
            "pool_id": pool_id,
            "pool_name": str(pool.get("pool_name") or ""),
            "data_type": str(pool.get("data_type") or "STRING"),
            "is_time_axis": bool(pool.get("is_time_axis")),
            "is_primary": bool(row.get("is_primary")),
        }
        bucket = mappings_by_obj.setdefault(obj_id, [])
        if all(
            (item["field_name"], item["pool_id"]) != (field_name, pool_id)
            for item in bucket
        ):
            bucket.append(mapping)

    join_fields_by_obj: dict[str, list[str]] = {}
    for relation in relations:
        source_id = str(relation["source_object_id"])
        target_id = str(relation["target_object_id"])
        for key_pair in relation.get("join_keys") or []:
            left_field = str(key_pair.get("left_field") or "").strip()
            right_field = str(key_pair.get("right_field") or "").strip()
            if left_field:
                bucket = join_fields_by_obj.setdefault(source_id, [])
                if left_field not in bucket:
                    bucket.append(left_field)
            if right_field:
                bucket = join_fields_by_obj.setdefault(target_id, [])
                if right_field not in bucket:
                    bucket.append(right_field)

    time_field_re = re.compile(r"(^|_)(date|dt|time|day|ts)$", re.IGNORECASE)
    objects: list[dict[str, Any]] = []
    for raw in sorted(object_rows, key=lambda row: str(row.get("obj_id") or "")):
        row = dict(raw)
        obj_id = str(row.get("obj_id") or "")
        if not obj_id or str(row.get("status") or "ACTIVE").upper() != "ACTIVE":
            continue
        field_mappings = sorted(
            mappings_by_obj.get(obj_id, []),
            key=lambda item: (
                not item["is_primary"],
                not item["is_time_axis"],
                item["field_name"],
                item["pool_id"],
            ),
        )
        time_columns: list[str] = []
        for mapping in field_mappings:
            field_name = mapping["field_name"]
            if not field_name:
                continue
            if mapping["is_time_axis"] or time_field_re.search(field_name):
                if field_name not in time_columns:
                    time_columns.append(field_name)
        join_key_columns = list(join_fields_by_obj.get(obj_id, []))
        primary_key_columns = [
            field for field in join_key_columns if field not in time_columns
        ]
        if not primary_key_columns:
            primary_key_columns = [
                mapping["field_name"]
                for mapping in field_mappings
                if mapping["is_primary"]
                and mapping["field_name"]
                and mapping["field_name"] not in time_columns
            ]
        if not primary_key_columns:
            primary_key_columns = list(join_key_columns)
        rls_columns: list[str] = []
        policy_key = str(row.get("rls_policy_key") or "").strip()
        rls_column = rls_columns_by_policy.get(policy_key, "")
        if rls_column:
            rls_columns.append(rls_column)
        obj_name = str(row.get("obj_name") or obj_id)
        pool_ids: list[str] = []
        for mapping in field_mappings:
            if mapping["pool_id"] and mapping["pool_id"] not in pool_ids:
                pool_ids.append(mapping["pool_id"])
        objects.append(
            {
                "object_id": obj_id,
                "obj_id": obj_id,
                "object_name": obj_name,
                "obj_name": obj_name,
                "obj_desc": str(row.get("obj_desc") or ""),
                "table_name": str(row.get("table_name") or ""),
                "grain": str(row.get("grain") or ""),
                "status": str(row.get("status") or "ACTIVE"),
                "health_status": str(row.get("health_status") or "HEALTHY"),
                "domain_id": str(row.get("domain_id") or ""),
                "datasource_id": str(row.get("datasource_id") or ""),
                "latest_biz_date": _to_iso(row.get("latest_biz_date")),
                "rls_policy_key": row.get("rls_policy_key"),
                "primary_key_columns": primary_key_columns,
                "primary_keys": primary_key_columns,
                "pk_columns": primary_key_columns,
                "primary_key": primary_key_columns[0] if primary_key_columns else "",
                "join_key_columns": join_key_columns,
                "key_columns": join_key_columns,
                "time_columns": time_columns,
                "watermark_columns": time_columns,
                "time_column": time_columns[0] if time_columns else "",
                "rls_columns": rls_columns,
                "rls_column": rls_columns[0] if rls_columns else "",
                "field_mappings": field_mappings,
                "pool_ids": pool_ids,
            }
        )
    return objects


def _build_rag_snapshot_config(
    active_version_row: Any,
) -> tuple[str, str | None, dict[str, Any]]:
    """构建当前活跃 ES 别名与最近活跃版本权重配置。"""
    settings = get_settings()
    alias = str(getattr(settings, "RAG_ACTIVE_ALIAS", "") or "coke_semantic_active")
    version_row = dict(active_version_row) if active_version_row is not None else {}
    active_index_name = (
        str(version_row.get("es_index_name") or "") or None
        if version_row
        else None
    )
    bm25_weight = version_row.get("bm25_weight")
    vector_weight = version_row.get("vector_weight")
    rrf_k = version_row.get("rrf_k")
    embedding_dim = version_row.get("embedding_dim")
    rag_config = {
        "active_es_alias": alias,
        "active_version_id": (
            str(version_row.get("version_id")) if version_row.get("version_id") else None
        ),
        "active_es_index_name": active_index_name,
        "embedding_model": (
            str(version_row.get("embedding_model"))
            if version_row.get("embedding_model")
            else None
        ),
        "embedding_dim": int(
            embedding_dim
            if embedding_dim is not None
            else getattr(settings, "RAG_EMBEDDING_DIM", 512)
            or 512
        ),
        "bm25_weight": float(bm25_weight if bm25_weight is not None else 0.4),
        "vector_weight": float(vector_weight if vector_weight is not None else 0.6),
        "value_weight": 1.0,
        "rrf_k": int(rrf_k if rrf_k is not None else 60),
    }
    return alias, active_index_name, rag_config


def get_full_snapshot() -> dict[str, Any]:
    """返回全量元数据快照：语义字段、关系图、对象元信息、实体与 RAG 活跃别名配置。"""
    conn = get_meta_conn()
    try:
        domain_rows = conn.execute(
            "SELECT * FROM meta_domain WHERE status = 'ACTIVE' ORDER BY domain_id"
        ).fetchall()
        pool_rows = conn.execute(
            "SELECT * FROM meta_field_pool WHERE status = 'ACTIVE' ORDER BY pool_id"
        ).fetchall()
        shot_rows = conn.execute(
            "SELECT * FROM meta_few_shot WHERE status = 'ACTIVE' ORDER BY shot_id"
        ).fetchall()
        entity_rows = conn.execute(
            "SELECT * FROM meta_entity_config WHERE status = 'ACTIVE' ORDER BY entity_index_key"
        ).fetchall()
        object_rows = conn.execute("SELECT * FROM meta_data_object ORDER BY obj_id").fetchall()
        mapping_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT mapping_id, pool_id, obj_id, field_name, is_primary "
                "FROM meta_pool_mapping ORDER BY obj_id, is_primary DESC, field_name"
            ).fetchall()
        ]
        rls_rule_rows = conn.execute(
            "SELECT policy_key, filter_expr FROM meta_rls_rule WHERE is_active = TRUE"
        ).fetchall()
        relation_raw_rows = _snapshot_relation_rows(conn)
        try:
            route_rows = conn.execute(
                "SELECT * FROM ai_model_route ORDER BY route_id"
            ).fetchall()
        except Exception:  # noqa: BLE001 - 兼容尚未执行 phase3b_2 迁移的元数据库
            route_rows = []
        try:
            active_version_row = conn.execute(
                "SELECT * FROM rag_index_version "
                "WHERE is_active = TRUE ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        except Exception:  # noqa: BLE001 - 兼容尚未执行 phase6b 迁移的元数据库
            active_version_row = None
        try:
            asset_entity_rows = conn.execute(
                "SELECT * FROM meta_entity ORDER BY entity_id"
            ).fetchall()
            asset_binding_rows = conn.execute(
                "SELECT * FROM meta_entity_object_binding "
                "ORDER BY entity_id, datasource_id, binding_id"
            ).fetchall()
            asset_relation_rows = conn.execute(
                "SELECT * FROM meta_entity_relation "
                "ORDER BY source_entity_id, target_entity_id, relation_id"
            ).fetchall()
            dictionary_rows = conn.execute(
                "SELECT * FROM meta_dictionary ORDER BY dict_id"
            ).fetchall()
            dictionary_item_rows = conn.execute(
                "SELECT * FROM meta_dictionary_item ORDER BY dict_id, item_id"
            ).fetchall()
            dict_override_rows = conn.execute(
                "SELECT * FROM meta_dict_physical_override ORDER BY override_id"
            ).fetchall()
            master_source_rows = conn.execute(
                "SELECT * FROM meta_master_value_source ORDER BY source_id"
            ).fetchall()
            master_alias_rows = conn.execute(
                "SELECT * FROM meta_master_alias ORDER BY entity_id, alias_id"
            ).fetchall()
            field_group_rows = conn.execute(
                "SELECT * FROM meta_field_group ORDER BY entity_id, sort_order, group_id"
            ).fetchall()
            business_rule_rows = conn.execute(
                "SELECT * FROM meta_business_rule ORDER BY rule_type, rule_id"
            ).fetchall()
        except Exception:  # noqa: BLE001 - 兼容尚未执行 phase7a/phase10a 迁移的元数据库
            asset_entity_rows = []
            asset_binding_rows = []
            asset_relation_rows = []
            dictionary_rows = []
            dictionary_item_rows = []
            dict_override_rows = []
            master_source_rows = []
            master_alias_rows = []
            field_group_rows = []
            business_rule_rows = []
    finally:
        conn.close()

    objects_by_id = {str(row["obj_id"]): dict(row) for row in object_rows}
    relations = _build_snapshot_relations(relation_raw_rows, objects_by_id)
    rls_columns_by_policy: dict[str, str] = {}
    for rule in rls_rule_rows:
        expr = str(rule.get("filter_expr") or "").strip()
        match = re.match(r"([A-Za-z_][A-Za-z0-9_]*)", expr)
        if match:
            rls_columns_by_policy[str(rule.get("policy_key") or "")] = match.group(1)

    domains = [_row_to_domain(row) for row in domain_rows]
    pool_dict_rows = [dict(row) for row in pool_rows]
    object_dict_rows = [dict(row) for row in object_rows]
    available_pool_ids, broken_pools = _evaluate_pool_health(
        pool_dict_rows, object_dict_rows, mapping_rows
    )
    available_set = set(available_pool_ids)
    pools = [
        _snapshot_pool_entry(row)
        for row in pool_dict_rows
        if str(row["pool_id"]) in available_set
    ]

    objects_meta = _build_snapshot_objects(
        object_dict_rows,
        mapping_rows,
        pool_dict_rows,
        relations,
        rls_columns_by_policy,
    )
    healthy_object_ids = {
        obj_id
        for obj_id, obj in objects_by_id.items()
        if str(obj.get("status") or "ACTIVE").upper() == "ACTIVE"
        and str(obj.get("health_status") or "HEALTHY").upper() != "BROKEN"
    }
    obj_names_by_id = {
        obj_id: str(obj.get("obj_name") or obj_id)
        for obj_id, obj in objects_by_id.items()
    }
    mapping_details_by_pool: dict[str, list[dict[str, Any]]] = {}
    object_ids_by_pool: dict[str, list[str]] = {}
    for row in mapping_rows:
        pool_id = str(row.get("pool_id") or "")
        obj_id = str(row.get("obj_id") or "")
        if not pool_id or obj_id not in healthy_object_ids:
            continue
        bucket = object_ids_by_pool.setdefault(pool_id, [])
        if obj_id not in bucket:
            bucket.append(obj_id)
        mapping_details_by_pool.setdefault(pool_id, []).append(
            {
                "obj_id": obj_id,
                "field_name": str(row.get("field_name") or ""),
                "is_primary": bool(row.get("is_primary")),
            }
        )
    for pool in pools:
        pool_id = str(pool.get("pool_id") or "")
        object_ids = list(object_ids_by_pool.get(pool_id, []))
        owner_object_id = str(pool.get("owner_object_id") or "").strip()
        if (
            str(pool.get("scope_type") or "SHARED_POOL").upper() == "LOCAL_FIELD"
            and owner_object_id in healthy_object_ids
            and owner_object_id not in object_ids
        ):
            object_ids.insert(0, owner_object_id)
        pool["object_ids"] = object_ids
        pool["object_names"] = [obj_names_by_id.get(obj_id, obj_id) for obj_id in object_ids]
        pool["mappings"] = mapping_details_by_pool.get(pool_id, [])

    few_shots = [
        {
            "shot_id": shot["shot_id"],
            "domain_id": shot["domain_id"],
            "question": shot["question"],
            "dsl_json": shot["dsl_json"],
            "note": shot["note"],
            "status": shot["status"],
        }
        for shot in (_row_to_few_shot(row) for row in shot_rows)
    ]
    objects = objects_by_id
    old_entities: list[dict[str, Any]] = []
    for row in entity_rows:
        config = _row_to_entity_config(row)
        source_object = objects.get(config["source_object_id"])
        records = _extract_entity_records(config, source_object)
        old_entities.append(
            {
                "entity_index_key": config["entity_index_key"],
                "display_name": config.get("display_name") or "",
                "domain_id": config.get("domain_id") or "",
                "source_object_id": config.get("source_object_id") or "",
                "target_code_pool_id": config.get("target_code_pool_id") or "",
                "records": records,
            }
        )

    # Phase 7A 资产本体：绑定 / 关系 / 字典 / 主数据配置快照
    bindings_by_entity: dict[str, list[dict[str, Any]]] = {}
    for row in asset_binding_rows:
        grain_raw = row.get("grain_cols_json")
        if isinstance(grain_raw, str):
            try:
                grain_raw = json.loads(grain_raw)
            except json.JSONDecodeError:
                grain_raw = []
        if not isinstance(grain_raw, list):
            grain_raw = []
        entity_key = str(row["entity_id"])
        bindings_by_entity.setdefault(entity_key, []).append(
            {
                "binding_id": int(row["binding_id"]),
                "entity_id": entity_key,
                "object_id": str(row["object_id"]),
                "datasource_id": str(row.get("datasource_id") or ""),
                "binding_role": str(row.get("binding_role") or ""),
                "business_key_col": str(row.get("business_key_col") or ""),
                "grain_cols": [str(item) for item in grain_raw],
            }
        )

    entity_relations: list[dict[str, Any]] = []
    for row in asset_relation_rows:
        raw_keys = row.get("join_keys_json")
        if isinstance(raw_keys, str):
            try:
                raw_keys = json.loads(raw_keys)
            except json.JSONDecodeError:
                raw_keys = []
        if not isinstance(raw_keys, list):
            raw_keys = []
        join_keys = [dict(item) for item in raw_keys if isinstance(item, dict)]
        raw_override = row.get("physical_override_json")
        if isinstance(raw_override, str):
            try:
                raw_override = json.loads(raw_override)
            except json.JSONDecodeError:
                raw_override = {}
        entity_relations.append(
            {
                "relation_id": str(row["relation_id"]),
                "source_entity_id": str(row["source_entity_id"]),
                "target_entity_id": str(row["target_entity_id"]),
                "cardinality": str(row.get("cardinality") or "1:1"),
                "join_type": str(row.get("join_type") or "LEFT"),
                "relation_label": str(row.get("relation_label") or ""),
                "trigger_keywords": [
                    str(item) for item in (row.get("trigger_keywords") or [])
                ],
                "join_keys": join_keys,
                "join_keys_json": join_keys,
                "physical_override_json": (
                    raw_override if isinstance(raw_override, dict) else {}
                ),
                "time_align_mode": str(row.get("time_align_mode") or "NONE"),
                "is_active": bool(row.get("is_active", True)),
                "updated_at": _to_iso(row.get("updated_at")),
            }
        )

    overrides_by_item: dict[int, list[dict[str, Any]]] = {}
    for row in dict_override_rows:
        overrides_by_item.setdefault(int(row["item_id"]), []).append(
            {
                "override_id": int(row["override_id"]),
                "item_id": int(row["item_id"]),
                "datasource_id": str(row["datasource_id"]),
                "object_id": row.get("object_id"),
                "physical_value": str(row["physical_value"]),
            }
        )
    items_by_dict: dict[str, list[dict[str, Any]]] = {}
    for row in dictionary_item_rows:
        item_id = int(row["item_id"])
        items_by_dict.setdefault(str(row["dict_id"]), []).append(
            {
                "item_id": item_id,
                "dict_id": str(row["dict_id"]),
                "logical_code": str(row["logical_code"]),
                "display_label": str(row["display_label"]),
                "synonyms": [str(item) for item in (row.get("synonyms") or [])],
                "default_physical_value": str(row["default_physical_value"]),
                "overrides": overrides_by_item.get(item_id, []),
            }
        )
    dictionaries: list[dict[str, Any]] = [
        {
            "dict_id": str(row["dict_id"]),
            "dict_name": str(row.get("dict_name") or ""),
            "description": str(row.get("description") or ""),
            "items": items_by_dict.get(str(row["dict_id"]), []),
        }
        for row in dictionary_rows
    ]
    master_value_sources: list[dict[str, Any]] = [
        {
            "source_id": str(row["source_id"]),
            "entity_id": str(row["entity_id"]),
            "object_id": str(row["object_id"]),
            "value_col": str(row["value_col"]),
            "role_pool_ids": [
                str(item) for item in (row.get("role_pool_ids") or [])
            ],
            "last_synced_at": _to_iso(row.get("last_synced_at")),
        }
        for row in master_source_rows
    ]
    master_aliases: list[dict[str, Any]] = [
        {
            "alias_id": int(row["alias_id"]),
            "entity_id": str(row["entity_id"]),
            "alias_text": str(row["alias_text"]),
            "canonical_value": str(row["canonical_value"]),
        }
        for row in master_alias_rows
    ]

    # Phase 10A：实体字段分组（业务主题面，不参与 JOIN 拓扑）与业务口径规则
    field_groups: list[dict[str, Any]] = [
        {
            "group_id": str(row["group_id"]),
            "entity_id": str(row["entity_id"]),
            "group_name": str(row.get("group_name") or ""),
            "trigger_keywords": [
                str(item) for item in (row.get("trigger_keywords") or [])
            ],
            "sort_order": int(row.get("sort_order") or 0),
            "description": str(row.get("description") or ""),
            "updated_at": _to_iso(row.get("updated_at")),
        }
        for row in field_group_rows
    ]
    business_rules: list[dict[str, Any]] = []
    for row in business_rule_rows:
        raw_expr = row.get("filter_expr_json")
        if isinstance(raw_expr, str):
            try:
                raw_expr = json.loads(raw_expr)
            except json.JSONDecodeError:
                raw_expr = {}
        business_rules.append(
            {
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
                "updated_at": _to_iso(row.get("updated_at")),
            }
        )

    # 将 Phase 7A 业务实体并入 entities：
    # 与旧 meta_entity_config 指向同一源对象的条目合并，保留 entity_index_key / records
    # 兼容既有 cokeai 实体索引与存量测试；其余业务实体以空 entity_index_key 附加。
    entities: list[dict[str, Any]] = [dict(item) for item in old_entities]
    used_config_indices: set[int] = set()
    for row in asset_entity_rows:
        entity_id = str(row["entity_id"])
        entity_name = str(row.get("entity_name") or "")
        bindings = bindings_by_entity.get(entity_id, [])
        bound_object_ids = {item["object_id"] for item in bindings}
        business_fields: dict[str, Any] = {
            "entity_id": entity_id,
            "entity_name": entity_name,
            "entity_type": str(row.get("entity_type") or "MASTER"),
            "business_key_name": str(row.get("business_key_name") or ""),
            "business_key_type": str(row.get("business_key_type") or "STRING"),
            "display_field_name": row.get("display_field_name"),
            "domain_id": row.get("domain_id"),
            "description": str(row.get("description") or ""),
            "is_active": bool(row.get("is_active", True)),
            "bindings": bindings,
        }
        match_index = next(
            (
                idx
                for idx, entry in enumerate(old_entities)
                if idx not in used_config_indices
                and str(entry.get("source_object_id") or "") in bound_object_ids
            ),
            None,
        )
        if match_index is not None:
            used_config_indices.add(match_index)
            merged = dict(entities[match_index])
            merged.update(business_fields)
            entities[match_index] = merged
        else:
            entry = dict(business_fields)
            entry["entity_index_key"] = ""
            entry["display_name"] = entity_name
            entry["records"] = []
            entities.append(entry)
    for entry in entities:
        entry.setdefault("entity_id", "")
    model_routes = [
        {
            "route_id": str(row["route_id"]),
            "display_name": str(row.get("display_name") or ""),
            "adapter_model_name": str(row.get("adapter_model_name") or ""),
            "prompt_mode": str(row.get("prompt_mode") or "FULL"),
            "traffic_weight": int(row.get("traffic_weight") or 0),
            "domain_pinning": [
                str(item) for item in (row.get("domain_pinning") or [])
            ],
            "is_fallback": bool(row.get("is_fallback")),
            "is_enabled": bool(row.get("is_enabled")),
            "description": str(row.get("description") or ""),
            "engine_mode": str(row.get("engine_mode") or "DSL"),
            "sc_votes": int(row.get("sc_votes") or 1),
            "summary_model_version": (
                str(row.get("summary_model_version")).strip()
                if row.get("summary_model_version")
                else None
            ),
            "summary_enabled": bool(row.get("summary_enabled", True)),
        }
        for row in route_rows
    ]
    active_es_alias, active_es_index_name, rag_config = _build_rag_snapshot_config(
        active_version_row
    )
    return {
        "domains": domains,
        "pools": pools,
        "fields": pools,
        "broken_pools": broken_pools,
        "few_shots": few_shots,
        "entities": entities,
        "entity_relations": entity_relations,
        "dictionaries": dictionaries,
        "master_value_sources": master_value_sources,
        "master_aliases": master_aliases,
        "field_groups": field_groups,
        "business_rules": business_rules,
        "model_routes": model_routes,
        "relations": relations,
        "objects": objects_meta,
        "active_es_alias": active_es_alias,
        "active_es_index_name": active_es_index_name,
        "rag_config": rag_config,
    }


def _parse_json_or_none(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


# ---------------------------------------------------------------------------
# Phase 2B：多数据源管理（凭证 Fernet 加密落库，GET 恒掩码）
# ---------------------------------------------------------------------------


def _parse_extra_params_dict(value: Any) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise MetaValidationError("extra_params_json 必须为合法 JSON 对象") from exc
        if not isinstance(parsed, dict):
            raise MetaValidationError("extra_params_json 必须为 JSON 对象")
        return parsed
    raise MetaValidationError("extra_params_json 必须为 JSON 对象")


def _row_to_datasource(row: Any) -> dict[str, Any]:
    """数据源输出模型：任何 GET 响应密码恒掩码为 ******，绝不返回明文/密文。"""
    extra = row.get("extra_params_json")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except json.JSONDecodeError:
            extra = {}
    return {
        "ds_id": row["ds_id"],
        "ds_name": row["ds_name"],
        "dialect": str(row.get("dialect") or "postgres"),
        "host": row["host"],
        "port": int(row["port"]),
        "database_name": row["database_name"],
        "username": row["username"],
        "password": "******",
        "extra_params_json": extra if isinstance(extra, dict) else {},
        "is_default": bool(row.get("is_default")),
        "status": str(row.get("status") or "ACTIVE"),
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def list_datasources() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_datasource ORDER BY is_default DESC, ds_id"
        ).fetchall()
        return [_row_to_datasource(row) for row in rows]
    finally:
        conn.close()


def get_datasource(ds_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_datasource WHERE ds_id = %s", (ds_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise MetaNotFoundError(f"数据源不存在：{ds_id}")
    return _row_to_datasource(row)


def create_datasource(payload: Any) -> dict[str, Any]:
    from app.db.ds_manager import UnsupportedDialectError, normalize_dialect

    data = _as_dict(payload)
    ds_id = str(data.get("ds_id") or "").strip()
    ds_name = str(data.get("ds_name") or "").strip()
    host = str(data.get("host") or "").strip()
    database_name = str(data.get("database_name") or "").strip()
    username = str(data.get("username") or "").strip()
    if not ds_id:
        raise MetaValidationError("ds_id 不能为空")
    if not ds_name:
        raise MetaValidationError("ds_name 不能为空")
    if not host:
        raise MetaValidationError("host 不能为空")
    if not database_name:
        raise MetaValidationError("database_name 不能为空")
    if not username:
        raise MetaValidationError("username 不能为空")
    try:
        dialect = normalize_dialect(data.get("dialect") or "postgres")
    except UnsupportedDialectError as exc:
        raise MetaValidationError(str(exc)) from exc
    port_raw = data.get("port")
    port = int(port_raw) if port_raw not in (None, "") else _DEFAULT_DATASOURCE_PORTS[dialect]
    if not (1 <= port <= 65535):
        raise MetaValidationError("port 必须在 1~65535 之间")
    extra_params = _parse_extra_params_dict(data.get("extra_params_json"))
    raw_password = data.get("password")
    if raw_password is None:
        raw_password = ""
    try:
        encrypted_password = encrypt_secret(str(raw_password))
    except CryptoError as exc:
        raise MetaValidationError(f"数据源凭证加密失败：{exc}") from exc
    is_default = bool(data.get("is_default"))
    status = str(data.get("status") or "ACTIVE").strip().upper() or "ACTIVE"

    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_datasource WHERE ds_id = %s", (ds_id,)
        ).fetchone()
        if exists:
            raise MetaValidationError(f"数据源已存在：{ds_id}")
        if is_default:
            conn.execute(
                "UPDATE meta_datasource SET is_default = FALSE WHERE ds_id <> %s",
                (ds_id,),
            )
        row = conn.execute(
            "INSERT INTO meta_datasource "
            "(ds_id, ds_name, dialect, host, port, database_name, username, "
            " encrypted_password, extra_params_json, is_default, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                ds_id,
                ds_name,
                dialect,
                host,
                port,
                database_name,
                username,
                encrypted_password,
                Jsonb(extra_params),
                is_default,
                status,
            ),
        ).fetchone()
        conn.commit()
        return _row_to_datasource(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"数据源保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_datasource(ds_id: str, payload: Any) -> dict[str, Any]:
    from app.db import ds_manager
    from app.db.ds_manager import UnsupportedDialectError, normalize_dialect

    data = _as_dict(payload, exclude_unset=True)
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_datasource WHERE ds_id = %s", (ds_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"数据源不存在：{ds_id}")

        updates: dict[str, Any] = {}
        for key in ("ds_name", "host", "database_name", "username"):
            if key not in data:
                continue
            value = data[key]
            if value is None or not str(value).strip():
                raise MetaValidationError(f"{key} 不能为空")
            updates[key] = str(value).strip()
        if "dialect" in data:
            try:
                updates["dialect"] = normalize_dialect(data["dialect"])
            except UnsupportedDialectError as exc:
                raise MetaValidationError(str(exc)) from exc
        if "port" in data:
            if data["port"] is None:
                raise MetaValidationError("port 不能为空")
            port = int(data["port"])
            if not (1 <= port <= 65535):
                raise MetaValidationError("port 必须在 1~65535 之间")
            updates["port"] = port
        if "extra_params_json" in data:
            updates["extra_params_json"] = Jsonb(
                _parse_extra_params_dict(data["extra_params_json"])
            )
        if "is_default" in data:
            updates["is_default"] = bool(data["is_default"])
        if "status" in data:
            updates["status"] = str(data["status"] or "ACTIVE").strip().upper() or "ACTIVE"
        if "password" in data and data["password"] not in (None, "******"):
            try:
                updates["encrypted_password"] = encrypt_secret(str(data["password"]))
            except CryptoError as exc:
                raise MetaValidationError(f"数据源凭证加密失败：{exc}") from exc

        if not updates:
            return _row_to_datasource(existing)
        if updates.get("is_default"):
            conn.execute(
                "UPDATE meta_datasource SET is_default = FALSE WHERE ds_id <> %s",
                (ds_id,),
            )
        set_clause = ", ".join(f"{column} = %s" for column in updates)
        params = list(updates.values()) + [ds_id]
        row = conn.execute(
            f"UPDATE meta_datasource SET {set_clause}, updated_at = now() "
            "WHERE ds_id = %s RETURNING *",
            params,
        ).fetchone()
        conn.commit()
        connection_fields = {
            "dialect",
            "host",
            "port",
            "database_name",
            "username",
            "encrypted_password",
            "extra_params_json",
        }
        if connection_fields & set(updates.keys()):
            ds_manager.invalidate_ds_pool(ds_id)
        return _row_to_datasource(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"数据源更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_datasource(ds_id: str) -> None:
    from app.db import ds_manager

    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_datasource WHERE ds_id = %s", (ds_id,)
        ).fetchone()
        if existing is None:
            raise MetaNotFoundError(f"数据源不存在：{ds_id}")
        if ds_id == "ds_default_pg" or bool(existing.get("is_default")):
            raise MetaValidationError("默认数据源不允许删除")
        referenced = conn.execute(
            "SELECT COUNT(*) AS cnt FROM meta_data_object WHERE datasource_id = %s",
            (ds_id,),
        ).fetchone()["cnt"]
        if referenced:
            raise MetaValidationError(
                f"数据源仍被 {referenced} 个数据对象引用，无法删除：{ds_id}"
            )
        conn.execute("DELETE FROM meta_datasource WHERE ds_id = %s", (ds_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    ds_manager.invalidate_ds_pool(ds_id)


def test_datasource_connection(ds_id: str) -> dict[str, Any]:
    from app.db import ds_manager

    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_datasource WHERE ds_id = %s", (ds_id,)
        ).fetchone()
    finally:
        conn.close()
    if exists is None:
        raise MetaNotFoundError(f"数据源不存在：{ds_id}")
    result = ds_manager.test_connection(ds_id)
    return dict(result)


# ---------------------------------------------------------------------------
# Phase 2B：通用 RLS 规则 CRUD
# ---------------------------------------------------------------------------


def _row_to_rls_rule(row: Any) -> dict[str, Any]:
    return {
        "rule_id": int(row["rule_id"]),
        "policy_key": row["policy_key"],
        "policy_name": row["policy_name"],
        "rule_name": str(row.get("rule_name") or row.get("policy_name") or ""),
        "filter_expr": row["filter_expr"],
        "description": str(row.get("description") or ""),
        "value_type": str(row.get("value_type") or "STRING"),
        "allow_bypass_roles": [
            str(item) for item in (row.get("allow_bypass_roles") or [])
        ],
        "user_attr_key": row.get("user_attr_key"),
        "status": str(row.get("status") or "ACTIVE"),
        "is_active": bool(row.get("is_active")),
        "created_at": _to_iso(row.get("created_at")),
    }


def _find_rls_rule_row(conn: Any, rule_key: str | int) -> Any:
    key = str(rule_key).strip()
    row = None
    if key.isdigit():
        row = conn.execute(
            "SELECT * FROM meta_rls_rule WHERE rule_id = %s", (int(key),)
        ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM meta_rls_rule WHERE policy_key = %s", (key,)
        ).fetchone()
    return row


def _normalize_role_list_input(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [part for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        raise MetaValidationError(f"{field_name} 必须为字符串数组")
    normalized: list[str] = []
    for item in items:
        text = str(item).strip()
        if text:
            normalized.append(text.upper())
    return normalized


def list_rls_rules() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_rls_rule ORDER BY rule_id"
        ).fetchall()
        return [_row_to_rls_rule(row) for row in rows]
    finally:
        conn.close()


def get_rls_rule(rule_key: str | int) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = _find_rls_rule_row(conn, rule_key)
    finally:
        conn.close()
    if row is None:
        raise MetaNotFoundError(f"RLS 规则不存在：{rule_key}")
    return _row_to_rls_rule(row)


def create_rls_rule(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    policy_key = str(data.get("policy_key") or "").strip()
    if not policy_key:
        raise MetaValidationError("policy_key 不能为空")
    rule_name = str(data.get("rule_name") or data.get("policy_name") or policy_key).strip()
    policy_name = str(data.get("policy_name") or rule_name).strip()
    filter_expr = str(data.get("filter_expr") or "").strip()
    if not filter_expr:
        raise MetaValidationError("filter_expr 不能为空")
    value_type = str(data.get("value_type") or "STRING").strip().upper()
    if value_type not in _ALLOWED_RLS_VALUE_TYPES:
        raise MetaValidationError("value_type 只能是 STRING 或 NUMBER")
    bypass_raw = data.get("allow_bypass_roles")
    if bypass_raw is None:
        allow_bypass_roles = ["ADMIN"]
    else:
        allow_bypass_roles = _normalize_role_list_input(
            bypass_raw, "allow_bypass_roles"
        )
    user_attr_key = str(data.get("user_attr_key") or "").strip() or None
    status = str(data.get("status") or "ACTIVE").strip().upper() or "ACTIVE"
    is_active = bool(data.get("is_active", True))
    description = str(data.get("description") or "")

    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_rls_rule WHERE policy_key = %s", (policy_key,)
        ).fetchone()
        if exists:
            raise MetaValidationError(f"RLS 规则已存在：{policy_key}")
        row = conn.execute(
            "INSERT INTO meta_rls_rule "
            "(policy_key, policy_name, rule_name, filter_expr, description, "
            " value_type, allow_bypass_roles, user_attr_key, status, is_active) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                policy_key,
                policy_name,
                rule_name,
                filter_expr,
                description,
                value_type,
                allow_bypass_roles,
                user_attr_key,
                status,
                is_active,
            ),
        ).fetchone()
        conn.commit()
        return _row_to_rls_rule(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"RLS 规则保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_rls_rule(rule_key: str | int, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    conn = get_meta_conn()
    try:
        existing = _find_rls_rule_row(conn, rule_key)
        if existing is None:
            raise MetaNotFoundError(f"RLS 规则不存在：{rule_key}")
        updates: dict[str, Any] = {}
        if "policy_key" in data:
            new_key = str(data["policy_key"] or "").strip()
            if not new_key:
                raise MetaValidationError("policy_key 不能为空")
            updates["policy_key"] = new_key
        if "policy_name" in data:
            value = str(data["policy_name"] or "").strip()
            if not value:
                raise MetaValidationError("policy_name 不能为空")
            updates["policy_name"] = value
        if "rule_name" in data:
            value = str(data["rule_name"] or "").strip()
            updates["rule_name"] = value or (updates.get("policy_name") or existing["policy_name"])
        if "filter_expr" in data:
            value = str(data["filter_expr"] or "").strip()
            if not value:
                raise MetaValidationError("filter_expr 不能为空")
            updates["filter_expr"] = value
        if "description" in data:
            updates["description"] = str(data["description"] or "")
        if "value_type" in data:
            value_type = str(data["value_type"] or "").strip().upper()
            if value_type not in _ALLOWED_RLS_VALUE_TYPES:
                raise MetaValidationError("value_type 只能是 STRING 或 NUMBER")
            updates["value_type"] = value_type
        if "allow_bypass_roles" in data:
            updates["allow_bypass_roles"] = _normalize_role_list_input(
                data["allow_bypass_roles"], "allow_bypass_roles"
            )
        if "user_attr_key" in data:
            updates["user_attr_key"] = (
                str(data["user_attr_key"] or "").strip() or None
            )
        if "status" in data:
            updates["status"] = str(data["status"] or "ACTIVE").strip().upper() or "ACTIVE"
        if "is_active" in data:
            updates["is_active"] = bool(data["is_active"])

        if not updates:
            return _row_to_rls_rule(existing)
        set_clause = ", ".join(f"{column} = %s" for column in updates)
        params = list(updates.values()) + [int(existing["rule_id"])]
        row = conn.execute(
            f"UPDATE meta_rls_rule SET {set_clause} WHERE rule_id = %s RETURNING *",
            params,
        ).fetchone()
        conn.commit()
        return _row_to_rls_rule(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MetaValidationError(f"RLS 规则更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_rls_rule(rule_key: str | int) -> None:
    conn = get_meta_conn()
    try:
        existing = _find_rls_rule_row(conn, rule_key)
        if existing is None:
            raise MetaNotFoundError(f"RLS 规则不存在：{rule_key}")
        conn.execute(
            "DELETE FROM meta_rls_rule WHERE rule_id = %s", (int(existing["rule_id"]),)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 元数据写操作统一清空热点查询缓存（覆盖 API 与服务层直接调用）
# ---------------------------------------------------------------------------

_MUTATION_FUNCTION_NAMES = (
    "create_pool",
    "update_pool",
    "delete_pool",
    "create_object",
    "update_object",
    "delete_object",
    "create_mapping",
    "delete_mapping",
    "batch_create_pools",
    "import_semantic_fields",
    "create_edge",
    "update_edge",
    "delete_edge",
    "create_domain",
    "update_domain",
    "delete_domain",
    "create_few_shot",
    "update_few_shot",
    "delete_few_shot",
    "create_entity_config",
    "update_entity_config",
    "delete_entity_config",
    "create_datasource",
    "update_datasource",
    "delete_datasource",
    "create_rls_rule",
    "update_rls_rule",
    "delete_rls_rule",
)


def _clear_query_cache_after_mutation(func: Any) -> Any:
    """包装元数据写操作：成功后清空 Redis 查询结果缓存。"""
    from functools import wraps

    @wraps(func)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        result = func(*args, **kwargs)
        try:
            from app.db import redis_client

            redis_client.clear_result_cache()
        except Exception:  # noqa: BLE001 - 缓存清理失败不阻断元数据写入
            logger.warning("元数据变更后清空查询缓存失败", exc_info=True)
        return result

    return _wrapped


for _function_name in _MUTATION_FUNCTION_NAMES:
    _function = globals().get(_function_name)
    if callable(_function):
        globals()[_function_name] = _clear_query_cache_after_mutation(_function)


# ---------------------------------------------------------------------------
# Phase 3B-1：影响血缘图谱的元数据写操作后自动触发全量血缘刷新
# ---------------------------------------------------------------------------

_LINEAGE_MUTATION_FUNCTION_NAMES = (
    "create_pool",
    "update_pool",
    "delete_pool",
    "create_object",
    "update_object",
    "delete_object",
    "create_mapping",
    "delete_mapping",
    "batch_create_pools",
    "import_semantic_fields",
    "create_datasource",
    "update_datasource",
    "delete_datasource",
    "create_edge",
    "update_edge",
    "delete_edge",
)


def _refresh_lineage_after_mutation(func: Any) -> Any:
    """包装元数据写操作：成功后刷新全量血缘（失败不阻断写入）。"""
    from functools import wraps

    @wraps(func)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        result = func(*args, **kwargs)
        try:
            from app.services import lineage_service

            lineage_service.rebuild_lineage()
        except Exception:  # noqa: BLE001 - 血缘刷新失败不阻断元数据写入
            logger.warning("元数据变更后刷新血缘失败", exc_info=True)
        return result

    return _wrapped


for _lineage_function_name in _LINEAGE_MUTATION_FUNCTION_NAMES:
    _lineage_function = globals().get(_lineage_function_name)
    if callable(_lineage_function):
        globals()[_lineage_function_name] = _refresh_lineage_after_mutation(
            _lineage_function
        )
