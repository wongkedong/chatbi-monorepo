"""Phase 7A 标准字典服务：字典 / 字典项 / 分源物理值覆盖 CRUD 与正反向翻译。

翻译优先级：object_id 覆盖值 > datasource_id 覆盖值 > default_physical_value。
"""

from __future__ import annotations

import json
from typing import Any

import psycopg
from fastapi import HTTPException

from app.db.database import get_meta_conn


class DictionaryNotFoundError(LookupError):
    """标准字典 / 字典项 / 物理值覆盖记录不存在（对应 HTTP 404）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 404
        self.detail = message


class DictionaryValidationError(HTTPException, ValueError):
    """标准字典校验失败（同时兼容 HTTP 400 与 ValueError 捕获）。"""

    def __init__(self, detail: str, status_code: int = 400) -> None:
        HTTPException.__init__(self, status_code=status_code, detail=detail)

    def __str__(self) -> str:
        return str(self.detail)


def _as_dict(payload: Any, exclude_unset: bool = False) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        return payload.model_dump(exclude_unset=exclude_unset)
    return dict(payload or {})


def _to_iso(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _normalize_synonyms(raw: Any) -> list[str]:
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


def _row_to_override(row: Any) -> dict[str, Any]:
    return {
        "override_id": int(row["override_id"]),
        "item_id": int(row["item_id"]),
        "datasource_id": str(row["datasource_id"]),
        "object_id": row.get("object_id"),
        "physical_value": str(row["physical_value"]),
        "created_at": _to_iso(row.get("created_at")),
    }


def _row_to_item(
    row: Any, overrides: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "item_id": int(row["item_id"]),
        "dict_id": row.get("dict_id"),
        "logical_code": str(row["logical_code"]),
        "display_label": str(row["display_label"]),
        "synonyms": [str(item) for item in (row.get("synonyms") or [])],
        "default_physical_value": str(row["default_physical_value"]),
        "overrides": overrides or [],
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _row_to_dictionary(
    row: Any, items: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "dict_id": str(row["dict_id"]),
        "dict_name": str(row.get("dict_name") or ""),
        "description": str(row.get("description") or ""),
        "items": items or [],
        "created_at": _to_iso(row.get("created_at")),
        "updated_at": _to_iso(row.get("updated_at")),
    }


def _load_overrides_by_item(
    conn: Any, item_ids: list[int]
) -> dict[int, list[dict[str, Any]]]:
    if not item_ids:
        return {}
    rows = conn.execute(
        "SELECT * FROM meta_dict_physical_override "
        "WHERE item_id = ANY(%s) ORDER BY item_id, override_id",
        (item_ids,),
    ).fetchall()
    result: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        result.setdefault(int(row["item_id"]), []).append(_row_to_override(row))
    return result


def _load_items(conn: Any, dict_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM meta_dictionary_item WHERE dict_id = %s ORDER BY item_id",
        (dict_id,),
    ).fetchall()
    overrides_map = _load_overrides_by_item(conn, [int(row["item_id"]) for row in rows])
    return [
        _row_to_item(row, overrides_map.get(int(row["item_id"]), []))
        for row in rows
    ]


# ---------------------------------------------------------------------------
# 字典 CRUD
# ---------------------------------------------------------------------------


def list_dictionaries() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        dict_rows = conn.execute(
            "SELECT * FROM meta_dictionary ORDER BY dict_id"
        ).fetchall()
        item_rows = conn.execute(
            "SELECT * FROM meta_dictionary_item ORDER BY dict_id, item_id"
        ).fetchall()
        overrides_map = _load_overrides_by_item(
            conn, [int(row["item_id"]) for row in item_rows]
        )
    finally:
        conn.close()
    items_by_dict: dict[str, list[dict[str, Any]]] = {}
    for row in item_rows:
        items_by_dict.setdefault(str(row["dict_id"]), []).append(
            _row_to_item(row, overrides_map.get(int(row["item_id"]), []))
        )
    return [
        _row_to_dictionary(row, items_by_dict.get(str(row["dict_id"]), []))
        for row in dict_rows
    ]


def get_dictionary(dict_id: str) -> dict[str, Any]:
    key = str(dict_id or "").strip()
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_dictionary WHERE dict_id = %s", (key,)
        ).fetchone()
        if row is None:
            raise DictionaryNotFoundError(f"标准字典不存在：{key}")
        return _row_to_dictionary(row, _load_items(conn, key))
    finally:
        conn.close()


def create_dictionary(payload: Any) -> dict[str, Any]:
    data = _as_dict(payload)
    dict_id = str(data.get("dict_id") or "").strip()
    dict_name = str(data.get("dict_name") or "").strip()
    if not dict_id:
        raise DictionaryValidationError("dict_id 不能为空")
    if not dict_name:
        raise DictionaryValidationError("dict_name 不能为空")
    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_dictionary WHERE dict_id = %s", (dict_id,)
        ).fetchone()
        if exists is not None:
            raise DictionaryValidationError(f"标准字典已存在：{dict_id}")
        conn.execute(
            "INSERT INTO meta_dictionary (dict_id, dict_name, description) "
            "VALUES (%s, %s, %s)",
            (dict_id, dict_name, str(data.get("description") or "")),
        )
        conn.commit()
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise DictionaryValidationError(f"标准字典保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_dictionary(dict_id)


def update_dictionary(dict_id: str, payload: Any) -> dict[str, Any]:
    key = str(dict_id or "").strip()
    data = _as_dict(payload, exclude_unset=True)
    updates: dict[str, Any] = {}
    if "dict_name" in data and data["dict_name"] is not None:
        name = str(data["dict_name"]).strip()
        if not name:
            raise DictionaryValidationError("dict_name 不能为空")
        updates["dict_name"] = name
    if "description" in data and data["description"] is not None:
        updates["description"] = str(data["description"])
    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_dictionary WHERE dict_id = %s", (key,)
        ).fetchone()
        if exists is None:
            raise DictionaryNotFoundError(f"标准字典不存在：{key}")
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            conn.execute(
                f"UPDATE meta_dictionary SET {set_clause}, updated_at = now() "
                "WHERE dict_id = %s",
                list(updates.values()) + [key],
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_dictionary(key)


def delete_dictionary(dict_id: str) -> None:
    key = str(dict_id or "").strip()
    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_dictionary WHERE dict_id = %s", (key,)
        ).fetchone()
        if exists is None:
            raise DictionaryNotFoundError(f"标准字典不存在：{key}")
        conn.execute("DELETE FROM meta_dictionary WHERE dict_id = %s", (key,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 字典项 CRUD
# ---------------------------------------------------------------------------


def list_items(dict_id: str) -> list[dict[str, Any]]:
    get_dictionary(dict_id)  # 校验字典存在
    conn = get_meta_conn()
    try:
        return _load_items(conn, dict_id)
    finally:
        conn.close()


def get_item(item_id: int, dict_id: str | None = None) -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_dictionary_item WHERE item_id = %s", (int(item_id),)
        ).fetchone()
        if row is None or (
            dict_id is not None and str(row["dict_id"]) != str(dict_id)
        ):
            raise DictionaryNotFoundError(f"字典项不存在：{item_id}")
        return _row_to_item(
            row, _load_overrides_by_item(conn, [int(row["item_id"])]).get(int(row["item_id"]), [])
        )
    finally:
        conn.close()


def create_item(dict_id: str, payload: Any) -> dict[str, Any]:
    key = str(dict_id or "").strip()
    data = _as_dict(payload)
    logical_code = str(data.get("logical_code") or "").strip()
    display_label = str(data.get("display_label") or "").strip()
    default_physical_value = str(data.get("default_physical_value") or "").strip()
    synonyms = _normalize_synonyms(data.get("synonyms"))
    if not logical_code:
        raise DictionaryValidationError("logical_code 不能为空")
    if not display_label:
        raise DictionaryValidationError("display_label 不能为空")
    if not default_physical_value:
        raise DictionaryValidationError("default_physical_value 不能为空")
    get_dictionary(key)
    conn = get_meta_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM meta_dictionary_item "
            "WHERE dict_id = %s AND logical_code = %s",
            (key, logical_code),
        ).fetchone()
        if exists is not None:
            raise DictionaryValidationError(
                f"字典 {key} 中已存在逻辑码：{logical_code}"
            )
        row = conn.execute(
            "INSERT INTO meta_dictionary_item "
            "(dict_id, logical_code, display_label, synonyms, default_physical_value) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING *",
            (key, logical_code, display_label, synonyms, default_physical_value),
        ).fetchone()
        conn.commit()
        return _row_to_item(row, [])
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise DictionaryValidationError(f"字典项保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_item(item_id: int, payload: Any, *, dict_id: str | None = None) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    updates: dict[str, Any] = {}
    if "logical_code" in data and data["logical_code"] is not None:
        code = str(data["logical_code"]).strip()
        if not code:
            raise DictionaryValidationError("logical_code 不能为空")
        updates["logical_code"] = code
    if "display_label" in data and data["display_label"] is not None:
        label = str(data["display_label"]).strip()
        if not label:
            raise DictionaryValidationError("display_label 不能为空")
        updates["display_label"] = label
    if "synonyms" in data and data["synonyms"] is not None:
        updates["synonyms"] = _normalize_synonyms(data["synonyms"])
    if "default_physical_value" in data and data["default_physical_value"] is not None:
        physical = str(data["default_physical_value"]).strip()
        if not physical:
            raise DictionaryValidationError("default_physical_value 不能为空")
        updates["default_physical_value"] = physical

    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_dictionary_item WHERE item_id = %s",
            (int(item_id),),
        ).fetchone()
        if existing is None or (
            dict_id is not None and str(existing["dict_id"]) != str(dict_id)
        ):
            raise DictionaryNotFoundError(f"字典项不存在：{item_id}")
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            conn.execute(
                f"UPDATE meta_dictionary_item SET {set_clause}, updated_at = now() "
                "WHERE item_id = %s",
                list(updates.values()) + [int(item_id)],
            )
            conn.commit()
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise DictionaryValidationError(f"字典项更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_item(int(item_id), dict_id)


def delete_item(item_id: int, *, dict_id: str | None = None) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT dict_id FROM meta_dictionary_item WHERE item_id = %s",
            (int(item_id),),
        ).fetchone()
        if existing is None or (
            dict_id is not None and str(existing["dict_id"]) != str(dict_id)
        ):
            raise DictionaryNotFoundError(f"字典项不存在：{item_id}")
        conn.execute(
            "DELETE FROM meta_dictionary_item WHERE item_id = %s",
            (int(item_id),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 分源 / 分对象物理值覆盖 CRUD
# ---------------------------------------------------------------------------


def list_overrides(item_id: int) -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM meta_dict_physical_override "
            "WHERE item_id = %s ORDER BY override_id",
            (int(item_id),),
        ).fetchall()
        return [_row_to_override(row) for row in rows]
    finally:
        conn.close()


def _assert_item(conn: Any, item_id: int, dict_id: str | None) -> Any:
    item = conn.execute(
        "SELECT * FROM meta_dictionary_item WHERE item_id = %s", (int(item_id),)
    ).fetchone()
    if item is None or (
        dict_id is not None and str(item["dict_id"]) != str(dict_id)
    ):
        raise DictionaryNotFoundError(f"字典项不存在：{item_id}")
    return item


def create_override(item_id: int, payload: Any, *, dict_id: str | None = None) -> dict[str, Any]:
    """新增（或按 item_id + datasource_id + object_id 幂等覆盖）分源物理值。"""
    data = _as_dict(payload)
    datasource_id = str(data.get("datasource_id") or "").strip()
    object_id_raw = data.get("object_id")
    object_id = (
        str(object_id_raw).strip() if object_id_raw not in (None, "") else None
    )
    physical_value = str(data.get("physical_value") or "").strip()
    if not datasource_id:
        raise DictionaryValidationError("datasource_id 不能为空")
    if not physical_value:
        raise DictionaryValidationError("physical_value 不能为空")
    conn = get_meta_conn()
    try:
        _assert_item(conn, item_id, dict_id)
        existing = conn.execute(
            "SELECT * FROM meta_dict_physical_override "
            "WHERE item_id = %s AND datasource_id = %s "
            "AND COALESCE(object_id, '') = COALESCE(%s::text, '')",
            (int(item_id), datasource_id, object_id),
        ).fetchone()
        if existing is not None:
            row = conn.execute(
                "UPDATE meta_dict_physical_override SET physical_value = %s "
                "WHERE override_id = %s RETURNING *",
                (physical_value, int(existing["override_id"])),
            ).fetchone()
        else:
            row = conn.execute(
                "INSERT INTO meta_dict_physical_override "
                "(item_id, datasource_id, object_id, physical_value) "
                "VALUES (%s, %s, %s, %s) RETURNING *",
                (int(item_id), datasource_id, object_id, physical_value),
            ).fetchone()
        conn.commit()
        return _row_to_override(row)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise DictionaryValidationError(f"物理值覆盖保存失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_override(
    override_id: int,
    payload: Any,
    *,
    item_id: int | None = None,
    dict_id: str | None = None,
) -> dict[str, Any]:
    data = _as_dict(payload, exclude_unset=True)
    updates: dict[str, Any] = {}
    if "datasource_id" in data and data["datasource_id"] is not None:
        ds = str(data["datasource_id"]).strip()
        if not ds:
            raise DictionaryValidationError("datasource_id 不能为空")
        updates["datasource_id"] = ds
    if "object_id" in data:
        obj = data["object_id"]
        updates["object_id"] = str(obj).strip() if obj not in (None, "") else None
    if "physical_value" in data and data["physical_value"] is not None:
        value = str(data["physical_value"]).strip()
        if not value:
            raise DictionaryValidationError("physical_value 不能为空")
        updates["physical_value"] = value
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_dict_physical_override WHERE override_id = %s",
            (int(override_id),),
        ).fetchone()
        if existing is None:
            raise DictionaryNotFoundError(f"物理值覆盖记录不存在：{override_id}")
        if item_id is not None and int(existing["item_id"]) != int(item_id):
            raise DictionaryNotFoundError(f"物理值覆盖记录不存在：{override_id}")
        if dict_id is not None:
            _assert_item(conn, int(existing["item_id"]), dict_id)
        if updates:
            set_clause = ", ".join(f"{column} = %s" for column in updates)
            row = conn.execute(
                f"UPDATE meta_dict_physical_override SET {set_clause} "
                "WHERE override_id = %s RETURNING *",
                list(updates.values()) + [int(override_id)],
            ).fetchone()
            conn.commit()
            return _row_to_override(row)
        return _row_to_override(existing)
    except psycopg.IntegrityError as exc:
        conn.rollback()
        raise DictionaryValidationError(f"物理值覆盖更新失败：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_override(
    override_id: int,
    *,
    item_id: int | None = None,
    dict_id: str | None = None,
) -> None:
    conn = get_meta_conn()
    try:
        existing = conn.execute(
            "SELECT * FROM meta_dict_physical_override WHERE override_id = %s",
            (int(override_id),),
        ).fetchone()
        if existing is None:
            raise DictionaryNotFoundError(f"物理值覆盖记录不存在：{override_id}")
        if item_id is not None and int(existing["item_id"]) != int(item_id):
            raise DictionaryNotFoundError(f"物理值覆盖记录不存在：{override_id}")
        if dict_id is not None:
            _assert_item(conn, int(existing["item_id"]), dict_id)
        conn.execute(
            "DELETE FROM meta_dict_physical_override WHERE override_id = %s",
            (int(override_id),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 核心翻译辅助（同步复用于 Phase 7B）
# ---------------------------------------------------------------------------


def _resolve_physical_for_item(
    item: dict[str, Any],
    datasource_id: str | None,
    object_id: str | None,
) -> str:
    overrides = list(item.get("overrides") or [])
    # 1) object_id 覆盖值优先
    if object_id:
        for override in overrides:
            if override.get("object_id") == object_id:
                if not datasource_id or override.get("datasource_id") == datasource_id:
                    return str(override["physical_value"])
    # 2) datasource_id 覆盖值（object_id 为空）
    if datasource_id:
        for override in overrides:
            if (
                not override.get("object_id")
                and override.get("datasource_id") == datasource_id
            ):
                return str(override["physical_value"])
    # 3) 默认物理值
    return str(item.get("default_physical_value") or "")


def to_physical_value(
    dict_id: str,
    logical_code: str,
    datasource_id: str | None = None,
    object_id: str | None = None,
) -> str:
    """逻辑码 -> 物理值：object_id 覆盖 > datasource_id 覆盖 > 默认物理值。"""
    key = str(dict_id or "").strip()
    code = str(logical_code or "").strip()
    conn = get_meta_conn()
    try:
        item_row = conn.execute(
            "SELECT * FROM meta_dictionary_item "
            "WHERE dict_id = %s AND UPPER(logical_code) = UPPER(%s)",
            (key, code),
        ).fetchone()
        if item_row is None:
            raise DictionaryNotFoundError(
                f"字典 {key} 中不存在逻辑码：{logical_code}"
            )
        overrides = _load_overrides_by_item(conn, [int(item_row["item_id"])]).get(
            int(item_row["item_id"]), []
        )
    finally:
        conn.close()
    item = _row_to_item(item_row, overrides)
    return _resolve_physical_for_item(
        item,
        str(datasource_id).strip() if datasource_id not in (None, "") else None,
        str(object_id).strip() if object_id not in (None, "") else None,
    )


def _reverse_lookup_item(
    items: list[dict[str, Any]],
    physical_value: str,
    datasource_id: str | None,
    object_id: str | None,
) -> dict[str, Any] | None:
    target = str(physical_value or "").strip()
    if not target:
        return None
    # 1) 按当前数据源/对象解析后的物理值匹配
    for item in items:
        if _resolve_physical_for_item(item, datasource_id, object_id) == target:
            return item
    # 2) 逻辑码直接匹配（如 mysql 覆盖后仍可回译 BUY）
    upper_target = target.upper()
    for item in items:
        if str(item.get("logical_code") or "").strip().upper() == upper_target:
            return item
    # 3) 任意覆盖值兜底匹配（未指定数据源时仍可反向翻译）
    for item in items:
        for override in item.get("overrides") or []:
            if str(override.get("physical_value") or "") == target:
                return item
    return None


def to_display_label(
    dict_id: str,
    physical_value: str,
    datasource_id: str | None = None,
    object_id: str | None = None,
) -> str:
    """物理码 -> 业务标准中文；未命中时安全原样返回。"""
    key = str(dict_id or "").strip()
    original = str(physical_value) if physical_value is not None else ""
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM meta_dictionary WHERE dict_id = %s", (key,)
        ).fetchone()
        if row is None:
            return original
        items = _load_items(conn, key)
    finally:
        conn.close()
    matched = _reverse_lookup_item(
        items,
        original,
        str(datasource_id).strip() if datasource_id not in (None, "") else None,
        str(object_id).strip() if object_id not in (None, "") else None,
    )
    if matched is None:
        return original
    return str(matched.get("display_label") or original)


def preview_translation(
    dict_id: str,
    text_or_code: str,
    datasource_id: str | None = None,
    object_id: str | None = None,
) -> dict[str, Any]:
    """字典台正反向翻译实时预览。"""
    key = str(dict_id or "").strip()
    text = str(text_or_code or "").strip()
    ds = str(datasource_id).strip() if datasource_id not in (None, "") else None
    obj = str(object_id).strip() if object_id not in (None, "") else None
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM meta_dictionary WHERE dict_id = %s", (key,)
        ).fetchone()
        if row is None:
            raise DictionaryNotFoundError(f"标准字典不存在：{key}")
        items = _load_items(conn, key)
    finally:
        conn.close()

    # 正向：逻辑码 / 标准中文 / 同义词 -> 物理值
    logical_match: dict[str, Any] | None = None
    for item in items:
        if str(item.get("logical_code") or "").strip().upper() == text.upper():
            logical_match = item
            break
    if logical_match is None:
        for item in items:
            if str(item.get("display_label") or "").strip() == text:
                logical_match = item
                break
    if logical_match is None:
        for item in items:
            if text in [str(word) for word in item.get("synonyms") or []]:
                logical_match = item
                break
    if logical_match is not None:
        physical = _resolve_physical_for_item(logical_match, ds, obj)
        return {
            "dict_id": key,
            "input_text": text,
            "direction": "LOGICAL_TO_PHYSICAL",
            "matched": True,
            "logical_code": str(logical_match.get("logical_code") or ""),
            "display_label": str(logical_match.get("display_label") or ""),
            "physical_value": physical,
            "candidates": [physical],
        }

    # 反向：物理值 -> 标准中文
    reverse_match = _reverse_lookup_item(items, text, ds, obj)
    if reverse_match is not None:
        return {
            "dict_id": key,
            "input_text": text,
            "direction": "PHYSICAL_TO_LOGICAL",
            "matched": True,
            "logical_code": str(reverse_match.get("logical_code") or ""),
            "display_label": str(reverse_match.get("display_label") or ""),
            "physical_value": text,
            "candidates": [str(reverse_match.get("display_label") or "")],
        }

    return {
        "dict_id": key,
        "input_text": text,
        "direction": "UNKNOWN",
        "matched": False,
        "logical_code": None,
        "display_label": None,
        "physical_value": text,
        "candidates": [],
    }


__all__ = [
    "DictionaryNotFoundError",
    "DictionaryValidationError",
    "list_dictionaries",
    "get_dictionary",
    "create_dictionary",
    "update_dictionary",
    "delete_dictionary",
    "list_items",
    "get_item",
    "create_item",
    "update_item",
    "delete_item",
    "list_overrides",
    "create_override",
    "update_override",
    "delete_override",
    "to_physical_value",
    "to_display_label",
    "preview_translation",
]
