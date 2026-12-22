"""Phase 7A 资产本体服务：业务实体 1:N 挂载防呆校验与绑定基础操作。

核心约束（validate_entity_binding）：
1. 目标物理数据对象必须存在且未删除，并能读取其真实输出列及类型；
2. 绑定的业务键列必须存在于对象输出列，且物理类型与实体 business_key_type 兼容；
3. binding_role == 'ANCHOR' 时，同一 (entity_id, datasource_id) 下只允许唯一 ANCHOR，
   物理挂载按 datasource_id 严格分桶隔离（数据库部分唯一索引 + 服务层双层保障）。
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import psycopg
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from app.db import ds_manager
from app.db.database import get_meta_conn

logger = logging.getLogger(__name__)

ALLOWED_BINDING_ROLES = {"ANCHOR", "SNAPSHOT", "WIDE_COPY"}

# 业务键类型归一化映射（实体配置值 -> 统一类别）
_KEY_TYPE_CATEGORY_MAP: dict[str, str] = {
    "STRING": "STRING",
    "TEXT": "STRING",
    "VARCHAR": "STRING",
    "CHAR": "STRING",
    "UUID": "STRING",
    "JSON": "STRING",
    "JSONB": "STRING",
    "NUMBER": "NUMERIC",
    "NUMERIC": "NUMERIC",
    "DECIMAL": "NUMERIC",
    "INT": "NUMERIC",
    "INTEGER": "NUMERIC",
    "BIGINT": "NUMERIC",
    "SMALLINT": "NUMERIC",
    "FLOAT": "NUMERIC",
    "DOUBLE": "NUMERIC",
    "DATE": "DATE",
    "DATETIME": "DATE",
    "TIMESTAMP": "DATE",
    "TIMESTAMPTZ": "DATE",
    "TIME": "DATE",
    "BOOLEAN": "BOOLEAN",
    "BOOL": "BOOLEAN",
}

# 数据对象语义字段池 data_type -> 统一类别（数据源不可达时的安全降级来源）
_POOL_TYPE_CATEGORY_MAP: dict[str, str] = {
    "STRING": "STRING",
    "TEXT": "STRING",
    "NUMBER": "NUMERIC",
    "NUMERIC": "NUMERIC",
    "INTEGER": "NUMERIC",
    "DATE": "DATE",
    "DATETIME": "DATE",
    "TIMESTAMP": "DATE",
    "BOOLEAN": "BOOLEAN",
    "BOOL": "BOOLEAN",
}


class EntityNotFoundError(LookupError):
    """资产本体记录不存在（对应 HTTP 404）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 404
        self.detail = message


class EntityValidationError(HTTPException, ValueError):
    """业务实体/绑定/关系校验失败（同时兼容 HTTP 400 与 ValueError 捕获）。"""

    def __init__(self, detail: str, status_code: int = 400) -> None:
        HTTPException.__init__(self, status_code=status_code, detail=detail)

    def __str__(self) -> str:
        return str(self.detail)


def _normalize_business_key_type(value: Any) -> str:
    raw = str(value or "STRING").strip().upper()
    # 兼容带精度后缀的声明（如 DECIMAL(18,2) / VARCHAR(64)）
    head = raw.split("(")[0].strip()
    return _KEY_TYPE_CATEGORY_MAP.get(raw) or _KEY_TYPE_CATEGORY_MAP.get(head) or raw


def _normalize_physical_type(type_name: Any, raw_type: Any = "") -> str:
    candidates = [str(type_name or "").strip().upper(), str(raw_type or "").strip().upper()]
    for candidate in candidates:
        if not candidate:
            continue
        if candidate in ("STRING", "NUMERIC", "DATE", "BOOLEAN"):
            return candidate
        head = candidate.split("(")[0].strip()
        mapped = _KEY_TYPE_CATEGORY_MAP.get(candidate) or _KEY_TYPE_CATEGORY_MAP.get(head)
        if mapped and candidate not in ("OTHER", "UNKNOWN"):
            return mapped
    return "OTHER"


def _normalize_grain_cols(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return [item.strip() for item in text.split(",") if item.strip()]
        if isinstance(parsed, list):
            return [str(item) for item in parsed if str(item).strip()]
    return []


def _to_iso(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _row_to_entity(row: Any) -> dict[str, Any]:
    return {
        "entity_id": row["entity_id"],
        "entity_name": row["entity_name"],
        "entity_type": row["entity_type"] or "MASTER",
        "business_key_name": row["business_key_name"],
        "business_key_type": row["business_key_type"] or "STRING",
        "display_field_name": row.get("display_field_name"),
        "domain_id": row.get("domain_id"),
        "description": row.get("description") or "",
        "is_active": bool(row.get("is_active", True)),
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _row_to_binding(row: Any) -> dict[str, Any]:
    return {
        "binding_id": int(row["binding_id"]),
        "entity_id": row["entity_id"],
        "object_id": row["object_id"],
        "object_name": row.get("object_name"),
        "datasource_id": row["datasource_id"],
        "binding_role": row["binding_role"],
        "business_key_col": row["business_key_col"],
        "grain_cols": _normalize_grain_cols(row.get("grain_cols_json")),
        "health_status": row.get("health_status"),
        "created_at": _to_iso(row.get("created_at")),
    }


def _mapped_columns(conn: Any, object_id: str) -> dict[str, dict[str, str]]:
    """从语义字段池映射读取对象的输出列及类型（仅作数据源不可达时的降级）。"""
    rows = conn.execute(
        "SELECT pm.field_name AS field_name, fp.data_type AS data_type "
        "FROM meta_pool_mapping pm "
        "JOIN meta_field_pool fp ON fp.pool_id = pm.pool_id "
        "WHERE pm.obj_id = %s",
        (object_id,),
    ).fetchall()
    columns: dict[str, dict[str, str]] = {}
    for row in rows:
        field_name = str(row["field_name"] or "").strip()
        if not field_name:
            continue
        data_type = str(row["data_type"] or "STRING").strip().upper()
        category = _POOL_TYPE_CATEGORY_MAP.get(data_type, "OTHER")
        columns[field_name] = {
            "type": category,
            "raw_type": data_type,
            "name": field_name,
        }
    return columns


def _read_object_columns(conn: Any, obj_row: Any) -> dict[str, dict[str, str]]:
    """读取物理数据对象真实输出列清单（三方言只读 schema 干跑探针）。"""
    object_id = str(obj_row["obj_id"])
    datasource_id = str(obj_row.get("datasource_id") or "ds_default_pg")
    sql_template = str(obj_row.get("sql_template") or "").strip()
    schema = ds_manager.inspect_object_schema(
        datasource_id, sql_template, timeout_sec=5
    )
    if schema.get("success"):
        columns: dict[str, dict[str, str]] = {}
        for item in schema.get("columns") or []:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            columns[name] = {
                "name": name,
                "type": str(item.get("type") or "OTHER"),
                "raw_type": str(item.get("raw_type") or ""),
            }
        return columns

    error_code = str(schema.get("error_code") or "")
    if error_code in {"DS_UNREACHABLE", "TIMEOUT"}:
        fallback = _mapped_columns(conn, object_id)
        if fallback:
            logger.warning(
                "数据源 %s 探针失败（%s），对象 %s 输出列降级读取语义字段池映射",
                datasource_id,
                error_code,
                object_id,
            )
            return fallback

    raise EntityValidationError(
        f"无法读取物理对象 {object_id} 的输出列（数据源 {datasource_id}）："
        f"{schema.get('error_message') or error_code or '未知错误'}"
    )


def _find_business_key_column(
    columns: dict[str, dict[str, str]], business_key_col: str
) -> dict[str, str] | None:
    target = str(business_key_col or "").strip()
    if target in columns:
        return columns[target]
    lower_target = target.lower()
    for name, meta in columns.items():
        if name.lower() == lower_target:
            return meta
    return None


def validate_entity_binding(
    entity_id: str,
    object_id: str,
    binding_role: str,
    business_key_col: str,
    *,
    exclude_binding_id: int | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """1:N 实体-物理对象挂载防呆校验（失败统一抛出 400 EntityValidationError）。

    Args:
        entity_id: 业务实体 ID。
        object_id: 目标物理数据对象 ID。
        binding_role: ANCHOR / SNAPSHOT / WIDE_COPY。
        business_key_col: 物理对象上承载实体唯一业务键的列名。
        exclude_binding_id: 更新已有绑定记录时排除自身，避免自冲突。
        conn: 可选复用外部元数据库连接。
    """
    entity_key = str(entity_id or "").strip()
    object_key = str(object_id or "").strip()
    role = str(binding_role or "").strip().upper()
    key_col = str(business_key_col or "").strip()

    if not entity_key:
        raise EntityValidationError("entity_id 不能为空")
    if not object_key:
        raise EntityValidationError("object_id 不能为空")
    if role not in ALLOWED_BINDING_ROLES:
        raise EntityValidationError(
            f"非法的绑定角色：{binding_role}，仅支持 ANCHOR / SNAPSHOT / WIDE_COPY"
        )
    if not key_col:
        raise EntityValidationError("business_key_col 不能为空")

    owns_conn = conn is None
    conn = conn or get_meta_conn()
    try:
        entity = conn.execute(
            "SELECT * FROM meta_entity WHERE entity_id = %s", (entity_key,)
        ).fetchone()
        if entity is None:
            raise EntityValidationError(f"业务实体不存在：{entity_key}", status_code=400)
        if not bool(entity.get("is_active", True)):
            raise EntityValidationError(f"业务实体已停用：{entity_key}")

        obj = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s", (object_key,)
        ).fetchone()
        if obj is None or str(obj.get("status") or "").strip().upper() == "DELETED":
            raise EntityValidationError(f"物理数据对象不存在或已删除：{object_key}")

        columns = _read_object_columns(conn, obj)
        key_meta = _find_business_key_column(columns, key_col)
        if key_meta is None:
            available = ", ".join(sorted(columns.keys())) or "（无输出列）"
            raise EntityValidationError(
                f"物理对象 {object_key} 不包含业务键列 {key_col}（可用输出列：{available}）"
            )

        entity_type_raw = entity.get("business_key_type") or "STRING"
        entity_category = _normalize_business_key_type(entity_type_raw)
        physical_category = _normalize_physical_type(
            key_meta.get("type"), key_meta.get("raw_type")
        )
        if entity_category != physical_category:
            raise EntityValidationError(
                f"业务键列 {key_meta['name']} 物理类型 "
                f"{key_meta.get('raw_type') or key_meta.get('type')}（{physical_category}）"
                f" 与实体 {entity_key} 的业务键类型 {entity_type_raw}（{entity_category}）不兼容"
            )

        datasource_id = str(obj.get("datasource_id") or "ds_default_pg")
        if role == "ANCHOR":
            existing_rows = conn.execute(
                "SELECT binding_id, object_id FROM meta_entity_object_binding "
                "WHERE entity_id = %s AND datasource_id = %s AND binding_role = 'ANCHOR'",
                (entity_key, datasource_id),
            ).fetchall()
            conflicts = [
                row
                for row in existing_rows
                if exclude_binding_id is None
                or int(row["binding_id"]) != int(exclude_binding_id)
            ]
            if conflicts:
                existing_objects = ", ".join(
                    str(row["object_id"]) for row in conflicts
                )
                raise EntityValidationError(
                    f"同一实体 {entity_key} 在数据源 {datasource_id} 下已存在 "
                    f"ANCHOR 主表绑定（{existing_objects}），不允许重复挂载第二个 ANCHOR"
                )

        return {
            "entity_id": entity_key,
            "object_id": object_key,
            "datasource_id": datasource_id,
            "binding_role": role,
            "business_key_col": key_meta["name"],
            "entity_business_key_type": entity_category,
            "physical_type": physical_category,
            "physical_raw_type": key_meta.get("raw_type") or key_meta.get("type"),
        }
    finally:
        if owns_conn:
            conn.close()


# ---------------------------------------------------------------------------
# 实体查询与绑定基础操作（供 Task 1 验收与 Task 2 服务复用）
# ---------------------------------------------------------------------------


def _as_payload_dict(payload: Any, exclude_unset: bool = False) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        return payload.model_dump(exclude_unset=exclude_unset)
    return dict(payload or {})


def _refresh_lineage_safely() -> None:
    """实体关系变更后自动刷新五级血缘（失败仅告警，不阻断业务写入）。"""
    try:
        from app.services import lineage_service

        lineage_service.rebuild_lineage()
    except Exception:  # noqa: BLE001 - 血缘刷新失败不阻断关系 CRUD
        logger.warning("实体关系变更后刷新血缘失败", exc_info=True)


def _load_binding_buckets(
    conn: Any, entity_ids: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """按 datasource_id 分桶归集实体挂载的 ANCHOR / SNAPSHOT / WIDE_COPY 对象。"""
    sql = (
        "SELECT b.*, o.obj_name AS object_name, o.health_status AS health_status, "
        "       o.status AS object_status, "
        "       ds.ds_name AS ds_name, ds.dialect AS dialect "
        "FROM meta_entity_object_binding b "
        "LEFT JOIN meta_data_object o ON o.obj_id = b.object_id "
        "LEFT JOIN meta_datasource ds ON ds.ds_id = b.datasource_id "
    )
    params: list[Any] = []
    if entity_ids is not None:
        if not entity_ids:
            return {}
        sql += "WHERE b.entity_id = ANY(%s) "
        params.append(list(entity_ids))
    sql += (
        "ORDER BY b.entity_id, b.datasource_id, "
        "         CASE b.binding_role WHEN 'ANCHOR' THEN 0 "
        "              WHEN 'SNAPSHOT' THEN 1 ELSE 2 END, b.binding_id"
    )
    rows = conn.execute(sql, params).fetchall()
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        entity_id = str(row["entity_id"])
        item = _row_to_binding(row)
        slot = result.setdefault(
            entity_id, {"bindings": [], "buckets": {}, "bucket_order": []}
        )
        slot["bindings"].append(item)
        ds_id = str(row.get("datasource_id") or "ds_default_pg")
        if ds_id not in slot["buckets"]:
            slot["bucket_order"].append(ds_id)
            slot["buckets"][ds_id] = {
                "datasource_id": ds_id,
                "dialect": row.get("dialect"),
                "ds_name": row.get("ds_name"),
                "anchor": [],
                "snapshots": [],
                "wide_copies": [],
            }
        bucket = slot["buckets"][ds_id]
        role = str(row.get("binding_role") or "").upper()
        if role == "ANCHOR":
            bucket["anchor"].append(item)
        elif role == "SNAPSHOT":
            bucket["snapshots"].append(item)
        else:
            bucket["wide_copies"].append(item)
    for slot in result.values():
        slot["datasource_buckets"] = [
            slot["buckets"][ds_id] for ds_id in slot["bucket_order"]
        ]
        slot.pop("buckets", None)
        slot.pop("bucket_order", None)
    return result


def _attach_binding_views(
    conn: Any, entities: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    buckets_map = _load_binding_buckets(
        conn, [str(entity["entity_id"]) for entity in entities]
    )
    for entity in entities:
        slot = buckets_map.get(str(entity["entity_id"])) or {}
        entity["bindings"] = slot.get("bindings", [])
        entity["datasource_buckets"] = slot.get("datasource_buckets", [])
    return entities


def list_entities(include_inactive: bool = False) -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        sql = "SELECT * FROM meta_entity"
        if not include_inactive:
            sql += " WHERE is_active = TRUE"
        sql += " ORDER BY entity_id"
        rows = conn.execute(sql).fetchall()
        entities = [_row_to_entity(row) for row in rows]
        return _attach_binding_views(conn, entities)
    finally:
        conn.close()


def get_entity(entity_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_entity WHERE entity_id = %s", (entity_id,)
        ).fetchone()
        if row is None:
            raise EntityNotFoundError(f"业务实体不存在：{entity_id}")
        return _attach_binding_views(conn, [_row_to_entity(row)])[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 业务实体 CRUD
# ---------------------------------------------------------------------------


def create_entity(payload: Any) -> dict[str, Any]:
    data = _as_payload_dict(payload)
    entity_id = str(data.get("entity_id") or "").strip()
    entity_name = str(data.get("entity_name") or "").strip()
    business_key_name = str(data.get("business_key_name") or "").strip()
    entity_type = str(data.get("entity_type") or "MASTER").strip().upper()
    business_key_type = str(data.get("business_key_type") or "STRING").strip().upper()
    if not entity_id:
        raise EntityValidationError("entity_id 不能为空")
    if not entity_name:
        raise EntityValidationError("entity_name 不能为空")
    if not business_key_name:
        raise EntityValidationError("business_key_name 不能为空")
    if entity_type not in {"MASTER", "EVENT"}:
        raise EntityValidationError("entity_type 必须为 MASTER 或 EVENT")
    display_field_name = data.get("display_field_name")
    display_field_name = (
        str(display_field_name).strip() if display_field_name not in (None, "") else None
    )
    domain_id = data.get("domain_id")
    domain_id = str(domain_id).strip() if domain_id not in (None, "") else None

    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_entity WHERE entity_id = %s", (entity_id,)
        ).fetchone()
        if exists is not None:
            raise EntityValidationError(f"业务实体已存在：{entity_id}")
        if domain_id:
            domain = conn.execute(
                "SELECT 1 FROM meta_domain WHERE domain_id = %s", (domain_id,)
            ).fetchone()
            if domain is None:
                raise EntityValidationError(f"业务域不存在：{domain_id}")
        conn.execute(
            "INSERT INTO meta_entity "
            "(entity_id, entity_name, entity_type, business_key_name, business_key_type, "
            " display_field_name, domain_id, description, is_active) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                entity_id,
                entity_name,
                entity_type,
                business_key_name,
                business_key_type,
                display_field_name,
                domain_id,
                str(data.get("description") or ""),
                bool(data.get("is_active", True)),
            ),
        )
        conn.commit()
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise EntityValidationError(f"业务实体保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_entity(entity_id)


def update_entity(entity_id: str, payload: Any) -> dict[str, Any]:
    entity_key = str(entity_id or "").strip()
    data = _as_payload_dict(payload, exclude_unset=True) if hasattr(
        payload, "model_dump"
    ) else dict(payload or {})
    allowed_fields = (
        "entity_name",
        "entity_type",
        "business_key_name",
        "business_key_type",
        "display_field_name",
        "domain_id",
        "description",
        "is_active",
    )
    updates: dict[str, Any] = {}
    for field in allowed_fields:
        if field not in data:
            continue
        value = data[field]
        if field == "entity_type":
            normalized = str(value or "").strip().upper()
            if normalized not in {"MASTER", "EVENT"}:
                raise EntityValidationError("entity_type 必须为 MASTER 或 EVENT")
            updates[field] = normalized
        elif field in {"entity_name", "business_key_name"}:
            text = str(value or "").strip()
            if not text:
                raise EntityValidationError(f"{field} 不能为空")
            updates[field] = text
        elif field == "business_key_type":
            updates[field] = str(value or "STRING").strip().upper() or "STRING"
        elif field == "is_active":
            updates[field] = bool(value)
        elif field == "description":
            updates[field] = str(value or "")
        else:
            updates[field] = (
                str(value).strip() if value not in (None, "") else None
            )

    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_entity WHERE entity_id = %s", (entity_key,)
        ).fetchone()
        if existing is None:
            raise EntityNotFoundError(f"业务实体不存在：{entity_key}")
        if updates.get("domain_id"):
            domain = conn.execute(
                "SELECT 1 FROM meta_domain WHERE domain_id = %s",
                (updates["domain_id"],),
            ).fetchone()
            if domain is None:
                raise EntityValidationError(
                    f"业务域不存在：{updates['domain_id']}"
                )
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [entity_key]
            conn.execute(
                f"UPDATE meta_entity SET {set_clause}, updated_at = now() "
                "WHERE entity_id = %s",
                params,
            )
            conn.commit()
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise EntityValidationError(f"业务实体更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_entity(entity_key)


def delete_entity(entity_id: str) -> None:
    entity_key = str(entity_id or "").strip()
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_entity WHERE entity_id = %s", (entity_key,)
        ).fetchone()
        if existing is None:
            raise EntityNotFoundError(f"业务实体不存在：{entity_key}")

        relation_rows = conn.execute(
            "SELECT relation_id, relation_label FROM meta_entity_relation "
            "WHERE source_entity_id = %s OR target_entity_id = %s "
            "ORDER BY relation_id",
            (entity_key, entity_key),
        ).fetchall()
        field_rows = conn.execute(
            "SELECT pool_id, pool_name FROM meta_field_pool "
            "WHERE entity_id = %s "
            "   OR group_id IN ("
            "       SELECT group_id FROM meta_field_group WHERE entity_id = %s"
            "   ) "
            "ORDER BY pool_id",
            (entity_key, entity_key),
        ).fetchall()
        if relation_rows or field_rows:
            parts: list[str] = []
            if relation_rows:
                parts.append(
                    "实体关系："
                    + ", ".join(
                        f"{row['relation_id']}（{row['relation_label']}）"
                        for row in relation_rows
                    )
                )
            if field_rows:
                parts.append(
                    "语义字段："
                    + ", ".join(
                        f"{row['pool_id']}（{row['pool_name']}）"
                        for row in field_rows
                    )
                )
            raise EntityValidationError(
                f"无法删除业务实体 {entity_key}：仍存在引用项（"
                + "；".join(parts)
                + "），请先解除引用后再删除",
                status_code=409,
            )

        conn.execute("DELETE FROM meta_entity WHERE entity_id = %s", (entity_key,))
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _refresh_lineage_safely()


# ---------------------------------------------------------------------------
# 实体下字段分组 CRUD（业务主题面，不参与实体关系 JOIN 拓扑）
# ---------------------------------------------------------------------------


def _row_to_field_group(row: Any) -> dict[str, Any]:
    return {
        "group_id": str(row["group_id"]),
        "entity_id": str(row["entity_id"]),
        "group_name": str(row["group_name"]),
        "trigger_keywords": [
            str(item) for item in (row.get("trigger_keywords") or [])
        ],
        "sort_order": int(row.get("sort_order") or 0),
        "description": str(row.get("description") or ""),
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _ensure_entity_exists(conn: Any, entity_id: str) -> Any:
    entity_key = str(entity_id or "").strip()
    row = conn.execute(
        "SELECT * FROM meta_entity WHERE entity_id = %s", (entity_key,)
    ).fetchone()
    if row is None:
        raise EntityNotFoundError(f"业务实体不存在：{entity_key}")
    return row


def list_field_groups(entity_id: str) -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        _ensure_entity_exists(conn, entity_id)
        rows = conn.execute(
            "SELECT * FROM meta_field_group WHERE entity_id = %s "
            "ORDER BY sort_order, group_id",
            (str(entity_id).strip(),),
        ).fetchall()
        return [_row_to_field_group(row) for row in rows]
    finally:
        conn.close()


def get_field_group(entity_id: str, group_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        _ensure_entity_exists(conn, entity_id)
        row = conn.execute(
            "SELECT * FROM meta_field_group WHERE group_id = %s AND entity_id = %s",
            (str(group_id).strip(), str(entity_id).strip()),
        ).fetchone()
        if row is None:
            raise EntityNotFoundError(f"字段分组不存在：{group_id}")
        return _row_to_field_group(row)
    finally:
        conn.close()


def create_field_group(entity_id: str, payload: Any) -> dict[str, Any]:
    entity_key = str(entity_id or "").strip()
    data = _as_payload_dict(payload)
    group_name = str(data.get("group_name") or "").strip()
    if not group_name:
        raise EntityValidationError("group_name 不能为空")
    trigger_keywords = _normalize_trigger_keywords(data.get("trigger_keywords"))
    group_id = str(data.get("group_id") or "").strip() or (
        f"grp_{uuid.uuid4().hex[:12]}"
    )
    try:
        sort_order = int(data.get("sort_order") or 0)
    except (TypeError, ValueError) as exc:
        raise EntityValidationError("sort_order 必须为整数") from exc
    description = str(data.get("description") or "")

    conn = get_meta_conn()
    try:
        _ensure_entity_exists(conn, entity_key)
        duplicate = conn.execute(
            "SELECT 1 FROM meta_field_group WHERE group_id = %s", (group_id,)
        ).fetchone()
        if duplicate is not None:
            raise EntityValidationError(f"字段分组已存在：{group_id}")
        conn.execute(
            "INSERT INTO meta_field_group "
            "(group_id, entity_id, group_name, trigger_keywords, sort_order, description) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                group_id,
                entity_key,
                group_name,
                trigger_keywords,
                sort_order,
                description,
            ),
        )
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_field_group(entity_key, group_id)


def update_field_group(entity_id: str, group_id: str, payload: Any) -> dict[str, Any]:
    entity_key = str(entity_id or "").strip()
    group_key = str(group_id or "").strip()
    data = (
        payload.model_dump(exclude_unset=True)
        if hasattr(payload, "model_dump")
        else dict(payload or {})
    )
    updates: dict[str, Any] = {}
    if "group_name" in data and data["group_name"] is not None:
        name = str(data["group_name"]).strip()
        if not name:
            raise EntityValidationError("group_name 不能为空")
        updates["group_name"] = name
    if "trigger_keywords" in data and data["trigger_keywords"] is not None:
        updates["trigger_keywords"] = _normalize_trigger_keywords(
            data["trigger_keywords"]
        )
    if "sort_order" in data and data["sort_order"] is not None:
        try:
            updates["sort_order"] = int(data["sort_order"])
        except (TypeError, ValueError) as exc:
            raise EntityValidationError("sort_order 必须为整数") from exc
    if "description" in data and data["description"] is not None:
        updates["description"] = str(data["description"])

    conn = get_meta_conn()
    try:
        _ensure_entity_exists(conn, entity_key)
        existing = conn.execute(
            "SELECT 1 FROM meta_field_group WHERE group_id = %s AND entity_id = %s",
            (group_key, entity_key),
        ).fetchone()
        if existing is None:
            raise EntityNotFoundError(f"字段分组不存在：{group_key}")
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [group_key, entity_key]
            conn.execute(
                f"UPDATE meta_field_group SET {set_clause}, updated_at = now() "
                "WHERE group_id = %s AND entity_id = %s",
                params,
            )
            conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_field_group(entity_key, group_key)


def delete_field_group(entity_id: str, group_id: str) -> None:
    """删除字段分组：其下语义字段 group_id 安全置空，绝不级联删除字段。"""
    entity_key = str(entity_id or "").strip()
    group_key = str(group_id or "").strip()
    conn = get_meta_conn()
    try:
        _ensure_entity_exists(conn, entity_key)
        existing = conn.execute(
            "SELECT 1 FROM meta_field_group WHERE group_id = %s AND entity_id = %s",
            (group_key, entity_key),
        ).fetchone()
        if existing is None:
            raise EntityNotFoundError(f"字段分组不存在：{group_key}")
        conn.execute(
            "UPDATE meta_field_pool SET group_id = NULL, updated_at = now() "
            "WHERE group_id = %s",
            (group_key,),
        )
        conn.execute(
            "DELETE FROM meta_field_group WHERE group_id = %s AND entity_id = %s",
            (group_key, entity_key),
        )
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _resolve_business_key_col(conn: Any, entity: Any, object_id: str) -> str:
    """未显式提供业务键列时，按实体配置或语义字段池映射自动推断物理列。"""
    mapped = conn.execute(
        "SELECT pm.field_name AS field_name FROM meta_pool_mapping pm "
        "JOIN meta_field_pool fp ON fp.pool_id = pm.pool_id "
        "WHERE pm.obj_id = %s AND fp.pool_name = %s ORDER BY pm.is_primary DESC LIMIT 1",
        (object_id, str(entity.get("business_key_name") or "")),
    ).fetchone()
    if mapped is not None:
        return str(mapped["field_name"])
    config_row = conn.execute(
        "SELECT code_col FROM meta_entity_config WHERE source_object_id = %s "
        "ORDER BY entity_index_key LIMIT 1",
        (object_id,),
    ).fetchone()
    if config_row is not None and config_row.get("code_col"):
        return str(config_row["code_col"])
    raise EntityValidationError(
        f"无法自动推断实体 {entity.get('entity_id')} 在对象 {object_id} 上的业务键列，"
        "请显式提供 business_key_col"
    )


def create_binding(entity_id: str, payload: Any) -> dict[str, Any]:
    """绑定物理数据对象到业务实体（严格执行 validate_entity_binding 防呆）。"""
    data = (
        payload.model_dump()
        if hasattr(payload, "model_dump")
        else dict(payload or {})
    )
    object_id = str(data.get("object_id") or "").strip()
    role = str(data.get("binding_role") or "SNAPSHOT").strip().upper()
    key_col = str(data.get("business_key_col") or "").strip()
    grain_cols = _normalize_grain_cols(
        data.get("grain_cols")
        if data.get("grain_cols") is not None
        else data.get("grain_cols_json")
    )
    if not object_id:
        raise EntityValidationError("object_id 不能为空")

    conn = get_meta_conn()
    try:
        if not key_col:
            entity = conn.execute(
                "SELECT * FROM meta_entity WHERE entity_id = %s", (entity_id,)
            ).fetchone()
            if entity is None:
                raise EntityValidationError(f"业务实体不存在：{entity_id}")
            key_col = _resolve_business_key_col(conn, entity, object_id)

        result = validate_entity_binding(
            entity_id, object_id, role, key_col, conn=conn
        )
        try:
            row = conn.execute(
                "INSERT INTO meta_entity_object_binding "
                "(entity_id, object_id, datasource_id, binding_role, business_key_col, "
                " grain_cols_json) VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
                (
                    entity_id,
                    object_id,
                    result["datasource_id"],
                    role,
                    result["business_key_col"],
                    Jsonb(grain_cols),
                ),
            ).fetchone()
            conn.commit()
        except psycopg.IntegrityError as exc:
            conn.rollback()
            raise EntityValidationError(f"实体物理对象绑定失败：{exc}") from exc
        except Exception:
            conn.rollback()
            raise
        detail = conn.execute(
            "SELECT b.*, o.obj_name AS object_name, o.health_status AS health_status "
            "FROM meta_entity_object_binding b "
            "LEFT JOIN meta_data_object o ON o.obj_id = b.object_id "
            "WHERE b.binding_id = %s",
            (row["binding_id"],),
        ).fetchone()
        return _row_to_binding(detail or row)
    finally:
        conn.close()


def update_binding(entity_id: str, binding_id: int, payload: Any) -> dict[str, Any]:
    """修改绑定角色 / 业务键列 / 粒度列，每次变更均重新执行 1:N 防呆校验。"""
    entity_key = str(entity_id or "").strip()
    data = (
        payload.model_dump(exclude_unset=True)
        if hasattr(payload, "model_dump")
        else dict(payload or {})
    )
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_entity_object_binding "
            "WHERE binding_id = %s AND entity_id = %s",
            (binding_id, entity_key),
        ).fetchone()
        if existing is None:
            raise EntityNotFoundError(f"绑定记录不存在：{binding_id}")

        effective_role = str(
            data.get("binding_role")
            if data.get("binding_role") is not None
            else existing["binding_role"]
        ).strip().upper()
        effective_key_col = str(
            data.get("business_key_col")
            if data.get("business_key_col") is not None
            else existing["business_key_col"]
        ).strip()
        if "grain_cols" in data and data.get("grain_cols") is not None:
            effective_grain = _normalize_grain_cols(data.get("grain_cols"))
        elif "grain_cols_json" in data and data.get("grain_cols_json") is not None:
            effective_grain = _normalize_grain_cols(data.get("grain_cols_json"))
        else:
            effective_grain = _normalize_grain_cols(existing.get("grain_cols_json"))

        result = validate_entity_binding(
            entity_key,
            str(existing["object_id"]),
            effective_role,
            effective_key_col,
            exclude_binding_id=int(binding_id),
            conn=conn,
        )
        try:
            conn.execute(
                "UPDATE meta_entity_object_binding SET datasource_id = %s, "
                "binding_role = %s, business_key_col = %s, grain_cols_json = %s "
                "WHERE binding_id = %s AND entity_id = %s",
                (
                    result["datasource_id"],
                    result["binding_role"],
                    result["business_key_col"],
                    Jsonb(effective_grain),
                    int(binding_id),
                    entity_key,
                ),
            )
            conn.commit()
        except psycopg.IntegrityError as exc:
            conn.rollback()
            raise EntityValidationError(f"实体物理对象绑定更新失败：{exc}") from exc
        except Exception:
            conn.rollback()
            raise
        detail = conn.execute(
            "SELECT b.*, o.obj_name AS object_name, o.health_status AS health_status "
            "FROM meta_entity_object_binding b "
            "LEFT JOIN meta_data_object o ON o.obj_id = b.object_id "
            "WHERE b.binding_id = %s",
            (int(binding_id),),
        ).fetchone()
        return _row_to_binding(detail)
    finally:
        conn.close()


def delete_binding(entity_id: str, binding_id: int) -> None:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT binding_id FROM meta_entity_object_binding "
            "WHERE binding_id = %s AND entity_id = %s",
            (binding_id, entity_id),
        ).fetchone()
        if row is None:
            raise EntityNotFoundError(f"绑定记录不存在：{binding_id}")
        conn.execute(
            "DELETE FROM meta_entity_object_binding WHERE binding_id = %s",
            (binding_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_bindings(entity_id: str) -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT b.*, o.obj_name AS object_name, o.health_status AS health_status "
            "FROM meta_entity_object_binding b "
            "LEFT JOIN meta_data_object o ON o.obj_id = b.object_id "
            "WHERE b.entity_id = %s ORDER BY b.datasource_id, b.binding_role, b.binding_id",
            (entity_id,),
        ).fetchall()
        return [_row_to_binding(row) for row in rows]
    finally:
        conn.close()


def get_entity_buckets(entity_id: str) -> list[dict[str, Any]]:
    """返回实体按 datasource_id 分桶的 1:N 挂载视图（含健康状态）。"""
    get_entity(entity_id)
    conn = get_meta_conn()
    try:
        slot = _load_binding_buckets(conn, [entity_id]).get(entity_id) or {}
        return slot.get("datasource_buckets", [])
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 业务实体关系白名单 CRUD（支持同对实体多角色边与触发词）
# ---------------------------------------------------------------------------

_ALLOWED_RELATION_CARDINALITIES = {"1:1", "1:N", "N:1", "N:M"}
_ALLOWED_RELATION_JOIN_TYPES = {"LEFT", "INNER"}
_ALLOWED_TIME_ALIGN_MODES = {"NONE", "COMMON_WATERMARK"}


def _row_to_relation(row: Any) -> dict[str, Any]:
    raw_keys = row.get("join_keys_json")
    if isinstance(raw_keys, str):
        try:
            join_keys = json.loads(raw_keys)
        except json.JSONDecodeError:
            join_keys = []
    elif isinstance(raw_keys, list):
        join_keys = raw_keys
    else:
        join_keys = []
    raw_override = row.get("physical_override_json")
    if isinstance(raw_override, str):
        try:
            physical_override = json.loads(raw_override)
        except json.JSONDecodeError:
            physical_override = {}
    elif isinstance(raw_override, dict):
        physical_override = raw_override
    else:
        physical_override = {}
    return {
        "relation_id": str(row["relation_id"]),
        "source_entity_id": row["source_entity_id"],
        "target_entity_id": row["target_entity_id"],
        "cardinality": row["cardinality"],
        "join_type": row.get("join_type") or "LEFT",
        "relation_label": row.get("relation_label") or "",
        "trigger_keywords": [
            str(item) for item in (row.get("trigger_keywords") or [])
        ],
        "join_keys": [dict(item) for item in join_keys if isinstance(item, dict)],
        "physical_override_json": physical_override
        if isinstance(physical_override, dict)
        else {},
        "time_align_mode": row.get("time_align_mode") or "NONE",
        "is_active": bool(row.get("is_active", True)),
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
        "source_entity_name": row.get("source_entity_name"),
        "target_entity_name": row.get("target_entity_name"),
    }


def _normalize_physical_override(value: Any) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise EntityValidationError("physical_override_json 不是合法 JSON") from exc
    if not isinstance(value, dict):
        raise EntityValidationError("physical_override_json 必须为按 datasource_id 索引的 JSON 对象")
    return {str(k): v for k, v in value.items()}


def _normalize_join_keys(payload: dict[str, Any]) -> list[dict[str, str]]:
    raw = payload.get("join_keys")
    if raw is None:
        raw = payload.get("join_keys_json")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise EntityValidationError("join_keys_json 不是合法 JSON") from exc
    if not isinstance(raw, list):
        return []
    normalized: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict) or not item:
            continue
        normalized.append({str(k): str(v) for k, v in item.items()})
    return normalized


def _normalize_trigger_keywords(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                raw = parsed
        except json.JSONDecodeError:
            raw = [item for item in text.split(",")]
    if not isinstance(raw, (list, tuple, set)):
        return []
    keywords: list[str] = []
    for item in raw:
        word = str(item).strip()
        if word and word not in keywords:
            keywords.append(word)
    return keywords


def _relation_select_sql(where_clause: str = "") -> str:
    return (
        "SELECT r.*, s.entity_name AS source_entity_name, "
        "       t.entity_name AS target_entity_name "
        "FROM meta_entity_relation r "
        "LEFT JOIN meta_entity s ON s.entity_id = r.source_entity_id "
        "LEFT JOIN meta_entity t ON t.entity_id = r.target_entity_id "
        f"{where_clause}"
    )


def list_relations(
    source_entity_id: str | None = None, target_entity_id: str | None = None
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if source_entity_id:
        clauses.append("r.source_entity_id = %s")
        params.append(source_entity_id)
    if target_entity_id:
        clauses.append("r.target_entity_id = %s")
        params.append(target_entity_id)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            _relation_select_sql(where) + "ORDER BY r.source_entity_id, r.target_entity_id, r.relation_id",
            params,
        ).fetchall()
        return [_row_to_relation(row) for row in rows]
    finally:
        conn.close()


def get_relation(relation_id: str) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            _relation_select_sql("WHERE r.relation_id = %s "),
            (relation_id,),
        ).fetchone()
        if row is None:
            raise EntityNotFoundError(f"业务实体关系不存在：{relation_id}")
        return _row_to_relation(row)
    finally:
        conn.close()


def _validate_relation_entities(conn: Any, source_id: str, target_id: str) -> None:
    if not source_id or not target_id:
        raise EntityValidationError("source_entity_id 与 target_entity_id 不能为空")
    rows = conn.execute(
        "SELECT entity_id FROM meta_entity WHERE entity_id IN (%s, %s)",
        (source_id, target_id),
    ).fetchall()
    existing = {str(row["entity_id"]) for row in rows}
    missing = [entity_id for entity_id in (source_id, target_id) if entity_id not in existing]
    if missing:
        raise EntityValidationError(f"业务实体不存在：{', '.join(missing)}")


def create_relation(payload: Any) -> dict[str, Any]:
    data = _as_payload_dict(payload)
    source_id = str(data.get("source_entity_id") or "").strip()
    target_id = str(data.get("target_entity_id") or "").strip()
    cardinality = str(data.get("cardinality") or "1:N").strip().upper()
    join_type = str(data.get("join_type") or "LEFT").strip().upper()
    relation_label = str(data.get("relation_label") or "").strip()
    time_align_mode = str(data.get("time_align_mode") or "NONE").strip().upper()
    trigger_keywords = _normalize_trigger_keywords(data.get("trigger_keywords"))
    join_keys = _normalize_join_keys(data)
    physical_override_json = _normalize_physical_override(
        data.get("physical_override_json")
    )

    if cardinality not in _ALLOWED_RELATION_CARDINALITIES:
        raise EntityValidationError("cardinality 必须为 1:1 / 1:N / N:1 / N:M")
    if join_type not in _ALLOWED_RELATION_JOIN_TYPES:
        raise EntityValidationError("join_type 必须为 LEFT 或 INNER")
    if time_align_mode not in _ALLOWED_TIME_ALIGN_MODES:
        raise EntityValidationError("time_align_mode 必须为 NONE 或 COMMON_WATERMARK")
    if not relation_label:
        raise EntityValidationError("relation_label 不能为空")
    if not join_keys:
        raise EntityValidationError("join_keys_json 不能为空，必须至少提供一组逻辑关联键")

    relation_id = str(data.get("relation_id") or "").strip() or (
        f"rel_{uuid.uuid4().hex[:12]}"
    )
    conn = get_meta_conn()
    try:
        _validate_relation_entities(conn, source_id, target_id)
        exists = conn.execute(
            "SELECT 1 FROM meta_entity_relation WHERE relation_id = %s",
            (relation_id,),
        ).fetchone()
        if exists is not None:
            raise EntityValidationError(f"业务实体关系已存在：{relation_id}")
        conn.execute(
            "INSERT INTO meta_entity_relation "
            "(relation_id, source_entity_id, target_entity_id, cardinality, join_type, "
            " relation_label, trigger_keywords, join_keys_json, physical_override_json, "
            " time_align_mode, is_active) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                relation_id,
                source_id,
                target_id,
                cardinality,
                join_type,
                relation_label,
                trigger_keywords,
                Jsonb(join_keys),
                Jsonb(physical_override_json),
                time_align_mode,
                bool(data.get("is_active", True)),
            ),
        )
        conn.commit()
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise EntityValidationError(f"业务实体关系保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _refresh_lineage_safely()
    try:
        sync_derived_object_relations(relation_id)
    except Exception:  # noqa: BLE001 - 派生同步失败不静默吞掉数据，仅记录告警
        logger.warning("实体关系 %s 派生同步物理对象关系失败", relation_id, exc_info=True)
    return get_relation(relation_id)


def update_relation(relation_id: str, payload: Any) -> dict[str, Any]:
    data = (
        payload.model_dump(exclude_unset=True)
        if hasattr(payload, "model_dump")
        else dict(payload or {})
    )
    updates: dict[str, Any] = {}
    if "cardinality" in data and data["cardinality"] is not None:
        cardinality = str(data["cardinality"]).strip().upper()
        if cardinality not in _ALLOWED_RELATION_CARDINALITIES:
            raise EntityValidationError("cardinality 必须为 1:1 / 1:N / N:1 / N:M")
        updates["cardinality"] = cardinality
    if "join_type" in data and data["join_type"] is not None:
        join_type = str(data["join_type"]).strip().upper()
        if join_type not in _ALLOWED_RELATION_JOIN_TYPES:
            raise EntityValidationError("join_type 必须为 LEFT 或 INNER")
        updates["join_type"] = join_type
    if "relation_label" in data and data["relation_label"] is not None:
        label = str(data["relation_label"]).strip()
        if not label:
            raise EntityValidationError("relation_label 不能为空")
        updates["relation_label"] = label
    if "trigger_keywords" in data and data["trigger_keywords"] is not None:
        updates["trigger_keywords"] = _normalize_trigger_keywords(
            data["trigger_keywords"]
        )
    if "join_keys" in data or "join_keys_json" in data:
        join_keys = _normalize_join_keys(data)
        if not join_keys:
            raise EntityValidationError(
                "join_keys_json 不能为空，必须至少提供一组逻辑关联键"
            )
        updates["join_keys_json"] = Jsonb(join_keys)
    if "physical_override_json" in data:
        updates["physical_override_json"] = Jsonb(
            _normalize_physical_override(data.get("physical_override_json"))
        )
    if "time_align_mode" in data and data["time_align_mode"] is not None:
        mode = str(data["time_align_mode"]).strip().upper()
        if mode not in _ALLOWED_TIME_ALIGN_MODES:
            raise EntityValidationError("time_align_mode 必须为 NONE 或 COMMON_WATERMARK")
        updates["time_align_mode"] = mode
    if "is_active" in data and data["is_active"] is not None:
        updates["is_active"] = bool(data["is_active"])

    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_entity_relation WHERE relation_id = %s",
            (relation_id,),
        ).fetchone()
        if existing is None:
            raise EntityNotFoundError(f"业务实体关系不存在：{relation_id}")
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            params = list(updates.values()) + [relation_id]
            conn.execute(
                f"UPDATE meta_entity_relation SET {set_clause}, updated_at = now() "
                "WHERE relation_id = %s",
                params,
            )
            conn.commit()
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise EntityValidationError(f"业务实体关系更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _refresh_lineage_safely()
    try:
        sync_derived_object_relations(relation_id)
    except Exception:  # noqa: BLE001
        logger.warning("实体关系 %s 派生同步物理对象关系失败", relation_id, exc_info=True)
    return get_relation(relation_id)


def delete_relation(relation_id: str) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_entity_relation WHERE relation_id = %s",
            (relation_id,),
        ).fetchone()
        if existing is None:
            raise EntityNotFoundError(f"业务实体关系不存在：{relation_id}")
        conn.execute(
            "DELETE FROM meta_entity_relation WHERE relation_id = %s",
            (relation_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _refresh_lineage_safely()
    try:
        sync_derived_object_relations(relation_id)
    except Exception:  # noqa: BLE001
        logger.warning("实体关系 %s 删除后清理派生物理对象关系失败", relation_id, exc_info=True)


# ---------------------------------------------------------------------------
# 单轨关系自动派生：实体关系保存/更新/删除时同步同库物理对象关联
# ---------------------------------------------------------------------------

_PAIR_LEFT_KEYS = (
    "source_key",
    "source_field",
    "source_col",
    "source_column",
    "left_field",
    "left_col",
    "left_column",
    "left",
    "from_field",
    "from_col",
    "source",
)
_PAIR_RIGHT_KEYS = (
    "target_key",
    "target_field",
    "target_col",
    "target_column",
    "right_field",
    "right_col",
    "right_column",
    "right",
    "to_field",
    "to_col",
    "target",
)


def _parse_relation_join_pairs(
    join_keys: Any,
) -> list[tuple[str, str]]:
    if isinstance(join_keys, str):
        try:
            join_keys = json.loads(join_keys)
        except json.JSONDecodeError:
            join_keys = []
    if not isinstance(join_keys, list):
        return []
    pairs: list[tuple[str, str]] = []
    for item in join_keys:
        if not isinstance(item, dict):
            continue
        left = next(
            (item.get(key) for key in _PAIR_LEFT_KEYS if item.get(key) not in (None, "")),
            None,
        )
        right = next(
            (item.get(key) for key in _PAIR_RIGHT_KEYS if item.get(key) not in (None, "")),
            None,
        )
        if left in (None, "") or right in (None, ""):
            continue
        left_text = str(left).strip()
        right_text = str(right).strip()
        if left_text and right_text:
            pairs.append((left_text, right_text))
    return pairs


def _extract_pair_dict(item: Any) -> dict[str, str] | None:
    if not isinstance(item, dict):
        return None
    left = next(
        (item.get(key) for key in _PAIR_LEFT_KEYS if item.get(key) not in (None, "")),
        None,
    )
    right = next(
        (item.get(key) for key in _PAIR_RIGHT_KEYS if item.get(key) not in (None, "")),
        None,
    )
    if left in (None, "") or right in (None, ""):
        return None
    left_text = str(left).strip()
    right_text = str(right).strip()
    if not left_text or not right_text:
        return None
    return {"left_field": left_text, "right_field": right_text}


def _override_pairs_for_ds(
    physical_override_json: Any, datasource_id: str
) -> list[dict[str, str]]:
    """解析 physical_override_json 中指定数据源的物理列覆盖配对（兼容多种写法）。"""
    override = physical_override_json
    if isinstance(override, str):
        try:
            override = json.loads(override)
        except json.JSONDecodeError:
            override = {}
    if not isinstance(override, dict):
        return []
    raw: Any = override.get(datasource_id)
    if raw is None:
        for key, value in override.items():
            if str(key) == datasource_id:
                raw = value
                break
    if raw in (None, "", [], {}):
        return []

    pairs: list[dict[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            pair = _extract_pair_dict(item)
            if pair:
                pairs.append(pair)
    elif isinstance(raw, dict):
        single = _extract_pair_dict(raw)
        if single:
            pairs.append(single)
        else:
            for key, value in raw.items():
                if isinstance(value, str) and str(key).strip() and value.strip():
                    pairs.append(
                        {
                            "left_field": str(key).strip(),
                            "right_field": value.strip(),
                        }
                    )
    deduped: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for pair in pairs:
        marker = (pair["left_field"], pair["right_field"])
        if marker in seen:
            continue
        seen.add(marker)
        deduped.append(pair)
    return deduped


def _load_object_columns_safe(conn: Any, obj_row: Any) -> dict[str, dict[str, str]]:
    """读取对象物理输出列：优先实时 schema 探针，不可达时降级语义字段映射。"""
    obj_id = str(obj_row["obj_id"])
    columns: dict[str, dict[str, str]] = {}
    try:
        columns.update(_mapped_columns(conn, obj_id))
    except Exception:  # noqa: BLE001 - 映射读取失败仅降级
        pass
    datasource_id = str(obj_row.get("datasource_id") or "ds_default_pg")
    sql_template = str(obj_row.get("sql_template") or "").strip()
    if sql_template:
        try:
            schema = ds_manager.inspect_object_schema(
                datasource_id, sql_template, timeout_sec=3
            )
            if schema.get("success"):
                real_columns: dict[str, dict[str, str]] = {}
                for item in schema.get("columns") or []:
                    name = str(item.get("name") or "").strip()
                    if not name:
                        continue
                    real_columns[name] = {
                        "name": name,
                        "type": str(item.get("type") or "OTHER"),
                        "raw_type": str(item.get("raw_type") or ""),
                    }
                if real_columns:
                    merged = dict(real_columns)
                    for name, meta in columns.items():
                        merged.setdefault(name, meta)
                    return merged
        except Exception:  # noqa: BLE001 - 探针异常回退映射列
            pass
    return columns


def _load_pool_alias_map(conn: Any, object_id: str) -> dict[str, str]:
    """构建对象列的逻辑别名映射（pool_id / pool_name / synonyms -> 物理列名）。"""
    rows = conn.execute(
        "SELECT pm.field_name AS field_name, pm.is_primary AS is_primary, "
        "       fp.pool_id AS pool_id, fp.pool_name AS pool_name, "
        "       fp.synonyms AS synonyms "
        "FROM meta_pool_mapping pm "
        "JOIN meta_field_pool fp ON fp.pool_id = pm.pool_id "
        "WHERE pm.obj_id = %s ORDER BY pm.is_primary DESC",
        (object_id,),
    ).fetchall()
    alias_map: dict[str, str] = {}
    for row in rows:
        field_name = str(row["field_name"] or "").strip()
        if not field_name:
            continue
        candidates = [
            row.get("pool_id"),
            row.get("pool_name"),
            *(row.get("synonyms") or []),
        ]
        for candidate in candidates:
            text = str(candidate or "").strip()
            if not text:
                continue
            alias_map.setdefault(text, field_name)
            alias_map.setdefault(text.lower(), field_name)
    return alias_map


def _resolve_physical_column(
    key: str,
    entity_row: Any,
    binding: Any,
    columns: dict[str, dict[str, str]],
    alias_map: dict[str, str],
) -> str | None:
    key_text = str(key or "").strip()
    if not key_text:
        return None
    lower_columns = {str(name).lower(): str(name) for name in columns}
    if key_text.lower() in lower_columns:
        return lower_columns[key_text.lower()]

    binding_key = str(binding.get("business_key_col") or "").strip()
    entity_key_name = str(entity_row.get("business_key_name") or "").strip()
    generic_keys = {
        entity_key_name,
        "business_key",
        "business_key_col",
        "业务键",
        str(entity_row.get("entity_id") or ""),
    }
    if binding_key and (key_text == binding_key or key_text in generic_keys):
        if not lower_columns:
            return binding_key
        return lower_columns.get(binding_key.lower())

    mapped = alias_map.get(key_text) or alias_map.get(key_text.lower())
    if mapped:
        mapped_text = str(mapped).strip()
        if not lower_columns:
            return mapped_text
        return lower_columns.get(mapped_text.lower())
    return None


def _derive_pair_join_keys(
    relation: dict[str, Any],
    datasource_id: str,
    src_entity: Any,
    tgt_entity: Any,
    src_binding: Any,
    tgt_binding: Any,
    src_columns: dict[str, dict[str, str]],
    tgt_columns: dict[str, dict[str, str]],
    src_aliases: dict[str, str],
    tgt_aliases: dict[str, str],
) -> list[dict[str, str]]:
    override_pairs = _override_pairs_for_ds(
        relation.get("physical_override_json") or {}, datasource_id
    )
    if override_pairs:
        return override_pairs

    logical_pairs = _parse_relation_join_pairs(relation.get("join_keys") or [])
    if logical_pairs:
        resolved: list[dict[str, str]] = []
        all_resolved = True
        for source_key, target_key in logical_pairs:
            left_col = _resolve_physical_column(
                source_key, src_entity, src_binding, src_columns, src_aliases
            )
            right_col = _resolve_physical_column(
                target_key, tgt_entity, tgt_binding, tgt_columns, tgt_aliases
            )
            if not left_col or not right_col:
                all_resolved = False
                break
            resolved.append({"left_field": left_col, "right_field": right_col})
        if all_resolved and resolved and len(resolved) == len(logical_pairs):
            return resolved

    # 默认业务键回退：两端绑定业务键列均可用时直接按业务键配对
    left_key = str(src_binding.get("business_key_col") or "").strip()
    right_key = str(tgt_binding.get("business_key_col") or "").strip()
    if not left_key or not right_key:
        return []
    left_lower = {str(name).lower(): str(name) for name in src_columns}
    right_lower = {str(name).lower(): str(name) for name in tgt_columns}
    left_col = left_lower.get(left_key.lower(), left_key if not left_lower else None)
    right_col = right_lower.get(
        right_key.lower(), right_key if not right_lower else None
    )
    if not left_col or not right_col:
        return []
    return [{"left_field": left_col, "right_field": right_col}]


def _delete_stale_derived_edges(
    conn: Any, relation_id: str, keep_pairs: set[tuple[str, str]]
) -> int:
    rows = conn.execute(
        "SELECT edge_id, left_obj_id, right_obj_id FROM meta_join_edge "
        "WHERE derived_from_entity_relation_id = %s",
        (relation_id,),
    ).fetchall()
    removed = 0
    for row in rows:
        pair = (str(row["left_obj_id"]), str(row["right_obj_id"]))
        if pair in keep_pairs:
            continue
        conn.execute("DELETE FROM meta_join_edge WHERE edge_id = %s", (row["edge_id"],))
        removed += 1
    return removed


def sync_derived_object_relations(relation_id: str) -> dict[str, Any]:
    """单轨关系派生同步：将实体关系幂等下沉到同库 meta_object_relation。

    - 仅遍历两端实体在同一物理数据源下挂载的对象，严禁派生跨数据源边；
    - 优先使用 physical_override_json 中该数据源的物理列覆盖配对；
    - 否则按逻辑关联键解析物理列，解析失败时回退实体业务键列；
    - 更新/删除实体关系时自动清理不再适用的派生边。
    """
    rel_id = str(relation_id or "").strip()
    conn = get_meta_conn()
    try:
        relation_row = conn.execute(
            _relation_select_sql("WHERE r.relation_id = %s "), (rel_id,)
        ).fetchone()
        if relation_row is None or not bool(relation_row.get("is_active", True)):
            removed = _delete_stale_derived_edges(conn, rel_id, set())
            conn.commit()
            return {
                "relation_id": rel_id,
                "derived_count": 0,
                "removed": removed,
                "edges": [],
            }

        relation = _row_to_relation(relation_row)
        source_id = str(relation["source_entity_id"])
        target_id = str(relation["target_entity_id"])
        entity_rows = conn.execute(
            "SELECT * FROM meta_entity WHERE entity_id IN (%s, %s)",
            (source_id, target_id),
        ).fetchall()
        entities = {str(row["entity_id"]): row for row in entity_rows}
        src_entity = entities.get(source_id)
        tgt_entity = entities.get(target_id)
        if src_entity is None or tgt_entity is None:
            removed = _delete_stale_derived_edges(conn, rel_id, set())
            conn.commit()
            return {
                "relation_id": rel_id,
                "derived_count": 0,
                "removed": removed,
                "edges": [],
            }

        binding_rows = conn.execute(
            "SELECT b.*, o.obj_id AS obj_id, o.obj_name AS object_name, "
            "       o.sql_template AS sql_template, o.status AS object_status, "
            "       o.datasource_id AS object_datasource_id "
            "FROM meta_entity_object_binding b "
            "JOIN meta_data_object o ON o.obj_id = b.object_id "
            "WHERE b.entity_id IN (%s, %s) "
            "ORDER BY b.entity_id, b.datasource_id, "
            "         CASE b.binding_role WHEN 'ANCHOR' THEN 0 "
            "              WHEN 'SNAPSHOT' THEN 1 ELSE 2 END, b.binding_id",
            (source_id, target_id),
        ).fetchall()

        buckets: dict[str, dict[str, list[dict[str, Any]]]] = {
            source_id: {},
            target_id: {},
        }
        for row in binding_rows:
            if str(row.get("object_status") or "").strip().upper() == "DELETED":
                continue
            owner = str(row["entity_id"])
            ds_id = str(
                row.get("datasource_id") or row.get("object_datasource_id") or "ds_default_pg"
            )
            item = {
                "binding": dict(row),
                "obj_id": str(row.get("obj_id") or row["object_id"]),
                "object_name": str(row.get("object_name") or ""),
                "sql_template": str(row.get("sql_template") or ""),
                "datasource_id": ds_id,
            }
            buckets.setdefault(owner, {}).setdefault(ds_id, []).append(item)

        column_cache: dict[str, tuple[dict[str, dict[str, str]], dict[str, str]]] = {}

        def _object_context(item: dict[str, Any]) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
            obj_id = item["obj_id"]
            if obj_id not in column_cache:
                obj_row = {
                    "obj_id": obj_id,
                    "datasource_id": item["datasource_id"],
                    "sql_template": item["sql_template"],
                }
                columns = _load_object_columns_safe(conn, obj_row)
                aliases = _load_pool_alias_map(conn, obj_id)
                column_cache[obj_id] = (columns, aliases)
            return column_cache[obj_id]

        desired: dict[tuple[str, str], dict[str, Any]] = {}
        src_ds_map = buckets.get(source_id, {})
        tgt_ds_map = buckets.get(target_id, {})
        common_ds_ids = sorted(set(src_ds_map) & set(tgt_ds_map))
        edge_label = str(relation["relation_label"] or "")[:64]
        for ds_id in common_ds_ids:
            for src_item in src_ds_map[ds_id]:
                src_columns, src_aliases = _object_context(src_item)
                for tgt_item in tgt_ds_map[ds_id]:
                    left_obj_id = src_item["obj_id"]
                    right_obj_id = tgt_item["obj_id"]
                    if left_obj_id == right_obj_id:
                        continue
                    tgt_columns, tgt_aliases = _object_context(tgt_item)
                    join_keys = _derive_pair_join_keys(
                        relation,
                        ds_id,
                        src_entity,
                        tgt_entity,
                        src_item["binding"],
                        tgt_item["binding"],
                        src_columns,
                        tgt_columns,
                        src_aliases,
                        tgt_aliases,
                    )
                    if not join_keys:
                        continue
                    desired[(left_obj_id, right_obj_id)] = {
                        "left_obj_id": left_obj_id,
                        "right_obj_id": right_obj_id,
                        "datasource_id": ds_id,
                        "cardinality": relation["cardinality"],
                        "join_type": relation["join_type"],
                        "join_keys": join_keys,
                        "relation_label": edge_label,
                        "time_align_mode": relation["time_align_mode"],
                        "description": (
                            f"由实体关系「{edge_label}」自动派生（{rel_id}）"
                        ),
                        "derived_from_entity_relation_id": rel_id,
                    }

        for edge in desired.values():
            conn.execute(
                "INSERT INTO meta_join_edge "
                "(left_obj_id, right_obj_id, cardinality, join_keys, description, "
                " relation_label, time_align_mode, route_priority, join_type, "
                " derived_from_entity_relation_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 'NORMAL', %s, %s) "
                "ON CONFLICT (left_obj_id, right_obj_id) DO UPDATE SET "
                "  cardinality = EXCLUDED.cardinality, "
                "  join_keys = EXCLUDED.join_keys, "
                "  description = EXCLUDED.description, "
                "  relation_label = EXCLUDED.relation_label, "
                "  time_align_mode = EXCLUDED.time_align_mode, "
                "  join_type = EXCLUDED.join_type, "
                "  derived_from_entity_relation_id = EXCLUDED.derived_from_entity_relation_id",
                (
                    edge["left_obj_id"],
                    edge["right_obj_id"],
                    edge["cardinality"],
                    Jsonb(edge["join_keys"]),
                    edge["description"],
                    edge["relation_label"],
                    edge["time_align_mode"],
                    edge["join_type"],
                    rel_id,
                ),
            )
        removed = _delete_stale_derived_edges(conn, rel_id, set(desired.keys()))
        conn.commit()
        return {
            "relation_id": rel_id,
            "derived_count": len(desired),
            "removed": removed,
            "edges": list(desired.values()),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# 兼容别名（供 Task 3/5 与同对实体多角色边场景复用）
list_entity_relations = list_relations


# ---------------------------------------------------------------------------
# 物理映射反查总览（按数据源 → 物理对象汇总实体绑定 / 语义字段 / 字典 / 孤立表）
# ---------------------------------------------------------------------------


def get_mapping_overview(datasource_id: str | None = None) -> dict[str, Any]:
    """按数据源分组的物理映射反查总览，自动标出未绑定任何实体的孤立对象。"""
    ds_filter = str(datasource_id).strip() if datasource_id not in (None, "") else None
    conn = get_meta_conn()
    try:
        ds_rows = conn.execute(
            "SELECT ds_id, ds_name, dialect FROM meta_datasource ORDER BY ds_id"
        ).fetchall()
        ds_info = {
            str(row["ds_id"]): {
                "ds_name": str(row.get("ds_name") or ""),
                "dialect": str(row.get("dialect") or ""),
            }
            for row in ds_rows
        }
        obj_rows = conn.execute(
            "SELECT o.obj_id, o.obj_name, o.table_name, o.datasource_id, "
            "       o.status, o.health_status "
            "FROM meta_data_object o ORDER BY o.datasource_id, o.obj_id"
        ).fetchall()
        binding_rows = conn.execute(
            "SELECT b.object_id, b.entity_id, b.binding_role, b.business_key_col, "
            "       e.entity_name "
            "FROM meta_entity_object_binding b "
            "LEFT JOIN meta_entity e ON e.entity_id = b.entity_id "
            "ORDER BY b.object_id, b.binding_role, b.binding_id"
        ).fetchall()
        mapping_field_rows = conn.execute(
            "SELECT pm.obj_id AS obj_id, pm.pool_id AS pool_id, fp.dict_id AS dict_id "
            "FROM meta_pool_mapping pm "
            "JOIN meta_field_pool fp ON fp.pool_id = pm.pool_id "
            "WHERE fp.status = 'ACTIVE'"
        ).fetchall()
        local_field_rows = conn.execute(
            "SELECT owner_object_id AS obj_id, pool_id, dict_id "
            "FROM meta_field_pool WHERE status = 'ACTIVE' "
            "AND scope_type = 'LOCAL_FIELD' AND owner_object_id IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()

    bindings_by_obj: dict[str, list[dict[str, str]]] = {}
    for row in binding_rows:
        bindings_by_obj.setdefault(str(row["object_id"]), []).append(
            {
                "entity_id": str(row["entity_id"]),
                "entity_name": str(row.get("entity_name") or ""),
                "binding_role": str(row.get("binding_role") or ""),
                "business_key_col": str(row.get("business_key_col") or ""),
            }
        )

    pools_by_obj: dict[str, set[str]] = {}
    dicts_by_obj: dict[str, set[str]] = {}
    for row in list(mapping_field_rows) + list(local_field_rows):
        obj_key = str(row.get("obj_id") or "")
        pool_id = str(row.get("pool_id") or "")
        if not obj_key or not pool_id:
            continue
        pools_by_obj.setdefault(obj_key, set()).add(pool_id)
        dict_id = row.get("dict_id")
        if dict_id:
            dicts_by_obj.setdefault(obj_key, set()).add(str(dict_id))

    groups: dict[str, dict[str, Any]] = {}
    group_ds_ids: list[str] = []
    for ds_id in sorted(ds_info):
        if ds_filter and ds_id != ds_filter:
            continue
        group_ds_ids.append(ds_id)
        groups[ds_id] = {
            "datasource_id": ds_id,
            "ds_name": ds_info[ds_id]["ds_name"],
            "dialect": ds_info[ds_id]["dialect"],
            "objects": [],
            "orphan_count": 0,
        }

    for row in obj_rows:
        ds_id = str(row.get("datasource_id") or "ds_default_pg")
        if ds_filter and ds_id != ds_filter:
            continue
        if ds_id not in groups:
            group_ds_ids.append(ds_id)
            groups[ds_id] = {
                "datasource_id": ds_id,
                "ds_name": "",
                "dialect": "",
                "objects": [],
                "orphan_count": 0,
            }
        obj_id = str(row["obj_id"])
        bound_entities = bindings_by_obj.get(obj_id, [])
        entry = {
            "obj_id": obj_id,
            "obj_name": str(row.get("obj_name") or ""),
            "table_name": str(row.get("table_name") or ""),
            "datasource_id": ds_id,
            "dialect": groups[ds_id]["dialect"],
            "health_status": str(row.get("health_status") or "UNKNOWN"),
            "semantic_field_count": len(pools_by_obj.get(obj_id, set())),
            "dictionary_count": len(dicts_by_obj.get(obj_id, set())),
            "bound_entities": bound_entities,
            "is_orphan": len(bound_entities) == 0,
        }
        groups[ds_id]["objects"].append(entry)
        if entry["is_orphan"]:
            groups[ds_id]["orphan_count"] += 1

    ordered_groups = [groups[ds_id] for ds_id in sorted(set(group_ds_ids))]
    total_objects = sum(len(group["objects"]) for group in ordered_groups)
    orphan_count = sum(group["orphan_count"] for group in ordered_groups)
    return {
        "total_objects": total_objects,
        "orphan_count": orphan_count,
        "datasources": ordered_groups,
    }
