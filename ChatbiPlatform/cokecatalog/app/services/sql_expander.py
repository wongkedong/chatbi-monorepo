"""禁 ``SELECT *`` AST 拦截与三方言带列注释展开引擎。

- ``detect_select_star(sql, dialect)``：遍历最外层及子查询 SELECT 投影，
  检测 ``SELECT *`` 与 ``t.*``（不误伤 ``COUNT(*)``）；
- ``inspect_and_expand_sql(ds_id, sql)``：通过 ``ds_manager.inspect_object_schema``
  干跑获取真实输出列与归一化类型，抽取底层物理表原生列注释，将星号投影
  自动展开为显式列并追加标准 ``/*字段注释*/``；显式 SQL 则提取其自带
  ``/*块注释*/`` / ``-- 行注释`` 并返回完整列元信息。
"""

from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp

from app.db import ds_manager

_DIALECT_MAP = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "pg": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "clickhouse": "clickhouse",
    "ch": "clickhouse",
}


class SqlExpandError(RuntimeError):
    """SQL 展开引擎异常基类。"""


class SqlExpandValidationError(SqlExpandError, ValueError):
    """SQL 语法、干跑或展开参数非法。"""


class SqlExpandNotFoundError(SqlExpandError, LookupError):
    """数据源不存在。"""


def _normalize_dialect(dialect: str | None) -> str:
    raw = str(dialect or "postgres").strip().lower()
    return _DIALECT_MAP.get(raw, "postgres")


def _normalize_comment_text(text: Any) -> str:
    value = str(text or "").strip()
    value = re.sub(r"^\*+\s*", "", value).strip()
    value = re.sub(r"\s*\*+$", "", value).strip()
    return value


def _normalize_comment_spacing(sql: str) -> str:
    return re.sub(r"/\*\s*(.*?)\s*\*/", r"/*\1*/", str(sql or ""))


def _contains_projection_star(node: Any) -> bool:
    if isinstance(node, exp.Star):
        return True
    if isinstance(node, exp.Column) and isinstance(node.this, exp.Star):
        return True
    if isinstance(node, exp.Count):
        # COUNT(*) 属于聚合函数而非全表通配投影
        return False
    if isinstance(node, exp.Expression):
        return any(
            _contains_projection_star(child) for child in node.iter_expressions()
        )
    return False


def _tree_has_select_star(tree: exp.Expression) -> bool:
    for select in tree.find_all(exp.Select):
        for projection in select.expressions:
            if _contains_projection_star(projection):
                return True
    return False


def detect_select_star(sql_definition: str, dialect: str = "postgres") -> bool:
    """检测 SQL 最外层与子查询投影中是否存在 ``SELECT *`` / ``t.*``。"""
    sql = str(sql_definition or "").strip().rstrip(";").strip()
    if not sql:
        return False
    try:
        tree = sqlglot.parse_one(sql, read=_normalize_dialect(dialect))
    except Exception:  # noqa: BLE001 - 语法错误交由 Dry-Run 报错
        return False
    return _tree_has_select_star(tree)


def _extract_physical_tables(tree: exp.Expression) -> list[str]:
    tables: list[str] = []
    for table in tree.find_all(exp.Table):
        name = str(table.name or "").strip()
        if name and name not in tables:
            tables.append(name)
    return tables


def _flatten_comment_lookup(
    comments_by_table: dict[str, dict[str, str]],
) -> dict[str, str]:
    flat: dict[str, str] = {}
    for columns in (comments_by_table or {}).values():
        if not isinstance(columns, dict):
            continue
        for column, comment in columns.items():
            key = str(column or "").strip().lower()
            text = _normalize_comment_text(comment)
            if not key:
                continue
            if text or key not in flat:
                flat[key] = text
    return flat


def _table_columns_map(
    comments_by_table: dict[str, dict[str, str]],
) -> dict[str, dict[str, str]]:
    normalized: dict[str, dict[str, str]] = {}
    for table_name, columns in (comments_by_table or {}).items():
        if not isinstance(columns, dict):
            continue
        keys = {
            str(table_name or "").strip().strip('`"[]').lower(),
            str(table_name or "").strip().strip('`"[]').lower().split(".")[-1],
        }
        column_map = {
            str(column).strip().lower(): _normalize_comment_text(comment)
            for column, comment in columns.items()
        }
        for key in keys:
            if key:
                normalized[key] = column_map
    return normalized


def _collect_expr_comments(node: Any) -> list[str]:
    comments: list[str] = []
    for raw in getattr(node, "comments", None) or []:
        text = _normalize_comment_text(raw)
        if text:
            comments.append(text)
    if isinstance(node, exp.Expression):
        for child in node.iter_expressions():
            for text in _collect_expr_comments(child):
                if text not in comments:
                    comments.append(text)
    return comments


def _expand_star_tree(
    tree: exp.Expression,
    output_columns: list[dict[str, str]],
    comments_by_table: dict[str, dict[str, str]],
    dialect: str,
) -> str:
    sqlglot_dialect = _normalize_dialect(dialect)
    flat_comments = _flatten_comment_lookup(comments_by_table)
    table_columns = _table_columns_map(comments_by_table)
    output_names = [
        str(column.get("name") or "")
        for column in output_columns
        if str(column.get("name") or "")
    ]
    selects = list(tree.find_all(exp.Select))
    root_select = tree if isinstance(tree, exp.Select) else (
        selects[0] if selects else None
    )

    for select in selects:
        projections = list(select.expressions)
        if not any(_contains_projection_star(item) for item in projections):
            continue
        star_count = sum(
            1 for item in projections if _contains_projection_star(item)
        )
        candidate_names: list[str] = []
        if select is root_select and star_count == 1 and len(projections) == 1:
            candidate_names = list(output_names)
        else:
            tables = list(select.find_all(exp.Table))
            if len(tables) == 1:
                table_name = str(tables[0].name or "").strip().lower()
                table_map = table_columns.get(table_name)
                if table_map:
                    candidate_names = list(table_map.keys())
            if not candidate_names and select is root_select:
                candidate_names = list(output_names)
            if not candidate_names:
                candidate_names = [
                    key for key in flat_comments.keys() if key
                ]
        new_projections: list[exp.Expression] = []
        for projection in projections:
            if not _contains_projection_star(projection):
                new_projections.append(projection)
                continue
            for column_name in candidate_names:
                column_expr = exp.column(column_name, quoted=False)
                comment = flat_comments.get(str(column_name).lower(), "")
                if comment:
                    column_expr.add_comments([comment])
                new_projections.append(column_expr)
        select.set("expressions", new_projections)

    expanded = tree.sql(dialect=sqlglot_dialect)
    return _normalize_comment_spacing(expanded)


def _explicit_column_comments(
    tree: exp.Expression,
    output_columns: list[dict[str, str]],
    comments_by_table: dict[str, dict[str, str]],
) -> dict[str, str]:
    flat_comments = _flatten_comment_lookup(comments_by_table)
    selects = list(tree.find_all(exp.Select))
    projections = list(selects[0].expressions) if selects else []
    result: dict[str, str] = {}
    for index, column in enumerate(output_columns):
        name = str(column.get("name") or "")
        comment = ""
        if index < len(projections):
            comments = _collect_expr_comments(projections[index])
            if comments:
                comment = comments[-1]
        if not comment:
            comment = flat_comments.get(name.lower(), "")
        result[name] = comment
    return result


def _suggested_role(inferred_type: str) -> str:
    return "METRIC" if str(inferred_type or "").upper() == "NUMERIC" else "DIMENSION"


def inspect_and_expand_sql(ds_id: str, sql_definition: str) -> dict[str, Any]:
    """干跑获取输出列与类型，展开 ``SELECT *`` 并提取三方言列注释。"""
    sql = str(sql_definition or "").strip().rstrip(";").strip()
    if not sql:
        raise SqlExpandValidationError("SQL 定义不能为空")
    ds_key = str(ds_id or "").strip() or "ds_default_pg"
    try:
        cfg = ds_manager.load_datasource_config(ds_key)
    except ds_manager.DatasourceNotFoundError as exc:
        raise SqlExpandNotFoundError(str(exc)) from exc
    except ds_manager.DatasourceError as exc:
        raise SqlExpandValidationError(str(exc)) from exc

    dialect = _normalize_dialect(cfg.dialect)
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception as exc:  # noqa: BLE001
        raise SqlExpandValidationError(f"SQL 解析失败：{exc}") from exc
    has_star = _tree_has_select_star(tree)

    inspection = ds_manager.inspect_object_schema(ds_key, sql)
    if not inspection.get("success"):
        raise SqlExpandValidationError(
            "SQL Dry-Run 校验失败："
            f"{inspection.get('error_message') or inspection.get('error_code')}"
        )
    output_columns = list(inspection.get("columns") or [])
    table_names = _extract_physical_tables(tree)
    try:
        comments_by_table = (
            ds_manager.get_table_column_comments(ds_key, table_names)
            if table_names
            else {}
        )
    except ds_manager.DatasourceError as exc:
        raise SqlExpandValidationError(f"提取列注释失败：{exc}") from exc

    if has_star:
        expanded_sql = _expand_star_tree(
            tree, output_columns, comments_by_table, dialect
        )
        flat_comments = _flatten_comment_lookup(comments_by_table)
        column_comments = {
            str(column.get("name") or ""): flat_comments.get(
                str(column.get("name") or "").lower(), ""
            )
            for column in output_columns
        }
    else:
        expanded_sql = sql
        column_comments = _explicit_column_comments(
            tree, output_columns, comments_by_table
        )

    columns: list[dict[str, str]] = []
    for column in output_columns:
        physical_col = str(column.get("name") or "")
        inferred_type = str(column.get("type") or "OTHER")
        columns.append(
            {
                "physical_col": physical_col,
                "comment": column_comments.get(physical_col, ""),
                "inferred_type": inferred_type,
                "suggested_role": _suggested_role(inferred_type),
            }
        )
    return {
        "has_star": has_star,
        "expanded_sql": expanded_sql,
        "columns": columns,
    }


__all__ = [
    "SqlExpandError",
    "SqlExpandValidationError",
    "SqlExpandNotFoundError",
    "detect_select_star",
    "inspect_and_expand_sql",
]
