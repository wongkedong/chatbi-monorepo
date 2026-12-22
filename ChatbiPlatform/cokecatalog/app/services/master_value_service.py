"""Phase 7A 主数据值索引与企业别名服务。

- ``meta_master_value_source``：实体 + 物理对象 + 值列 + 可绑定角色语义字段；
- ``meta_master_alias``：企业简称/别名 -> 规范值（支持批量导入与幂等 upsert）；
- ``sync_master_source_to_es``：通过 ``ds_manager`` 只读拉取去重值，合并别名后写入
  ES 实体值索引（``chatbi_master_value_<entity_id>``），并回写 ``last_synced_at``。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

import psycopg
from fastapi import HTTPException

from app.config import get_settings
from app.db import ds_manager
from app.db.database import get_meta_conn

logger = logging.getLogger(__name__)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MASTER_INDEX_PREFIX = "chatbi_master_value_"
_MAX_SYNC_VALUES = 5000


class MasterValueNotFoundError(LookupError):
    """主数据值源 / 别名记录不存在（对应 HTTP 404）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 404
        self.detail = message


class MasterValueValidationError(HTTPException, ValueError):
    """主数据值源 / 别名校验失败（对应 HTTP 400）。"""

    def __init__(self, detail: str, status_code: int = 400) -> None:
        HTTPException.__init__(self, status_code=status_code, detail=detail)

    def __str__(self) -> str:
        return str(self.detail)


class MasterValueSyncError(RuntimeError):
    """主数据 ES 同步失败（对应 HTTP 502）。"""


def _as_dict(payload: Any, exclude_unset: bool = False) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        return payload.model_dump(exclude_unset=exclude_unset)
    return dict(payload or {})


def _to_iso(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _normalize_str_list(raw: Any) -> list[str]:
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
            else:
                raw = [text]
        except json.JSONDecodeError:
            raw = [item for item in text.replace("，", ",").split(",")]
    if not isinstance(raw, (list, tuple, set)):
        return []
    result: list[str] = []
    for item in raw:
        word = str(item).strip()
        if word and word not in result:
            result.append(word)
    return result


def _row_to_source(row: Any) -> dict[str, Any]:
    return {
        "source_id": str(row["source_id"]),
        "entity_id": str(row["entity_id"]),
        "object_id": str(row["object_id"]),
        "value_col": str(row["value_col"]),
        "role_pool_ids": [str(item) for item in (row.get("role_pool_ids") or [])],
        "last_synced_at": _to_iso(row.get("last_synced_at")),
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _row_to_alias(row: Any) -> dict[str, Any]:
    return {
        "alias_id": int(row["alias_id"]),
        "entity_id": str(row["entity_id"]),
        "alias_text": str(row["alias_text"]),
        "canonical_value": str(row["canonical_value"]),
        "created_at": _to_iso(row.get("created_at")),
    }


# ---------------------------------------------------------------------------
# 主数据值源 CRUD
# ---------------------------------------------------------------------------


def list_sources(entity_id: str | None = None) -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        if entity_id:
            rows = conn.execute(
                "SELECT * FROM meta_master_value_source WHERE entity_id = %s "
                "ORDER BY source_id",
                (entity_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM meta_master_value_source ORDER BY source_id"
            ).fetchall()
        return [_row_to_source(row) for row in rows]
    finally:
        conn.close()


def get_source(source_id: str) -> dict[str, Any]:
    key = str(source_id or "").strip()
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_master_value_source WHERE source_id = %s", (key,)
        ).fetchone()
        if row is None:
            raise MasterValueNotFoundError(f"主数据值源不存在：{key}")
        return _row_to_source(row)
    finally:
        conn.close()


def _validate_object_and_column(conn: Any, object_id: str, value_col: str) -> None:
    obj = conn.execute(
        "SELECT obj_id, sql_template, datasource_id, status "
        "FROM meta_data_object WHERE obj_id = %s",
        (object_id,),
    ).fetchone()
    if obj is None or str(obj.get("status") or "").upper() == "DELETED":
        raise MasterValueValidationError(f"物理数据对象不存在或已删除：{object_id}")
    if not _IDENTIFIER_RE.match(value_col):
        raise MasterValueValidationError(
            f"值列 {value_col} 不是合法的物理列名"
        )
    # 数据源可达时校验值列确为对象输出列；数据源不可达不阻断源配置保存
    try:
        schema = ds_manager.inspect_object_schema(
            str(obj.get("datasource_id") or "ds_default_pg"),
            str(obj.get("sql_template") or ""),
            timeout_sec=5,
        )
    except Exception:  # noqa: BLE001
        schema = {"success": False}
    if schema.get("success"):
        columns = {
            str(item.get("name") or "").lower()
            for item in schema.get("columns") or []
        }
        if value_col.lower() not in columns:
            raise MasterValueValidationError(
                f"物理对象 {object_id} 不包含值列 {value_col}"
            )


def create_source(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    source_id = str(data.get("source_id") or "").strip()
    entity_id = str(data.get("entity_id") or "").strip()
    object_id = str(data.get("object_id") or "").strip()
    value_col = str(data.get("value_col") or "").strip()
    role_pool_ids = _normalize_str_list(data.get("role_pool_ids"))
    if not source_id:
        raise MasterValueValidationError("source_id 不能为空")
    if not entity_id:
        raise MasterValueValidationError("entity_id 不能为空")
    if not object_id:
        raise MasterValueValidationError("object_id 不能为空")
    if not value_col:
        raise MasterValueValidationError("value_col 不能为空")
    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_master_value_source WHERE source_id = %s",
            (source_id,),
        ).fetchone()
        if exists is not None:
            raise MasterValueValidationError(f"主数据值源已存在：{source_id}")
        entity = conn.execute(
            "SELECT 1 FROM meta_entity WHERE entity_id = %s", (entity_id,)
        ).fetchone()
        if entity is None:
            raise MasterValueValidationError(f"业务实体不存在：{entity_id}")
        _validate_object_and_column(conn, object_id, value_col)
        row = conn.execute(
            "INSERT INTO meta_master_value_source "
            "(source_id, entity_id, object_id, value_col, role_pool_ids) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING *",
            (source_id, entity_id, object_id, value_col, role_pool_ids),
        ).fetchone()
        conn.commit()
        return _row_to_source(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MasterValueValidationError(f"主数据值源保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_source(source_id: str, payload: Any) -> dict[str, Any]:
    key = str(source_id or "").strip()
    data = _as_dict(payload, exclude_unset=True)
    updates: dict[str, Any] = {}
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_master_value_source WHERE source_id = %s", (key,)
        ).fetchone()
        if existing is None:
            raise MasterValueNotFoundError(f"主数据值源不存在：{key}")

        if "object_id" in data and data["object_id"] is not None:
            object_id = str(data["object_id"]).strip()
            if not object_id:
                raise MasterValueValidationError("object_id 不能为空")
            updates["object_id"] = object_id
        if "value_col" in data and data["value_col"] is not None:
            value_col = str(data["value_col"]).strip()
            if not value_col:
                raise MasterValueValidationError("value_col 不能为空")
            updates["value_col"] = value_col
        if "role_pool_ids" in data and data["role_pool_ids"] is not None:
            updates["role_pool_ids"] = _normalize_str_list(data["role_pool_ids"])
        if "object_id" in updates or "value_col" in updates:
            effective_obj = updates.get("object_id", existing["object_id"])
            effective_col = updates.get("value_col", existing["value_col"])
            _validate_object_and_column(conn, str(effective_obj), str(effective_col))

        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            row = conn.execute(
                f"UPDATE meta_master_value_source SET {set_clause}, "
                "updated_at = now() WHERE source_id = %s RETURNING *",
                list(updates.values()) + [key],
            ).fetchone()
            conn.commit()
            return _row_to_source(row)
        return _row_to_source(existing)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MasterValueValidationError(f"主数据值源更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_source(source_id: str) -> None:
    key = str(source_id or "").strip()
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_master_value_source WHERE source_id = %s", (key,)
        ).fetchone()
        if existing is None:
            raise MasterValueNotFoundError(f"主数据值源不存在：{key}")
        conn.execute(
            "DELETE FROM meta_master_value_source WHERE source_id = %s", (key,)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 企业别名 CRUD 与批量导入
# ---------------------------------------------------------------------------


def list_aliases(entity_id: str | None = None) -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        if entity_id:
            rows = conn.execute(
                "SELECT * FROM meta_master_alias WHERE entity_id = %s "
                "ORDER BY entity_id, alias_id",
                (entity_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM meta_master_alias ORDER BY entity_id, alias_id"
            ).fetchall()
        return [_row_to_alias(row) for row in rows]
    finally:
        conn.close()


def _assert_entity_exists(conn: Any, entity_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM meta_entity WHERE entity_id = %s", (entity_id,)
    ).fetchone()
    if row is None:
        raise MasterValueValidationError(f"业务实体不存在：{entity_id}")


def upsert_alias(entity_id: str, alias_text: str, canonical_value: str) -> dict[str, Any]:
    """按 (entity_id, alias_text) 幂等写入企业别名。"""
    ent = str(entity_id or "").strip()
    alias = str(alias_text or "").strip()
    canonical = str(canonical_value or "").strip()
    if not ent:
        raise MasterValueValidationError("entity_id 不能为空")
    if not alias:
        raise MasterValueValidationError("alias_text 不能为空")
    if not canonical:
        raise MasterValueValidationError("canonical_value 不能为空")
    conn = get_meta_conn()
    try:
        _assert_entity_exists(conn, ent)
        row = conn.execute(
            "INSERT INTO meta_master_alias (entity_id, alias_text, canonical_value) "
            "VALUES (%s, %s, %s) "
            "ON CONFLICT (entity_id, alias_text) DO UPDATE SET "
            "canonical_value = EXCLUDED.canonical_value RETURNING *",
            (ent, alias, canonical),
        ).fetchone()
        conn.commit()
        return _row_to_alias(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MasterValueValidationError(f"企业别名保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_alias(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    return upsert_alias(
        data.get("entity_id") or "ent_org",
        data.get("alias_text"),
        data.get("canonical_value"),
    )


def update_alias(alias_id: int, payload: Any) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    updates: dict[str, Any] = {}
    if "alias_text" in data and data["alias_text"] is not None:
        alias = str(data["alias_text"]).strip()
        if not alias:
            raise MasterValueValidationError("alias_text 不能为空")
        updates["alias_text"] = alias
    if "canonical_value" in data and data["canonical_value"] is not None:
        canonical = str(data["canonical_value"]).strip()
        if not canonical:
            raise MasterValueValidationError("canonical_value 不能为空")
        updates["canonical_value"] = canonical
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_master_alias WHERE alias_id = %s", (int(alias_id),)
        ).fetchone()
        if existing is None:
            raise MasterValueNotFoundError(f"企业别名不存在：{alias_id}")
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            row = conn.execute(
                f"UPDATE meta_master_alias SET {set_clause} "
                "WHERE alias_id = %s RETURNING *",
                list(updates.values()) + [int(alias_id)],
            ).fetchone()
            conn.commit()
            return _row_to_alias(row)
        return _row_to_alias(existing)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MasterValueValidationError(f"企业别名更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_alias(alias_id: int) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT 1 FROM meta_master_alias WHERE alias_id = %s", (int(alias_id),)
        ).fetchone()
        if existing is None:
            raise MasterValueNotFoundError(f"企业别名不存在：{alias_id}")
        conn.execute(
            "DELETE FROM meta_master_alias WHERE alias_id = %s", (int(alias_id),)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _parse_alias_line(line: str) -> tuple[str, str] | None:
    text = str(line or "").strip()
    if not text:
        return None
    for sep in ("->", "=>", "|", "\t", ",", "，", ":"):
        if sep in text:
            left, right = text.split(sep, 1)
            left, right = left.strip(), right.strip()
            if left and right:
                return left, right
    return None


def _parse_batch_items(data: dict[str, Any]) -> list[tuple[str, str]]:
    raw: Any = None
    for key in ("items", "aliases", "records", "data", "list"):
        if data.get(key) is not None:
            raw = data.get(key)
            break
    if raw is None:
        for key in ("text", "batch_text", "raw_text"):
            if data.get(key):
                raw = data.get(key)
                break
    if raw is None and data.get("alias_text"):
        return [
            (
                str(data.get("alias_text")).strip(),
                str(data.get("canonical_value")).strip(),
            )
        ]
    pairs: list[tuple[str, str]] = []
    if isinstance(raw, str):
        for line in raw.splitlines():
            parsed = _parse_alias_line(line)
            if parsed:
                pairs.append(parsed)
        return pairs
    if isinstance(raw, dict):
        for alias, canonical in raw.items():
            if isinstance(canonical, dict):
                canonical = canonical.get("canonical_value") or canonical.get("canonical")
            pairs.append((str(alias).strip(), str(canonical or "").strip()))
        return pairs
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str):
                parsed = _parse_alias_line(item)
                if parsed:
                    pairs.append(parsed)
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                pairs.append((str(item[0]).strip(), str(item[1]).strip()))
            elif isinstance(item, dict):
                alias = (
                    item.get("alias_text")
                    or item.get("alias")
                    or item.get("name")
                )
                canonical = (
                    item.get("canonical_value")
                    or item.get("canonical")
                    or item.get("value")
                )
                pairs.append((str(alias or "").strip(), str(canonical or "").strip()))
    return pairs


def batch_import_aliases(payload: Any) -> dict[str, Any]:
    """批量导入 alias_text -> canonical_value（支持 items/aliases 映射/文本行）。"""
    data = (
        payload.model_dump()
        if hasattr(payload, "model_dump")
        else dict(payload or {})
    )
    entity_id = str(data.get("entity_id") or "ent_org").strip() or "ent_org"
    pairs = _parse_batch_items(data)
    cleaned: dict[str, str] = {}
    for alias, canonical in pairs:
        alias_text = str(alias or "").strip()
        canonical_value = str(canonical or "").strip()
        if not alias_text or not canonical_value:
            continue
        cleaned[alias_text] = canonical_value
    if not cleaned:
        raise MasterValueValidationError(
            "未解析到有效的别名映射（需提供 items / aliases / 文本行）"
        )
    conn = get_meta_conn()
    try:
        _assert_entity_exists(conn, entity_id)
        imported: list[dict[str, Any]] = []
        for alias_text, canonical_value in cleaned.items():
            row = conn.execute(
                "INSERT INTO meta_master_alias (entity_id, alias_text, canonical_value) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (entity_id, alias_text) DO UPDATE SET "
                "canonical_value = EXCLUDED.canonical_value RETURNING *",
                (entity_id, alias_text, canonical_value),
            ).fetchone()
            imported.append(_row_to_alias(row))
        conn.commit()
        total = conn.execute(
            "SELECT COUNT(*) AS cnt FROM meta_master_alias WHERE entity_id = %s",
            (entity_id,),
        ).fetchone()["cnt"]
        return {
            "success": True,
            "entity_id": entity_id,
            "imported_count": len(imported),
            "count": len(imported),
            "total": int(total),
            "items": imported,
        }
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise MasterValueValidationError(f"企业别名批量导入失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 主数据 ES 同步
# ---------------------------------------------------------------------------


def _sanitize_index_suffix(value: str) -> str:
    suffix = re.sub(r"[^a-z0-9_]+", "_", str(value or "").strip().lower())
    suffix = suffix.strip("_")
    if not suffix:
        suffix = "default"
    return suffix


def master_value_index_name(entity_id: str) -> str:
    return f"{_MASTER_INDEX_PREFIX}{_sanitize_index_suffix(entity_id)}"


def _quote_identifier(col: str, dialect: str) -> str:
    if not _IDENTIFIER_RE.match(col):
        raise MasterValueValidationError(f"值列 {col} 不是合法的物理列名")
    if dialect == "mysql":
        return f"`{col}`"
    return f'"{col}"'


def _fetch_distinct_values(object_row: Any, value_col: str) -> list[str]:
    ds_id = str(object_row.get("datasource_id") or "ds_default_pg")
    sql_template = str(object_row.get("sql_template") or "").strip().rstrip(";").strip()
    if not sql_template:
        raise MasterValueSyncError("数据对象 sql_template 为空，无法拉取主数据值")
    try:
        cfg = ds_manager.load_datasource_config(ds_id)
        dialect = str(cfg.dialect or "postgres").lower()
    except Exception as exc:  # noqa: BLE001
        raise MasterValueSyncError(f"加载数据源 {ds_id} 失败：{exc}") from exc
    qcol = _quote_identifier(value_col, dialect)
    sql = (
        f"SELECT DISTINCT {qcol} AS entity_value FROM ({sql_template}) AS _mv_src "
        f"WHERE {qcol} IS NOT NULL LIMIT {_MAX_SYNC_VALUES}"
    )
    try:
        _columns, rows = ds_manager.execute_readonly_query(ds_id, sql, timeout_sec=15)
    except Exception as exc:  # noqa: BLE001
        raise MasterValueSyncError(
            f"从数据源 {ds_id} 拉取列 {value_col} 去重值失败：{exc}"
        ) from exc
    values: list[str] = []
    seen: set[str] = set()
    for row in rows:
        raw = None
        if isinstance(row, dict):
            raw = row.get("entity_value")
            if raw is None and row:
                raw = next(iter(row.values()))
        if raw is None:
            continue
        text = str(raw).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        values.append(text)
    return values


def _create_es_client() -> Any:
    from elasticsearch import Elasticsearch

    settings = get_settings()
    url = (settings.ELASTICSEARCH_URL or "http://127.0.0.1:9200").strip()
    return Elasticsearch(hosts=[url], request_timeout=15.0, max_retries=1)


def sync_master_source_to_es(source_id: str) -> dict[str, Any]:
    """只读拉取源列去重值，合并企业别名后写入 ES 实体值索引并回写同步时间。"""
    key = str(source_id or "").strip()
    conn = get_meta_conn()
    try:
        source_row = conn.execute(
            "SELECT * FROM meta_master_value_source WHERE source_id = %s", (key,)
        ).fetchone()
        if source_row is None:
            raise MasterValueNotFoundError(f"主数据值源不存在：{key}")
        object_row = conn.execute(
            "SELECT * FROM meta_data_object WHERE obj_id = %s",
            (str(source_row["object_id"]),),
        ).fetchone()
        if object_row is None:
            raise MasterValueSyncError(
                f"主数据值源关联的物理对象不存在：{source_row['object_id']}"
            )
        alias_rows = conn.execute(
            "SELECT alias_text, canonical_value FROM meta_master_alias "
            "WHERE entity_id = %s ORDER BY alias_id",
            (str(source_row["entity_id"]),),
        ).fetchall()
    finally:
        conn.close()

    entity_id = str(source_row["entity_id"])
    value_col = str(source_row["value_col"])
    role_pool_ids = [str(item) for item in (source_row.get("role_pool_ids") or [])]

    db_values = _fetch_distinct_values(object_row, value_col)
    aliases_by_canonical: dict[str, list[str]] = {}
    for alias_row in alias_rows:
        canonical = str(alias_row["canonical_value"]).strip()
        alias_text = str(alias_row["alias_text"]).strip()
        if not canonical or not alias_text or alias_text == canonical:
            continue
        bucket = aliases_by_canonical.setdefault(canonical, [])
        if alias_text not in bucket:
            bucket.append(alias_text)

    # 合并库内去重值与别名规范值，确保仅存在于别名表的简称也可被检索
    all_canonicals: list[str] = []
    seen: set[str] = set()
    for value in [*db_values, *aliases_by_canonical.keys()]:
        if value in seen:
            continue
        seen.add(value)
        all_canonicals.append(value)

    index_name = master_value_index_name(entity_id)
    client = _create_es_client()
    try:
        if client.indices.exists(index=index_name):
            client.indices.delete(index=index_name, ignore_unavailable=True)
        client.indices.create(
            index=index_name,
            settings={"number_of_shards": 1, "number_of_replicas": 0},
            mappings={
                "properties": {
                    "code": {"type": "keyword"},
                    "name": {"type": "keyword"},
                    "value": {"type": "keyword"},
                    "canonical_value": {"type": "keyword"},
                    "aliases": {"type": "keyword"},
                    "entity_id": {"type": "keyword"},
                    "source_id": {"type": "keyword"},
                    "value_col": {"type": "keyword"},
                    "role_pool_ids": {"type": "keyword"},
                }
            },
        )
        operations: list[dict[str, Any]] = []
        alias_count = 0
        for canonical in all_canonicals:
            aliases = sorted(
                {
                    alias
                    for alias in aliases_by_canonical.get(canonical, [])
                    if alias and alias != canonical
                }
            )
            alias_count += len(aliases)
            doc_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
            document = {
                "code": canonical,
                "name": canonical,
                "value": canonical,
                "canonical_value": canonical,
                "aliases": aliases,
                "entity_id": entity_id,
                "source_id": key,
                "value_col": value_col,
                "role_pool_ids": role_pool_ids,
            }
            operations.append({"index": {"_index": index_name, "_id": doc_id}})
            operations.append(document)
        if operations:
            response = client.bulk(operations=operations)
            body = getattr(response, "body", response)
            if isinstance(body, dict) and body.get("errors"):
                raise MasterValueSyncError(f"ES 实体值索引批量写入失败：{body}")
        client.indices.refresh(index=index_name)
    except MasterValueSyncError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MasterValueSyncError(f"写入 ES 实体值索引失败：{exc}") from exc
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass

    conn = get_meta_conn()
    try:
        updated_row = conn.execute(
            "UPDATE meta_master_value_source SET last_synced_at = now(), "
            "updated_at = now() WHERE source_id = %s RETURNING *",
            (key,),
        ).fetchone()
        if updated_row is None:
            raise MasterValueNotFoundError(f"主数据值源不存在：{key}")
        conn.commit()
        result = _row_to_source(updated_row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        **result,
        "success": True,
        "status": "SYNCED",
        "index_name": index_name,
        "indexed_count": len(all_canonicals),
        "value_count": len(db_values),
        "alias_count": alias_count,
    }


__all__ = [
    "MasterValueNotFoundError",
    "MasterValueValidationError",
    "MasterValueSyncError",
    "list_sources",
    "get_source",
    "create_source",
    "update_source",
    "delete_source",
    "list_aliases",
    "upsert_alias",
    "create_alias",
    "update_alias",
    "delete_alias",
    "batch_import_aliases",
    "sync_master_source_to_es",
    "master_value_index_name",
]
