"""Phase 3B-1 全链路元数据血缘解析与变更影响评估引擎。

核心能力：
1. 基于 ``sqlglot`` 解析 PostgreSQL / MySQL / ClickHouse 三种方言的数据对象 SQL，
   通过作用域（Scope）解析剔除 CTE / 子查询临时别名，提取真实上游物理表及
   投影列的物理来源（支持别名、表达式、CTE、`SELECT *` 传播）。
2. 构建五级全链路血缘：
   PHYSICAL_TABLE -> DATA_OBJECT -> FIELD_POOL -> FORMULA_POOL -> SUBSCRIPTION / FAVORITE。
3. 提供列级精度的变更前置影响评估 ``assess_impact``，支持从任意物理表
   （可精确到物理列）、数据对象或语义字段出发执行有向 BFS。
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

import sqlglot
from psycopg.types.json import Jsonb
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

from app.db.database import get_meta_conn

logger = logging.getLogger(__name__)

DIALECT_TO_SQLGLOT: dict[str, str] = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "pg": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "clickhouse": "clickhouse",
    "ch": "clickhouse",
}

POOL_NODE_TYPES = frozenset({"FIELD_POOL", "FORMULA_POOL"})
INTERMEDIATE_NODE_TYPES = frozenset(
    {"DATA_OBJECT", "FIELD_POOL", "FORMULA_POOL"}
)

_FORMULA_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class LineageError(RuntimeError):
    """血缘服务异常基类。"""


class LineageValidationError(LineageError, ValueError):
    """血缘请求参数校验失败。"""


class LineageNotFoundError(LineageError, LookupError):
    """血缘节点或元数据不存在。"""


class LineageParseError(LineageError, ValueError):
    """SQL 方言解析失败。"""


# ---------------------------------------------------------------------------
# 基础规范化工具
# ---------------------------------------------------------------------------


def normalize_dialect(dialect: Any) -> str:
    """将方言名称规范化为 sqlglot 可识别的 postgres / mysql / clickhouse。"""
    raw = str(dialect or "postgres").strip().lower()
    return DIALECT_TO_SQLGLOT.get(raw, "postgres")


def normalize_table_name(table_name: Any) -> str:
    """规范化物理表名：去空白、引号并统一小写。"""
    text = str(table_name or "").strip().strip('`"[]')
    if "." in text:
        text = text.split(".")[-1].strip().strip('`"[]')
    return text.lower()


def normalize_table_key(datasource_id: str, table_name: Any) -> str:
    """生成物理表全局规范标识：``{datasource_id}::{table_name}``。"""
    ds_id = str(datasource_id or "ds_default_pg").strip() or "ds_default_pg"
    return f"{ds_id}::{normalize_table_name(table_name)}"


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return default
    return value


def _json_list(value: Any) -> list[Any]:
    decoded = _decode_json(value, [])
    return list(decoded) if isinstance(decoded, (list, tuple)) else []


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# ---------------------------------------------------------------------------
# SQL 物理表与列血缘提取（sqlglot 三方言 Scope 解析）
# ---------------------------------------------------------------------------


def _merge_source_lists(
    left: list[dict[str, str]], right: list[dict[str, str]]
) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in [*left, *right]:
        key = (
            str(item.get("physical_table") or ""),
            str(item.get("physical_column") or "").lower(),
        )
        if not key[0] or not key[1] or key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


class _SqlLineageExtractor:
    """单条 SQL 的物理表/列血缘提取器（按数据源绑定规范化表标识）。"""

    def __init__(self, datasource_id: str) -> None:
        self.datasource_id = str(datasource_id or "ds_default_pg")

    # ----------------------------- 公共入口 -----------------------------

    def extract(self, sql: str, dialect: str) -> dict[str, Any]:
        read_dialect = normalize_dialect(dialect)
        text = str(sql or "").strip().rstrip(";").strip()
        if not text:
            raise LineageParseError("数据对象 SQL 模板不能为空")
        try:
            ast = sqlglot.parse_one(text, read=read_dialect)
        except Exception as exc:  # noqa: BLE001 - sqlglot 解析异常统一封装
            raise LineageParseError(
                f"{read_dialect} 方言 SQL 解析失败：{exc}"
            ) from exc
        try:
            root = build_scope(ast)
        except Exception as exc:  # noqa: BLE001
            raise LineageParseError(f"SQL 作用域解析失败：{exc}") from exc
        if root is None:
            raise LineageParseError("SQL 作用域解析失败：无法构建根作用域")

        tables: dict[str, str] = {}
        for scope in self._iter_scopes(root):
            selected = getattr(scope, "selected_sources", None) or {}
            for _alias, (_node, source) in selected.items():
                if isinstance(source, exp.Table):
                    key, name = self._table_identity(source)
                    if key:
                        tables[key] = name

        columns, star_tables = self._extract_scope_columns(root, set())
        for key in star_tables:
            tables.setdefault(key, key.split("::", 1)[-1])
        for entry in columns.values():
            for source in entry.get("sources") or []:
                key = str(source.get("physical_table") or "")
                if key:
                    tables.setdefault(
                        key, str(source.get("physical_table_name") or key.split("::", 1)[-1])
                    )

        cte_names: set[str] = set()
        for cte in ast.find_all(exp.CTE):
            alias = str(cte.alias_or_name or "").strip()
            if alias:
                cte_names.add(alias.lower())

        return {
            "datasource_id": self.datasource_id,
            "dialect": read_dialect,
            "tables": sorted(tables.keys()),
            "physical_tables": sorted({tables[key] for key in tables}),
            "table_nodes": [
                {"table_key": key, "table_name": tables[key]}
                for key in sorted(tables.keys())
            ],
            "columns": columns,
            "star_tables": sorted(dict.fromkeys(star_tables)),
            "cte_names": sorted(cte_names),
        }

    # ----------------------------- 辅助工具 -----------------------------

    @staticmethod
    def _iter_scopes(root: Scope) -> list[Scope]:
        scopes: list[Scope] = []
        seen: set[int] = set()
        for scope in root.traverse():
            if id(scope) not in seen:
                seen.add(id(scope))
                scopes.append(scope)
        return scopes

    def _table_identity(self, table: exp.Table) -> tuple[str | None, str]:
        if not isinstance(table, exp.Table):
            return None, ""
        raw_name = table.name
        if not raw_name:
            return None, ""
        name = normalize_table_name(raw_name)
        if not name:
            return None, ""
        return normalize_table_key(self.datasource_id, name), name

    @staticmethod
    def _is_star_projection(proj: Any) -> bool:
        if isinstance(proj, exp.Star):
            return True
        if isinstance(proj, exp.Column) and bool(getattr(proj, "is_star", False)):
            return True
        return False

    @staticmethod
    def _output_name(proj: Any) -> str:
        if isinstance(proj, exp.Alias):
            return str(proj.alias_or_name or "").strip()
        if isinstance(proj, exp.Column):
            return str(proj.name or "").strip()
        name = getattr(proj, "alias_or_name", None)
        if name:
            return str(name).strip()
        return ""

    @staticmethod
    def _safe_sql(node: Any) -> str:
        try:
            return node.sql()
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _dedupe_sources(sources: list[dict[str, str]]) -> list[dict[str, str]]:
        result: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for src in sources:
            key = (
                str(src.get("physical_table") or ""),
                str(src.get("physical_column") or "").lower(),
            )
            if not key[0] or not key[1]:
                continue
            if key in seen:
                continue
            seen.add(key)
            result.append(src)
        return result

    def _first_select_scope(self, scope: Scope) -> Scope | None:
        """返回可读取投影列列表的 Select 作用域（兼容 UNION 取首个分支）。"""
        current: Scope | None = scope
        visited: set[int] = set()
        while current is not None:
            if id(current) in visited:
                return None
            visited.add(id(current))
            if isinstance(current.expression, exp.Select):
                return current
            set_ops = getattr(current, "set_operation_scopes", None) or []
            if set_ops:
                current = set_ops[0]
                continue
            return None
        return None

    # ----------------------------- 投影列提取 -----------------------------

    def _extract_scope_columns(
        self, scope: Scope, visited: set[int]
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        columns: dict[str, dict[str, Any]] = {}
        star_tables: list[str] = []
        # UNION / INTERSECT 等集合运算：合并所有分支的同名投影列来源
        set_ops = getattr(scope, "set_operation_scopes", None) or []
        if not isinstance(scope.expression, exp.Select) and len(set_ops) > 1:
            for branch in set_ops:
                branch_cols, branch_stars = self._extract_scope_columns(branch, visited)
                for name, entry in branch_cols.items():
                    if name in columns:
                        merged = _merge_source_lists(
                            columns[name].get("sources") or [],
                            entry.get("sources") or [],
                        )
                        columns[name] = {**columns[name], "sources": merged}
                    else:
                        columns[name] = entry
                for key in branch_stars:
                    if key not in star_tables:
                        star_tables.append(key)
            return columns, star_tables
        select_scope = self._first_select_scope(scope)
        if select_scope is None:
            return columns, star_tables
        scope_id = id(select_scope)
        if scope_id in visited:
            return columns, star_tables
        next_visited = set(visited)
        next_visited.add(scope_id)

        for proj in select_scope.expression.selects:
            if self._is_star_projection(proj):
                sub_cols, sub_stars = self._extract_star_sources(
                    select_scope, proj, next_visited
                )
                for name, entry in sub_cols.items():
                    columns.setdefault(name, entry)
                for key in sub_stars:
                    if key not in star_tables:
                        star_tables.append(key)
                continue
            output_name = self._output_name(proj)
            if not output_name:
                continue
            sources = self._resolve_projection_sources(
                select_scope, proj, next_visited
            )
            columns[output_name] = {
                "name": output_name,
                "sources": sources,
                "expression": self._safe_sql(proj),
            }
        return columns, star_tables

    def _extract_star_sources(
        self, scope: Scope, proj: Any, visited: set[int]
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        columns: dict[str, dict[str, Any]] = {}
        stars: list[str] = []
        selected = getattr(scope, "selected_sources", None) or {}

        qualifier = ""
        if isinstance(proj, exp.Column) and getattr(proj, "table", ""):
            qualifier = str(proj.table).strip().lower()

        for alias, (node, source) in selected.items():
            if qualifier:
                node_name = (
                    str(node.name).lower() if isinstance(node, exp.Table) else ""
                )
                if str(alias).lower() != qualifier and node_name != qualifier:
                    continue
            if isinstance(source, exp.Table):
                key, _name = self._table_identity(source)
                if key:
                    stars.append(key)
            elif isinstance(source, Scope):
                sub_cols, sub_stars = self._extract_scope_columns(source, visited)
                for name, entry in sub_cols.items():
                    columns.setdefault(name, entry)
                for key in sub_stars:
                    if key not in stars:
                        stars.append(key)
        return columns, list(dict.fromkeys(stars))

    def _resolve_projection_sources(
        self, scope: Scope, proj: Any, visited: set[int]
    ) -> list[dict[str, str]]:
        results: list[dict[str, str]] = []
        for col in proj.find_all(exp.Column):
            if bool(getattr(col, "is_star", False)):
                continue
            nearest_select = col.find_ancestor(exp.Select)
            if nearest_select is not None and nearest_select is not scope.expression:
                continue
            results.extend(
                self._resolve_column_ref(scope, col.table, col.name, visited)
            )
        return self._dedupe_sources(results)

    def _resolve_column_ref(
        self,
        scope: Scope,
        qualifier: Any,
        column_name: Any,
        visited: set[int],
    ) -> list[dict[str, str]]:
        cname = str(column_name or "").strip()
        if not cname:
            return []
        results: list[dict[str, str]] = []
        selected = getattr(scope, "selected_sources", None) or {}
        q = str(qualifier or "").strip().lower()
        if q:
            for alias, (node, source) in selected.items():
                node_name = (
                    str(node.name).lower() if isinstance(node, exp.Table) else ""
                )
                if str(alias).lower() != q and node_name != q:
                    continue
                results.extend(self._resolve_source_column(source, cname, visited))
            return self._dedupe_sources(results)

        scope_results: list[dict[str, str]] = []
        physical_results: list[dict[str, str]] = []
        for _alias, (node, source) in selected.items():
            if isinstance(source, exp.Table):
                key, name = self._table_identity(source)
                if key:
                    physical_results.append(
                        {
                            "physical_table": key,
                            "physical_table_name": name,
                            "physical_column": cname,
                        }
                    )
            elif isinstance(source, Scope):
                scope_results.extend(self._resolve_scope_column(source, cname, visited))
        # 优先采用显式 CTE/子查询解析结果，避免与物理表 JOIN 时对未限定列误报
        return self._dedupe_sources(scope_results or physical_results)

    def _resolve_source_column(
        self, source: Any, column_name: str, visited: set[int]
    ) -> list[dict[str, str]]:
        if isinstance(source, exp.Table):
            key, name = self._table_identity(source)
            if not key:
                return []
            return [
                {
                    "physical_table": key,
                    "physical_table_name": name,
                    "physical_column": column_name,
                }
            ]
        if isinstance(source, Scope):
            return self._resolve_scope_column(source, column_name, visited)
        return []

    def _resolve_source_star_column(
        self, source: Any, column_name: str, visited: set[int]
    ) -> list[dict[str, str]]:
        return self._resolve_source_column(source, column_name, visited)

    def _resolve_scope_column(
        self, scope: Scope, column_name: str, visited: set[int]
    ) -> list[dict[str, str]]:
        scope_id = id(scope)
        if scope_id in visited:
            return []
        next_visited = set(visited)
        next_visited.add(scope_id)
        select_scope = self._first_select_scope(scope)
        if select_scope is None:
            return []
        if id(select_scope) in visited and select_scope is not scope:
            return []
        select_visited = set(next_visited)
        select_visited.add(id(select_scope))

        results: list[dict[str, str]] = []
        selected = getattr(select_scope, "selected_sources", None) or {}
        for proj in select_scope.expression.selects:
            if self._is_star_projection(proj):
                qualifier = ""
                if isinstance(proj, exp.Column) and getattr(proj, "table", ""):
                    qualifier = str(proj.table).strip().lower()
                for alias, (node, source) in selected.items():
                    if qualifier:
                        node_name = (
                            str(node.name).lower()
                            if isinstance(node, exp.Table)
                            else ""
                        )
                        if str(alias).lower() != qualifier and node_name != qualifier:
                            continue
                    results.extend(
                        self._resolve_source_star_column(
                            source, column_name, select_visited
                        )
                    )
                continue

            output_name = self._output_name(proj)
            if not output_name or output_name.lower() != column_name.lower():
                continue
            results.extend(
                self._resolve_projection_sources(select_scope, proj, select_visited)
            )
        return self._dedupe_sources(results)


def parse_object_sql(
    sql: str, dialect: str = "postgres", datasource_id: str = "ds_default_pg"
) -> dict[str, Any]:
    """解析数据对象 SQL，返回物理表与投影列来源信息。

    返回结构：
    - ``tables``：规范化物理表标识列表（``{datasource_id}::{table_name}``），
      已通过 sqlglot Scope 剔除 CTE / 子查询临时别名；
    - ``physical_tables``：物理表基础名列表（去重、小写）；
    - ``columns``：``{输出列名: {"sources": [{"physical_table", "physical_table_name", "physical_column"}], "expression": ...}}``；
    - ``star_tables``：``SELECT *`` 场景下的物理表标识（用于按同名列回退映射）；
    - ``cte_names``：识别出的 CTE 别名（仅用于调试与断言）。
    """
    return _SqlLineageExtractor(datasource_id).extract(sql, dialect)


# 兼容语义化别名
extract_table_lineage = parse_object_sql
extract_sql_lineage = parse_object_sql


def extract_physical_tables(
    sql: str, dialect: str = "postgres", datasource_id: str = "ds_default_pg"
) -> list[str]:
    """仅提取 SQL 引用的真实物理表（规范化 ``{datasource_id}::{table}``）。"""
    return parse_object_sql(sql, dialect, datasource_id)["tables"]


# ---------------------------------------------------------------------------
# 元数据加载与 DSL 语义字段引用解析
# ---------------------------------------------------------------------------


def _load_metadata_maps(conn: Any) -> dict[str, Any]:
    objects = {
        str(row["obj_id"]): dict(row)
        for row in conn.execute(
            "SELECT * FROM meta_data_object ORDER BY obj_id"
        ).fetchall()
    }
    pools = {
        str(row["pool_id"]): dict(row)
        for row in conn.execute(
            "SELECT * FROM meta_field_pool ORDER BY pool_id"
        ).fetchall()
    }
    mappings = [
        dict(row)
        for row in conn.execute(
            "SELECT mapping_id, pool_id, obj_id, field_name, is_primary "
            "FROM meta_pool_mapping ORDER BY mapping_id"
        ).fetchall()
    ]
    datasources = {
        str(row["ds_id"]): dict(row)
        for row in conn.execute(
            "SELECT ds_id, ds_name, dialect FROM meta_datasource ORDER BY ds_id"
        ).fetchall()
    }
    subscriptions = {
        str(row["sub_id"]): dict(row)
        for row in conn.execute(
            "SELECT * FROM meta_subscription ORDER BY created_at, sub_id"
        ).fetchall()
    }
    favorites = {
        str(row["fav_id"]): dict(row)
        for row in conn.execute(
            "SELECT * FROM user_favorite_query ORDER BY created_at, fav_id"
        ).fetchall()
    }
    return {
        "objects": objects,
        "pools": pools,
        "mappings": mappings,
        "datasources": datasources,
        "subscriptions": subscriptions,
        "favorites": favorites,
    }


def _formula_deps(pool: dict[str, Any]) -> list[str]:
    deps: list[str] = []
    raw = pool.get("formula_deps")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = [item.strip() for item in raw.split(",") if item.strip()]
    elif isinstance(raw, (list, tuple, set)):
        parsed = list(raw)
    else:
        parsed = []
    if isinstance(parsed, (list, tuple, set)):
        for item in parsed:
            text = str(item).strip()
            if text and text not in deps:
                deps.append(text)
    for item in _FORMULA_PLACEHOLDER_RE.findall(str(pool.get("formula_expr") or "")):
        if item not in deps:
            deps.append(item)
    return deps


def extract_pool_ids_from_dsl(dsl: Any) -> list[str]:
    """解析 DSL JSON 中引用的全部语义字段（含时间轴、筛选、排序、对比、分析计划等）。"""
    decoded = _decode_json(dsl, {})
    pool_ids: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text and text not in pool_ids:
                pool_ids.append(text)

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("pool_id", "time_pool_id"):
                    _add(value)
                elif key == "partition_by" and isinstance(value, list):
                    for item in value:
                        _add(item)
                else:
                    _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(decoded)
    return pool_ids


def _object_field_sources(
    parsed: dict[str, Any], field_name: str
) -> list[dict[str, str]]:
    """给定数据对象输出列名，返回其上游物理列来源（含 SELECT * 同名回退）。"""
    columns = parsed.get("columns") or {}
    target = str(field_name or "").strip().lower()
    for name, entry in columns.items():
        if str(name).strip().lower() == target:
            sources = list(entry.get("sources") or [])
            if sources:
                return sources
    star_tables = parsed.get("star_tables") or []
    if star_tables:
        return [
            {
                "physical_table": key,
                "physical_table_name": key.split("::", 1)[-1],
                "physical_column": str(field_name),
            }
            for key in star_tables
        ]
    return []


# ---------------------------------------------------------------------------
# 五级全链路血缘重建
# ---------------------------------------------------------------------------


def _edge_key(
    source_type: str,
    source_id: str,
    target_type: str,
    target_id: str,
    relation_type: str,
) -> tuple[str, str, str, str, str]:
    return (source_type, source_id, target_type, target_id, relation_type)


def _pool_node_type(pool: dict[str, Any]) -> str:
    kind = str(pool.get("pool_kind") or "BASE").strip().upper()
    return "FORMULA_POOL" if kind == "FORMULA" else "FIELD_POOL"


def rebuild_lineage() -> dict[str, Any]:
    """全量重建五级血缘并落库 ``meta_lineage_edge``（并返回统计信息）。"""
    started = time.perf_counter()
    conn = get_meta_conn()
    try:
        meta = _load_metadata_maps(conn)
        edges: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        nodes: dict[tuple[str, str], dict[str, Any]] = {}

        def add_node(
            node_type: str,
            node_id: str,
            label: str,
            *,
            domain_id: str | None = None,
            datasource_id: str | None = None,
            **attributes: Any,
        ) -> None:
            key = (node_type, str(node_id))
            if key not in nodes:
                nodes[key] = {
                    "node_type": node_type,
                    "node_id": str(node_id),
                    "label": label or str(node_id),
                    "domain_id": domain_id,
                    "datasource_id": datasource_id,
                    "attributes": dict(attributes),
                }
            elif label and not nodes[key].get("label"):
                nodes[key]["label"] = label

        def add_edge(
            source_type: str,
            source_id: str,
            source_label: str,
            target_type: str,
            target_id: str,
            target_label: str,
            relation_type: str,
            meta_json: dict[str, Any],
        ) -> None:
            key = _edge_key(
                source_type, str(source_id), target_type, str(target_id), relation_type
            )
            existing = edges.get(key)
            if existing is None:
                edges[key] = {
                    "source_type": source_type,
                    "source_id": str(source_id),
                    "source_label": source_label or str(source_id),
                    "target_type": target_type,
                    "target_id": str(target_id),
                    "target_label": target_label or str(target_id),
                    "relation_type": relation_type,
                    "meta_json": dict(meta_json),
                }
                return
            merged = existing["meta_json"]
            old_sources = merged.get("physical_sources") or []
            new_sources = meta_json.get("physical_sources") or []
            combined: dict[tuple[str, str], dict[str, Any]] = {}
            for item in [*old_sources, *new_sources]:
                if not isinstance(item, dict):
                    continue
                ckey = (
                    str(item.get("physical_table") or ""),
                    str(item.get("physical_column") or "").lower(),
                )
                combined[ckey] = item
            if combined:
                merged["physical_sources"] = list(combined.values())
            for extra_key, extra_value in meta_json.items():
                merged.setdefault(extra_key, extra_value)

        # 1) 语义字段节点（基础语义字段 / 衍生公式池）
        for pool_id, pool in meta["pools"].items():
            node_type = _pool_node_type(pool)
            pool_name = str(pool.get("pool_name") or pool_id)
            add_node(
                node_type,
                pool_id,
                pool_name,
                domain_id=str(pool.get("domain_id") or ""),
                pool_kind=str(pool.get("pool_kind") or "BASE").upper(),
                data_type=str(pool.get("data_type") or "STRING"),
            )

        # 2) 解析数据对象 SQL：PHYSICAL_TABLE -> DATA_OBJECT
        object_parsed: dict[str, dict[str, Any]] = {}
        for obj_id, obj in meta["objects"].items():
            ds_id = str(obj.get("datasource_id") or "ds_default_pg") or "ds_default_pg"
            ds_row = meta["datasources"].get(ds_id) or {}
            dialect = normalize_dialect(ds_row.get("dialect") or "postgres")
            domain_id = str(obj.get("domain_id") or "dom_product") or "dom_product"
            obj_name = str(obj.get("obj_name") or obj_id)
            sql_template = str(obj.get("sql_template") or "")
            try:
                parsed = parse_object_sql(sql_template, dialect, ds_id)
            except Exception as exc:  # noqa: BLE001 - 单对象解析失败不阻断整体重建
                logger.warning("数据对象 %s SQL 血缘解析失败：%s", obj_id, exc)
                declared = str(obj.get("table_name") or "").strip()
                fallback_tables = (
                    [normalize_table_key(ds_id, declared)] if declared else []
                )
                parsed = {
                    "datasource_id": ds_id,
                    "dialect": dialect,
                    "tables": fallback_tables,
                    "physical_tables": [normalize_table_name(declared)] if declared else [],
                    "columns": {},
                    "star_tables": fallback_tables,
                    "cte_names": [],
                }
            object_parsed[obj_id] = parsed
            add_node(
                "DATA_OBJECT",
                obj_id,
                obj_name,
                domain_id=domain_id,
                datasource_id=ds_id,
                grain=str(obj.get("grain") or ""),
                status=str(obj.get("status") or "ACTIVE"),
            )
            star_tables = set(parsed.get("star_tables") or [])
            for table_key in parsed.get("tables") or []:
                table_name = str(table_key).split("::", 1)[-1]
                projected_columns = sorted(
                    {
                        str(src.get("physical_column") or "")
                        for entry in (parsed.get("columns") or {}).values()
                        for src in (entry.get("sources") or [])
                        if str(src.get("physical_table") or "") == str(table_key)
                    }
                    - {""}
                )
                add_node(
                    "PHYSICAL_TABLE",
                    table_key,
                    table_name,
                    datasource_id=ds_id,
                    table_name=table_name,
                    dialect=dialect,
                )
                add_edge(
                    "PHYSICAL_TABLE",
                    table_key,
                    table_name,
                    "DATA_OBJECT",
                    obj_id,
                    obj_name,
                    "EXTRACTS_FROM",
                    {
                        "datasource_id": ds_id,
                        "dialect": dialect,
                        "domain_id": domain_id,
                        "physical_table": table_name,
                        "physical_table_key": table_key,
                        "projected_columns": projected_columns,
                        "has_star": table_key in star_tables,
                    },
                )

        # 3) 池映射：DATA_OBJECT -> FIELD_POOL / FORMULA_POOL
        for mapping in meta["mappings"]:
            obj_id = str(mapping.get("obj_id") or "")
            pool_id = str(mapping.get("pool_id") or "")
            field_name = str(mapping.get("field_name") or "")
            obj = meta["objects"].get(obj_id)
            pool = meta["pools"].get(pool_id)
            if obj is None or pool is None:
                continue
            parsed = object_parsed.get(obj_id) or {}
            sources = _object_field_sources(parsed, field_name)
            target_type = _pool_node_type(pool)
            obj_name = str(obj.get("obj_name") or obj_id)
            pool_name = str(pool.get("pool_name") or pool_id)
            primary = sources[0] if sources else {}
            add_edge(
                "DATA_OBJECT",
                obj_id,
                obj_name,
                target_type,
                pool_id,
                pool_name,
                "MAPS_TO",
                {
                    "physical_col": field_name,
                    "is_primary": bool(mapping.get("is_primary")),
                    "physical_sources": sources,
                    "physical_table": primary.get("physical_table"),
                    "physical_table_name": primary.get("physical_table_name"),
                    "physical_column": primary.get("physical_column"),
                    "domain_id": str(pool.get("domain_id") or obj.get("domain_id") or ""),
                    "datasource_id": str(obj.get("datasource_id") or "ds_default_pg"),
                },
            )

        # 4) 衍生公式依赖：FIELD_POOL / FORMULA_POOL -> FORMULA_POOL
        for pool_id, pool in meta["pools"].items():
            if _pool_node_type(pool) != "FORMULA_POOL":
                continue
            target_label = str(pool.get("pool_name") or pool_id)
            for dep in _formula_deps(pool):
                if dep == pool_id:
                    continue
                dep_pool = meta["pools"].get(dep)
                if dep_pool is None:
                    continue
                add_edge(
                    _pool_node_type(dep_pool),
                    dep,
                    str(dep_pool.get("pool_name") or dep),
                    "FORMULA_POOL",
                    pool_id,
                    target_label,
                    "DERIVES_FROM",
                    {
                        "formula_expr": pool.get("formula_expr"),
                        "domain_id": str(pool.get("domain_id") or ""),
                        "dep_pool_id": dep,
                    },
                )

        # 5) 定时订阅：FIELD_POOL / FORMULA_POOL -> SUBSCRIPTION
        for sub_id, sub in meta["subscriptions"].items():
            sub_name = str(sub.get("sub_name") or sub_id)
            add_node(
                "SUBSCRIPTION",
                sub_id,
                sub_name,
                owner_user_id=str(sub.get("owner_user_id") or ""),
                is_enabled=bool(sub.get("is_enabled")),
                cron_expr=str(sub.get("cron_expr") or ""),
            )
            for pool_id in extract_pool_ids_from_dsl(sub.get("dsl_json")):
                pool = meta["pools"].get(pool_id)
                if pool is None:
                    continue
                add_edge(
                    _pool_node_type(pool),
                    pool_id,
                    str(pool.get("pool_name") or pool_id),
                    "SUBSCRIPTION",
                    sub_id,
                    sub_name,
                    "USED_BY",
                    {
                        "domain_id": str(pool.get("domain_id") or ""),
                        "sub_name": sub_name,
                        "owner_user_id": str(sub.get("owner_user_id") or ""),
                        "is_enabled": bool(sub.get("is_enabled")),
                        "cron_expr": str(sub.get("cron_expr") or ""),
                    },
                )

        # 6) 常用收藏：FIELD_POOL / FORMULA_POOL -> FAVORITE
        for fav_id, fav in meta["favorites"].items():
            fav_name = str(fav.get("fav_name") or fav_id)
            add_node(
                "FAVORITE",
                fav_id,
                fav_name,
                owner_user_id=str(fav.get("user_id") or ""),
            )
            for pool_id in extract_pool_ids_from_dsl(fav.get("dsl_json")):
                pool = meta["pools"].get(pool_id)
                if pool is None:
                    continue
                add_edge(
                    _pool_node_type(pool),
                    pool_id,
                    str(pool.get("pool_name") or pool_id),
                    "FAVORITE",
                    fav_id,
                    fav_name,
                    "USED_BY",
                    {
                        "domain_id": str(pool.get("domain_id") or ""),
                        "fav_name": fav_name,
                        "user_id": str(fav.get("user_id") or ""),
                    },
                )

        # 7) 事务内全量替换落库
        conn.execute("DELETE FROM meta_lineage_edge")
        insert_params = [
            (
                edge["source_type"],
                edge["source_id"],
                edge["source_label"],
                edge["target_type"],
                edge["target_id"],
                edge["target_label"],
                edge["relation_type"],
                Jsonb(edge["meta_json"]),
            )
            for edge in edges.values()
        ]
        if insert_params:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO meta_lineage_edge "
                    "(source_type, source_id, source_label, target_type, target_id, "
                    " target_label, relation_type, meta_json, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())",
                    insert_params,
                )
        conn.commit()
        duration_ms = int((time.perf_counter() - started) * 1000)
        return {
            "success": True,
            "edge_count": len(insert_params),
            "node_count": len(nodes),
            "object_count": len(meta["objects"]),
            "duration_ms": duration_ms,
            "rebuilt_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()


# 兼容别名
rebuild_all_lineage = rebuild_lineage
refresh_lineage = rebuild_lineage


# ---------------------------------------------------------------------------
# 血缘图谱查询
# ---------------------------------------------------------------------------


def _edge_row_to_dict(row: Any) -> dict[str, Any]:
    meta_json = _decode_json(row.get("meta_json"), {})
    if not isinstance(meta_json, dict):
        meta_json = {}
    return {
        "edge_id": int(row["edge_id"]) if row.get("edge_id") is not None else None,
        "source_type": str(row["source_type"]),
        "source_id": str(row["source_id"]),
        "source_label": str(row.get("source_label") or row["source_id"]),
        "target_type": str(row["target_type"]),
        "target_id": str(row["target_id"]),
        "target_label": str(row.get("target_label") or row["target_id"]),
        "relation_type": str(row["relation_type"]),
        "meta_json": meta_json,
        "updated_at": _iso(row.get("updated_at")),
    }


def _build_node_payload(
    meta: dict[str, Any],
    node_type: str,
    node_id: str,
    fallback_label: str = "",
    edge_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    edge_meta = edge_meta or {}
    node = {
        "node_id": str(node_id),
        "node_type": node_type,
        "label": fallback_label or str(node_id),
        "domain_id": None,
        "datasource_id": None,
        "health_status": None,
        "attributes": {},
    }
    if node_type == "PHYSICAL_TABLE":
        if "::" in str(node_id):
            ds_id, table_name = str(node_id).split("::", 1)
        else:
            ds_id, table_name = "ds_default_pg", str(node_id)
        ds_row = meta["datasources"].get(ds_id) or {}
        node["label"] = table_name
        node["datasource_id"] = ds_id
        node["attributes"] = {
            "table_name": table_name,
            "datasource_id": ds_id,
            "datasource_name": str(ds_row.get("ds_name") or ds_id),
            "dialect": normalize_dialect(ds_row.get("dialect") or edge_meta.get("dialect")),
        }
    elif node_type == "DATA_OBJECT":
        obj = meta["objects"].get(str(node_id)) or {}
        if obj:
            node["label"] = str(obj.get("obj_name") or node_id)
            node["domain_id"] = str(obj.get("domain_id") or "") or None
            node["datasource_id"] = str(obj.get("datasource_id") or "") or None
            node["health_status"] = str(obj.get("health_status") or "HEALTHY")
            node["attributes"] = {
                "grain": str(obj.get("grain") or ""),
                "status": str(obj.get("status") or "ACTIVE"),
                "health_status": node["health_status"],
                "health_message": obj.get("health_message"),
                "last_inspected_at": _iso(obj.get("last_inspected_at")),
            }
    elif node_type in POOL_NODE_TYPES:
        pool = meta["pools"].get(str(node_id)) or {}
        if pool:
            node["label"] = str(pool.get("pool_name") or node_id)
            node["domain_id"] = str(pool.get("domain_id") or "") or None
            node["attributes"] = {
                "pool_kind": str(pool.get("pool_kind") or "BASE").upper(),
                "data_type": str(pool.get("data_type") or "STRING"),
                "unit": pool.get("unit"),
                "status": str(pool.get("status") or "ACTIVE"),
                "formula_expr": pool.get("formula_expr"),
            }
    elif node_type == "SUBSCRIPTION":
        sub = meta["subscriptions"].get(str(node_id)) or {}
        if sub:
            node["label"] = str(sub.get("sub_name") or node_id)
            node["domain_id"] = str(edge_meta.get("domain_id") or "") or None
            node["attributes"] = {
                "sub_name": node["label"],
                "owner_user_id": str(sub.get("owner_user_id") or ""),
                "is_enabled": bool(sub.get("is_enabled")),
                "cron_expr": str(sub.get("cron_expr") or ""),
                "last_status": sub.get("last_status"),
            }
    elif node_type == "FAVORITE":
        fav = meta["favorites"].get(str(node_id)) or {}
        if fav:
            node["label"] = str(fav.get("fav_name") or node_id)
            node["domain_id"] = str(edge_meta.get("domain_id") or "") or None
            node["attributes"] = {
                "fav_name": node["label"],
                "user_id": str(fav.get("user_id") or ""),
            }
    return node


_NODE_TYPE_ORDER = {
    "PHYSICAL_TABLE": 0,
    "DATA_OBJECT": 1,
    "FIELD_POOL": 2,
    "FORMULA_POOL": 3,
    "SUBSCRIPTION": 4,
    "FAVORITE": 5,
}


def get_lineage_graph(
    domain_id: str | None = None,
    datasource_id: str | None = None,
) -> dict[str, Any]:
    """读取已落库的五级全链路血缘图谱，支持按业务域 / 数据源过滤。"""
    domain_filter = str(domain_id or "").strip()
    ds_filter = str(datasource_id or "").strip()
    conn = get_meta_conn()
    try:
        edge_rows = conn.execute(
            "SELECT * FROM meta_lineage_edge ORDER BY edge_id"
        ).fetchall()
        meta = _load_metadata_maps(conn)
    finally:
        conn.close()

    edges: list[dict[str, Any]] = []
    node_edge_meta: dict[tuple[str, str], dict[str, Any]] = {}
    node_fallback_labels: dict[tuple[str, str], str] = {}

    for row in edge_rows:
        edge = _edge_row_to_dict(row)
        emeta = edge["meta_json"]
        if domain_filter and str(emeta.get("domain_id") or "") != domain_filter:
            continue
        if ds_filter and str(emeta.get("datasource_id") or "") != ds_filter:
            continue
        edges.append(edge)
        for node_type, node_id, label in (
            (edge["source_type"], edge["source_id"], edge["source_label"]),
            (edge["target_type"], edge["target_id"], edge["target_label"]),
        ):
            key = (node_type, node_id)
            node_edge_meta.setdefault(key, emeta)
            if node_id not in node_fallback_labels:
                node_fallback_labels[key] = label

    # 无过滤时补充尚未建立边的元数据节点，保证图谱完整；带数据源过滤时仅保留
    # 与命中边连通的节点，避免把其他数据源语义字段误纳入。
    if not ds_filter:
        for obj_id, obj in meta["objects"].items():
            if domain_filter and str(obj.get("domain_id") or "") != domain_filter:
                continue
            node_fallback_labels.setdefault(
                ("DATA_OBJECT", obj_id), str(obj.get("obj_name") or obj_id)
            )
        for pool_id, pool in meta["pools"].items():
            if domain_filter and str(pool.get("domain_id") or "") != domain_filter:
                continue
            node_fallback_labels.setdefault(
                (_pool_node_type(pool), pool_id),
                str(pool.get("pool_name") or pool_id),
            )
        if not domain_filter:
            for sub_id, sub in meta["subscriptions"].items():
                node_fallback_labels.setdefault(
                    ("SUBSCRIPTION", sub_id), str(sub.get("sub_name") or sub_id)
                )
            for fav_id, fav in meta["favorites"].items():
                node_fallback_labels.setdefault(
                    ("FAVORITE", fav_id), str(fav.get("fav_name") or fav_id)
                )

    nodes = [
        _build_node_payload(
            meta,
            node_type,
            node_id,
            node_fallback_labels.get((node_type, node_id), ""),
            node_edge_meta.get((node_type, node_id)) or {},
        )
        for node_type, node_id in node_fallback_labels.keys()
    ]
    nodes.sort(key=lambda item: (_NODE_TYPE_ORDER.get(item["node_type"], 99), item["node_id"]))

    return {
        "nodes": nodes,
        "edges": edges,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "filters": {
            "domain_id": domain_filter or None,
            "datasource_id": ds_filter or None,
        },
    }


# ---------------------------------------------------------------------------
# 变更前置影响评估（列级精度有向 BFS）
# ---------------------------------------------------------------------------


def _affected_fields(meta: dict[str, Any], node_type: str, node_id: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "node_type": node_type,
        "node_id": str(node_id),
        "label": str(node_id),
        "attributes": {},
    }
    if node_type == "DATA_OBJECT":
        obj = meta["objects"].get(str(node_id)) or {}
        label = str(obj.get("obj_name") or node_id)
        payload.update(
            {
                "label": label,
                "obj_id": str(node_id),
                "obj_name": label,
                "domain_id": str(obj.get("domain_id") or "") or None,
                "datasource_id": str(obj.get("datasource_id") or "") or None,
                "attributes": {
                    "health_status": str(obj.get("health_status") or "HEALTHY")
                },
            }
        )
    elif node_type in POOL_NODE_TYPES:
        pool = meta["pools"].get(str(node_id)) or {}
        label = str(pool.get("pool_name") or node_id)
        payload.update(
            {
                "label": label,
                "pool_id": str(node_id),
                "pool_name": label,
                "pool_kind": str(
                    pool.get("pool_kind")
                    or ("FORMULA" if node_type == "FORMULA_POOL" else "BASE")
                ).upper(),
                "domain_id": str(pool.get("domain_id") or "") or None,
                "attributes": {
                    "data_type": str(pool.get("data_type") or "STRING"),
                    "formula_expr": pool.get("formula_expr"),
                },
            }
        )
    elif node_type == "SUBSCRIPTION":
        sub = meta["subscriptions"].get(str(node_id)) or {}
        label = str(sub.get("sub_name") or node_id)
        payload.update(
            {
                "label": label,
                "sub_id": str(node_id),
                "sub_name": label,
                "is_enabled": bool(sub.get("is_enabled")) if sub else None,
                "attributes": {
                    "owner_user_id": str(sub.get("owner_user_id") or ""),
                    "cron_expr": str(sub.get("cron_expr") or ""),
                    "is_enabled": bool(sub.get("is_enabled")) if sub else None,
                },
            }
        )
    elif node_type == "FAVORITE":
        fav = meta["favorites"].get(str(node_id)) or {}
        label = str(fav.get("fav_name") or node_id)
        payload.update(
            {
                "label": label,
                "fav_id": str(node_id),
                "fav_name": label,
                "user_id": str(fav.get("user_id") or "") or None,
                "attributes": {"user_id": str(fav.get("user_id") or "")},
            }
        )
    return payload


def _edge_matches_physical_column(
    edge_meta: dict[str, Any], table_key: str, column_name: str
) -> bool:
    table_lower = str(table_key or "").lower()
    col_lower = str(column_name or "").lower()
    sources = edge_meta.get("physical_sources")
    if isinstance(sources, list) and sources:
        for src in sources:
            if not isinstance(src, dict):
                continue
            if (
                str(src.get("physical_table") or "").lower() == table_lower
                and str(src.get("physical_column") or "").lower() == col_lower
            ):
                return True
        return False
    if edge_meta.get("physical_table") and edge_meta.get("physical_column"):
        return (
            str(edge_meta.get("physical_table")).lower() == table_lower
            and str(edge_meta.get("physical_column")).lower() == col_lower
        )
    # 兼容仅有 physical_col（对象输出列即物理同名保留列）的历史边
    return str(edge_meta.get("physical_col") or "").lower() == col_lower


def _edge_matches_any_column(edge_meta: dict[str, Any], column_name: str) -> bool:
    col_lower = str(column_name or "").lower()
    if str(edge_meta.get("physical_col") or "").lower() == col_lower:
        return True
    for src in edge_meta.get("physical_sources") or []:
        if isinstance(src, dict) and str(src.get("physical_column") or "").lower() == col_lower:
            return True
    return str(edge_meta.get("physical_column") or "").lower() == col_lower


def assess_impact(
    node_type: str,
    node_id: str,
    column_name: str | None = None,
) -> dict[str, Any]:
    """变更前置影响评估：从物理表/数据对象/语义字段出发执行有向 BFS。

    - 物理表 + ``column_name``：仅追踪映射到该物理列的语义字段，避免同表无关字段误报；
    - 风险等级：波及启用中的定时订阅 -> ``HIGH``；波及衍生公式池或多语义字段 -> ``MEDIUM``；
      其余 -> ``LOW``。
    """
    nt = str(node_type or "").strip().upper()
    allowed_start = {
        "PHYSICAL_TABLE",
        "DATA_OBJECT",
        "FIELD_POOL",
        "FORMULA_POOL",
        "SUBSCRIPTION",
        "FAVORITE",
    }
    if nt not in allowed_start:
        raise LineageValidationError(f"不支持的 node_type：{node_type!r}")
    raw_id = str(node_id or "").strip()
    if not raw_id:
        raise LineageValidationError("node_id 不能为空")
    col = str(column_name or "").strip() or None

    conn = get_meta_conn()
    try:
        edge_rows = conn.execute(
            "SELECT * FROM meta_lineage_edge ORDER BY edge_id"
        ).fetchall()
        meta = _load_metadata_maps(conn)
    finally:
        conn.close()

    edges = [_edge_row_to_dict(row) for row in edge_rows]
    adjacency: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for edge in edges:
        adjacency.setdefault(
            (edge["source_type"], edge["source_id"]), []
        ).append(edge)

    # 解析起点节点标识（物理表支持裸表名自动定位数据源）
    if nt == "PHYSICAL_TABLE":
        if "::" in raw_id:
            ds_part, table_part = raw_id.split("::", 1)
            start_type = "PHYSICAL_TABLE"
            start_id = f"{ds_part or 'ds_default_pg'}::{normalize_table_name(table_part)}"
        else:
            target_name = normalize_table_name(raw_id)
            candidates = sorted(
                {
                    edge["source_id"]
                    for edge in edges
                    if edge["source_type"] == "PHYSICAL_TABLE"
                    and normalize_table_name(edge["source_id"].split("::", 1)[-1])
                    == target_name
                }
            )
            if candidates:
                preferred = [
                    item for item in candidates if item.startswith("ds_default_pg::")
                ]
                start_id = (preferred or candidates)[0]
            else:
                start_id = f"ds_default_pg::{target_name}"
            start_type = "PHYSICAL_TABLE"
    elif nt in POOL_NODE_TYPES:
        pool = meta["pools"].get(raw_id)
        if pool is None:
            raise LineageNotFoundError(f"语义字段不存在：{raw_id}")
        start_type = _pool_node_type(pool)
        start_id = raw_id
    elif nt == "DATA_OBJECT":
        if raw_id not in meta["objects"]:
            raise LineageNotFoundError(f"数据对象不存在：{raw_id}")
        start_type, start_id = "DATA_OBJECT", raw_id
    elif nt == "SUBSCRIPTION":
        if raw_id not in meta["subscriptions"]:
            raise LineageNotFoundError(f"订阅不存在：{raw_id}")
        start_type, start_id = "SUBSCRIPTION", raw_id
    else:
        if raw_id not in meta["favorites"]:
            raise LineageNotFoundError(f"收藏不存在：{raw_id}")
        start_type, start_id = "FAVORITE", raw_id

    start_key = (start_type, start_id)
    affected_keys: set[tuple[str, str]] = set()

    if start_type == "PHYSICAL_TABLE" and col:
        # 列级精度：仅沿映射到指定物理列的 DATA_OBJECT -> FIELD_POOL 边追踪
        col_lower = col.lower()
        seed_queue: deque[tuple[str, str]] = deque()
        for edge in adjacency.get(start_key, []):
            if edge["target_type"] != "DATA_OBJECT":
                continue
            obj_id = edge["target_id"]
            emeta = edge["meta_json"]
            has_star = bool(emeta.get("has_star"))
            projected = {
                str(item).lower() for item in (emeta.get("projected_columns") or [])
            }
            object_matched = False
            for pool_edge in adjacency.get(("DATA_OBJECT", obj_id), []):
                if pool_edge["target_type"] not in POOL_NODE_TYPES:
                    continue
                if not _edge_matches_physical_column(
                    pool_edge["meta_json"], start_id, col
                ):
                    continue
                obj_key = ("DATA_OBJECT", obj_id)
                if obj_key not in affected_keys:
                    affected_keys.add(obj_key)
                pool_key = (pool_edge["target_type"], pool_edge["target_id"])
                if pool_key not in affected_keys:
                    affected_keys.add(pool_key)
                    seed_queue.append(pool_key)
                object_matched = True
            if not object_matched and (has_star or col_lower in projected):
                obj_key = ("DATA_OBJECT", obj_id)
                affected_keys.add(obj_key)
        bfs_queue = seed_queue
        visited = set(affected_keys) | {start_key}
    else:
        # 标准下游 BFS；从数据对象出发且指定列名时，可精确过滤其池映射边
        bfs_queue = deque([start_key])
        visited = {start_key}
        while bfs_queue:
            current = bfs_queue.popleft()
            for edge in adjacency.get(current, []):
                if (
                    current == start_key
                    and start_type == "DATA_OBJECT"
                    and col
                    and edge["target_type"] in POOL_NODE_TYPES
                    and not _edge_matches_any_column(edge["meta_json"], col)
                ):
                    continue
                target_key = (edge["target_type"], edge["target_id"])
                if target_key in visited:
                    continue
                visited.add(target_key)
                affected_keys.add(target_key)
                if target_key[0] in INTERMEDIATE_NODE_TYPES:
                    bfs_queue.append(target_key)

    # 列级分支启动池子节点的下游 BFS（禁止回环到起点）
    if start_type == "PHYSICAL_TABLE" and col:
        visited.add(start_key)
        while bfs_queue:
            current = bfs_queue.popleft()
            for edge in adjacency.get(current, []):
                target_key = (edge["target_type"], edge["target_id"])
                if target_key in visited:
                    continue
                visited.add(target_key)
                affected_keys.add(target_key)
                if target_key[0] in INTERMEDIATE_NODE_TYPES:
                    bfs_queue.append(target_key)

    affected_keys.discard(start_key)

    objects: list[dict[str, Any]] = []
    field_pools: list[dict[str, Any]] = []
    formula_pools: list[dict[str, Any]] = []
    subscriptions: list[dict[str, Any]] = []
    favorites: list[dict[str, Any]] = []

    for key in sorted(affected_keys, key=lambda item: (item[0], item[1])):
        node_type_key, node_id_key = key
        if node_type_key == "DATA_OBJECT":
            objects.append(_affected_fields(meta, node_type_key, node_id_key))
        elif node_type_key == "FIELD_POOL":
            field_pools.append(_affected_fields(meta, node_type_key, node_id_key))
        elif node_type_key == "FORMULA_POOL":
            formula_pools.append(_affected_fields(meta, node_type_key, node_id_key))
        elif node_type_key == "SUBSCRIPTION":
            subscriptions.append(_affected_fields(meta, node_type_key, node_id_key))
        elif node_type_key == "FAVORITE":
            favorites.append(_affected_fields(meta, node_type_key, node_id_key))

    enabled_subs = [item for item in subscriptions if item.get("is_enabled")]
    risk_reasons: list[str] = []
    if enabled_subs:
        risk_level = "HIGH"
        risk_reasons.append(
            f"波及 {len(enabled_subs)} 个启用中的定时订阅："
            + "、".join(str(item.get("sub_name") or item.get("sub_id")) for item in enabled_subs)
        )
    elif formula_pools or len(field_pools) > 1:
        risk_level = "MEDIUM"
        if formula_pools:
            risk_reasons.append(
                f"波及 {len(formula_pools)} 个衍生公式池："
                + "、".join(
                    str(item.get("pool_name") or item.get("pool_id"))
                    for item in formula_pools
                )
            )
        if len(field_pools) > 1:
            risk_reasons.append(f"波及 {len(field_pools)} 个基础语义字段")
    else:
        risk_level = "LOW"
        risk_reasons.append("仅影响单一语义字段或未触达下游订阅")

    total_affected = (
        len(objects)
        + len(field_pools)
        + len(formula_pools)
        + len(subscriptions)
        + len(favorites)
    )
    if total_affected == 0:
        summary = "该节点变更未影响任何下游对象、语义字段、公式池、订阅或收藏"
    else:
        summary = (
            f"变更 {start_id}{('.' + col) if col else ''} 将影响 "
            f"{len(objects)} 个数据对象、{len(field_pools)} 个语义字段、"
            f"{len(formula_pools)} 个衍生公式池、{len(subscriptions)} 个订阅、"
            f"{len(favorites)} 个收藏，风险等级 {risk_level}"
        )

    return {
        "node_type": nt,
        "node_id": raw_id,
        "column_name": col,
        "risk_level": risk_level,
        "risk_reasons": risk_reasons,
        "summary": summary,
        "total_affected": total_affected,
        "affected_objects": objects,
        "affected_pools": field_pools,
        "affected_field_pools": field_pools,
        "affected_formula_pools": formula_pools,
        "affected_subscriptions": subscriptions,
        "affected_favorites": favorites,
        "affected_object_ids": [str(item["node_id"]) for item in objects],
        "affected_pool_ids": [str(item["node_id"]) for item in field_pools],
        "affected_field_pool_ids": [str(item["node_id"]) for item in field_pools],
        "affected_formula_pool_ids": [str(item["node_id"]) for item in formula_pools],
        "affected_subscription_ids": [
            str(item["node_id"]) for item in subscriptions
        ],
        "affected_favorite_ids": [str(item["node_id"]) for item in favorites],
        "affected_node_ids": [
            f"{item['node_type']}:{item['node_id']}"
            for item in [
                *objects,
                *field_pools,
                *formula_pools,
                *subscriptions,
                *favorites,
            ]
        ],
    }


__all__ = [
    "LineageError",
    "LineageValidationError",
    "LineageNotFoundError",
    "LineageParseError",
    "normalize_dialect",
    "normalize_table_name",
    "normalize_table_key",
    "parse_object_sql",
    "extract_table_lineage",
    "extract_sql_lineage",
    "extract_physical_tables",
    "extract_pool_ids_from_dsl",
    "rebuild_lineage",
    "rebuild_all_lineage",
    "refresh_lineage",
    "get_lineage_graph",
    "assess_impact",
]
