"""Phase 7B 结果集字典反向中文回译器。

执行顺序红线：``masking_service`` 敏感列脱敏必须先于本模块执行，本模块只负责把
已脱敏结果集中绑定了 ``dict_id`` 的枚举列从物理码（如 ``BUY`` / ``1``）回译为业务
标准中文（如 ``买入``）；未命中字典项或 ``NULL`` 值安全原样保留，绝不抛异常。
"""

from __future__ import annotations

import logging
from typing import Any

from app.services import dictionary_service

logger = logging.getLogger(__name__)


def _normalize_columns_meta(columns_meta: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if isinstance(columns_meta, dict):
        if isinstance(columns_meta.get("columns"), list):
            return _normalize_columns_meta(columns_meta.get("columns"))
        for column, value in columns_meta.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("column", str(column))
                entries.append(item)
            elif isinstance(value, str) and value.strip():
                entries.append({"column": str(column), "dict_id": value.strip()})
    elif isinstance(columns_meta, (list, tuple)):
        for raw in columns_meta:
            if isinstance(raw, dict):
                entries.append(dict(raw))
            elif isinstance(raw, str) and raw.strip():
                entries.append({"column": raw.strip()})

    normalized: list[dict[str, Any]] = []
    for item in entries:
        column = str(
            item.get("column")
            or item.get("name")
            or item.get("alias")
            or ""
        ).strip()
        dict_id = str(item.get("dict_id") or "").strip()
        if not column or not dict_id:
            continue
        normalized.append(
            {
                "column": column,
                "dict_id": dict_id,
                "pool_id": str(item.get("pool_id") or "").strip(),
                "object_id": str(item.get("object_id") or "").strip() or None,
            }
        )
    return normalized


def translate_result_rows(
    rows: list[dict[str, Any]] | None,
    columns_meta: Any,
    datasource_id: str | None = None,
) -> list[dict[str, Any]]:
    """将结果集中绑定字典的枚举物理码列反向回译为业务标准中文。

    - 仅遍历 ``columns_meta`` 中声明确实绑定 ``dict_id`` 的列；
    - 使用 ``dictionary_service.to_display_label`` 按当前数据源/对象解析物理覆盖值；
    - ``NULL`` / 空值 / 未命中字典项 / 字典服务异常均原样保留，保证结果集永不因回译失败；
    - 返回逐行浅拷贝的新列表，不修改调用方传入的原始行对象。
    """
    source_rows = [dict(row) for row in (rows or []) if isinstance(row, dict)]
    if not source_rows:
        return []
    bindings = _normalize_columns_meta(columns_meta)
    if not bindings:
        return source_rows

    ds_id = str(datasource_id or "").strip() or None
    cache: dict[tuple[str, str, str, str], str] = {}

    def _translate(dict_id: str, raw_value: Any, object_id: str | None) -> Any:
        if raw_value is None:
            return raw_value
        if isinstance(raw_value, str) and not raw_value.strip():
            return raw_value
        raw_text = str(raw_value)
        cache_key = (dict_id, raw_text, ds_id or "", object_id or "")
        if cache_key in cache:
            return cache[cache_key]
        try:
            translated = dictionary_service.to_display_label(
                dict_id,
                raw_text,
                datasource_id=ds_id,
                object_id=object_id,
            )
        except Exception as exc:  # noqa: BLE001 - 回译失败安全原样保留
            logger.debug(
                "结果集字典回译失败，已原样保留（dict_id=%s value=%s）：%s",
                dict_id,
                raw_text,
                exc,
            )
            translated = raw_text
        cache[cache_key] = translated
        return translated

    result: list[dict[str, Any]] = []
    for row in source_rows:
        new_row = dict(row)
        for binding in bindings:
            column = binding["column"]
            if column not in new_row:
                continue
            new_row[column] = _translate(
                binding["dict_id"], new_row[column], binding.get("object_id")
            )
        result.append(new_row)
    return result


def translated_columns(columns_meta: Any) -> list[dict[str, str]]:
    """返回本次结果集中参与字典回译的列绑定摘要（供白盒口径展示）。"""
    return [
        {
            "column": item["column"],
            "dict_id": item["dict_id"],
            "pool_id": item["pool_id"],
        }
        for item in _normalize_columns_meta(columns_meta)
    ]


__all__ = [
    "translate_result_rows",
    "translated_columns",
]
