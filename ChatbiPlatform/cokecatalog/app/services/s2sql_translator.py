"""S2SQL 安全翻译器：内层确定性本体 CTE（焊死单库/防膨胀/RLS）+ 外层受控 S2SQL。

核心安全边界：
1. AST 白名单审校：仅允许单条 SELECT（含 WITH CTE）、白名单函数，禁止 DML/DDL 与危险函数；
2. 复用 Phase 7B 实体连通与严格单物理库路由守卫；
3. 内层 ``__coke_ontology_base`` CTE 完全由确定性引擎构建，强制注入当前用户 RLS、
   公共水位线与 1:N 锚点/关系 JOIN，并输出以标准 ``pool_id`` 命名的逻辑列；
4. 外层 S2SQL 改写 FROM、WHERE/HAVING 字典物理值落译、注入安全 LIMIT 并转译目标方言。

本模块仅做确定性编译，严禁再将产出物理 SQL 交回 LLM 二次改写。
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

import sqlglot
from sqlglot import exp

from app.db.database import get_meta_conn
from app.models.dsl import QueryDSL
from app.security.auth import AuthError, AuthUser, resolve_auth_user
from app.services import business_rule_engine as rule_engine
from app.services import dictionary_service
from app.services import sql_compiler as compiler
from app.services.sql_compiler import CompileError, transpile_sql
from app.services.sql_router import (
    CrossDatasourceJoinError,
    CrossDatasourceNotSupportedError,
    DegradedMetricError,
    RoutePlan,
    RoutingError,
    UnrelatedEntitiesError,
    route_query,
)

ONTOLOGY_CTE_NAME = "__coke_ontology_base"
LOGICAL_TABLE_NAMES = {
    ONTOLOGY_CTE_NAME,
    "ontology",
    "coke_ontology_base",
    "coke_ontology",
    "ontology_base",
}
DEFAULT_LIMIT = 1000
_MAX_LIMIT = 1000
_FORMULA_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SAFE_CTE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# 允许的安全标量/聚合/窗口函数白名单
_ALLOWED_FUNCTIONS = {
    "SUM",
    "AVG",
    "COUNT",
    "CASE",
    "MIN",
    "MAX",
    "ROUND",
    "COALESCE",
    "NULLIF",
    "IF",
    "IFNULL",
    "NVL",
    "ABS",
    "CEIL",
    "CEILING",
    "FLOOR",
    "MOD",
    "SIGN",
    "POWER",
    "POW",
    "SQRT",
    "GREATEST",
    "LEAST",
    "LOWER",
    "UPPER",
    "TRIM",
    "LTRIM",
    "RTRIM",
    "LENGTH",
    "CHAR_LENGTH",
    "SUBSTRING",
    "SUBSTR",
    "CONCAT",
    "CONCAT_WS",
    "EXTRACT",
    "DATE_TRUNC",
    "DATE_DIFF",
    "DATEDIFF",
    "DATE_ADD",
    "DATE_SUB",
    "YEAR",
    "MONTH",
    "DAY",
    "QUARTER",
    "WEEK",
    "CAST",
    "TRY_CAST",
    "SAFE_CAST",
    "NOW",
    "CURRENT_DATE",
    "CURRENT_TIMESTAMP",
    "DATE",
    "STRING_AGG",
    "ARRAY_AGG",
    "GROUP_CONCAT",
    "LISTAGG",
    "ANY_VALUE",
    "ROW_NUMBER",
    "RANK",
    "DENSE_RANK",
    "PERCENT_RANK",
    "PERCENTILE_CONT",
    "STDDEV",
    "STDDEV_POP",
    "STDDEV_SAMP",
    "VARIANCE",
    "VAR_POP",
    "VAR_SAMP",
    "OVER",
}

# 危险函数黑名单优先拦截
_FORBIDDEN_FUNCTIONS = {
    "SLEEP",
    "BENCHMARK",
    "PG_SLEEP",
    "PG_TERMINATE_BACKEND",
    "PG_CANCEL_BACKEND",
    "LOAD_FILE",
    "INTO_OUTFILE",
    "COPY",
    "DBMS_LOCK",
    "DBMS_PIPE",
    "XP_CMDSHELL",
    "EXEC",
    "EXECUTE",
    "EVAL",
    "SYSTEM",
    "FILE",
    "FILE_READ",
    "FILE_WRITE",
    "READ_CSV",
    "URL",
    "REMOTE",
    "REMOTE_SECURE",
    "HTTP",
    "JDBC",
    "MYSQL",
    "POSTGRESQL",
    "SQLITE",
    "DBLINK",
    "QUERY_TO_FILE",
    "LO_IMPORT",
    "LO_EXPORT",
    "PG_READ_FILE",
    "PG_READ_BINARY_FILE",
    "LOAD_EXTENSION",
    "SET_CONFIG",
}

_FORBIDDEN_NODE_TYPES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.Merge,
    exp.Command,
    exp.TruncateTable,
    exp.Grant,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
)


class S2SQLTranslationError(ValueError):
    """S2SQL 安全翻译失败基类。"""


class S2SQLValidationError(S2SQLTranslationError):
    """AST 安全白名单/语法校验失败。"""


class UnknownSemanticIdentifierError(S2SQLValidationError):
    """S2SQL 引用了未知或不活跃的语义字段标识符。"""


class S2SQLTranslationResult(str):
    """翻译结果：本身为最终物理 SQL 字符串，附带方言/白盒/脱敏元信息。"""

    def __new__(
        cls,
        sql: str,
        *,
        dialect: str,
        datasource_id: str,
        datasource_name: str | None = None,
        parsed_s2sql: str = "",
        corrected_s2sql: str = "",
        pool_ids: list[str] | None = None,
        group_by_dimensions: list[str] | None = None,
        inner_cte_sql: str = "",
        route_plan: RoutePlan | None = None,
        caliber_card: dict[str, Any] | None = None,
        columns_meta: list[dict[str, Any]] | None = None,
        masking_specs: list[dict[str, Any]] | None = None,
        rls_scope: str = "ALL",
        translated_values: list[dict[str, Any]] | None = None,
        entity_paths: list[dict[str, Any]] | None = None,
        sources: list[str] | None = None,
    ) -> "S2SQLTranslationResult":
        obj = super().__new__(cls, str(sql))
        obj.sql = str(sql)
        obj.physical_sql = str(sql)
        obj.final_sql = str(sql)
        obj.dialect = dialect
        obj.datasource_id = datasource_id
        obj.datasource_name = datasource_name
        obj.parsed_s2sql = parsed_s2sql
        obj.corrected_s2sql = corrected_s2sql
        obj.pool_ids = list(pool_ids or [])
        obj.referenced_pool_ids = list(pool_ids or [])
        obj.group_by_dimensions = list(group_by_dimensions or [])
        obj.inner_cte_sql = inner_cte_sql
        obj.route_plan = route_plan
        obj.caliber_card = dict(caliber_card or {})
        obj.columns_meta = list(columns_meta or [])
        obj.masking_specs = list(masking_specs or [])
        obj.rls_scope = rls_scope
        obj.translated_values = list(translated_values or [])
        obj.entity_paths = list(entity_paths or [])
        obj.sources = list(sources or [])
        return obj

    def to_dict(self) -> dict[str, Any]:
        return {
            "sql": self.sql,
            "physical_sql": self.physical_sql,
            "dialect": self.dialect,
            "datasource_id": self.datasource_id,
            "datasource_name": self.datasource_name,
            "pool_ids": list(self.pool_ids),
            "group_by_dimensions": list(self.group_by_dimensions),
            "inner_cte_sql": self.inner_cte_sql,
            "rls_scope": self.rls_scope,
            "caliber_card": self.caliber_card,
            "columns_meta": self.columns_meta,
            "masking_specs": self.masking_specs,
            "translated_values": self.translated_values,
            "entity_paths": self.entity_paths,
            "sources": self.sources,
        }

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            payload = self.to_dict()
            if key in payload:
                return payload[key]
            if key == "final_sql":
                return self.sql
            if key == "parsed_s2sql":
                return self.parsed_s2sql
            if key == "corrected_s2sql":
                return self.corrected_s2sql
            return None
        return str.__getitem__(self, key)

    def get(self, key: Any, default: Any = None) -> Any:
        if isinstance(key, str):
            value = self[key]
            return default if value is None else value
        return default


# ---------------------------------------------------------------------------
# 元数据读取
# ---------------------------------------------------------------------------


def _load_metadata() -> dict[str, Any]:
    conn = get_meta_conn()
    try:
        objects = {
            str(row["obj_id"]): dict(row)
            for row in conn.execute("SELECT * FROM meta_data_object").fetchall()
        }
        pools = {
            str(row["pool_id"]): dict(row)
            for row in conn.execute("SELECT * FROM meta_field_pool").fetchall()
        }
        mappings = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM meta_pool_mapping ORDER BY is_primary DESC, mapping_id"
            ).fetchall()
        ]
        rls_rules = {
            str(row["policy_key"]): dict(row)
            for row in conn.execute("SELECT * FROM meta_rls_rule").fetchall()
        }
        try:
            datasources = {
                str(row["ds_id"]): dict(row)
                for row in conn.execute("SELECT * FROM meta_datasource").fetchall()
            }
        except Exception:  # noqa: BLE001
            datasources = {}
        try:
            business_rules = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM meta_business_rule ORDER BY rule_type, rule_id"
                ).fetchall()
            ]
        except Exception:  # noqa: BLE001
            business_rules = []
    finally:
        conn.close()
    return {
        "objects": objects,
        "pools": pools,
        "mappings": mappings,
        "rls_rules": rls_rules,
        "datasources": datasources,
        "business_rules": business_rules,
    }


def _normalize_date_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    return text[:10]


def _render_rls_expr(
    rule: dict[str, Any] | None,
    auth_user: AuthUser,
) -> str | None:
    if not rule or not bool(rule.get("is_active", True)):
        return None
    try:
        return compiler._evaluate_rls_rule(rule, auth_user)
    except Exception as exc:  # noqa: BLE001 - RLS 渲染异常按 Fail-Closed 处理
        raise S2SQLTranslationError(f"RLS 策略渲染失败：{exc}") from exc


def _pool_source_map(
    pools: dict[str, dict[str, Any]],
    route_plan: RoutePlan,
    mappings: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    route_objects = set(route_plan.objects)
    effective = getattr(route_plan, "effective_mappings", None) or {}
    mappings_by_pool: dict[str, list[dict[str, Any]]] = {}
    for row in mappings:
        if str(row.get("obj_id") or "") in route_objects:
            mappings_by_pool.setdefault(str(row.get("pool_id") or ""), []).append(row)
    result: dict[str, dict[str, Any]] = {}
    for pool_id, pool in pools.items():
        eff = effective.get(pool_id)
        if isinstance(eff, dict) and str(eff.get("obj_id") or "") in route_objects:
            result[pool_id] = {
                "obj_id": str(eff["obj_id"]),
                "field_name": str(eff.get("field_name") or ""),
            }
            continue
        candidates = mappings_by_pool.get(pool_id) or []
        if not candidates:
            continue
        primary = [item for item in candidates if bool(item.get("is_primary"))]
        chosen = primary[0] if primary else sorted(
            candidates, key=lambda item: int(item.get("mapping_id") or 0)
        )[0]
        result[pool_id] = {
            "obj_id": str(chosen.get("obj_id") or ""),
            "field_name": str(chosen.get("field_name") or ""),
        }
    return result


# ---------------------------------------------------------------------------
# Step 1：AST 安全白名单审校
# ---------------------------------------------------------------------------


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name or "").strip().upper()
    try:
        return str(node.sql_name() or "").strip().upper()
    except Exception:  # noqa: BLE001
        return type(node).__name__.upper()


def _preprocess_s2sql(sql: Any) -> str:
    text = str(sql or "").strip()
    if not text:
        raise S2SQLValidationError("S2SQL 不能为空")
    if "```" in text:
        blocks = re.findall(r"```[A-Za-z0-9_-]*\s*\n?([\s\S]*?)```", text)
        if blocks:
            text = blocks[-1].strip()
    text = text.strip().rstrip(";").strip()
    if not text:
        raise S2SQLValidationError("S2SQL 不能为空")
    return text


def _parse_validate_ast(
    corrected_s2sql: Any,
    pools: dict[str, dict[str, Any]],
) -> tuple[exp.Select, list[str], list[str], dict[str, str]]:
    text = _preprocess_s2sql(corrected_s2sql)
    try:
        statements = [
            item for item in sqlglot.parse(text, read="postgres") if item is not None
        ]
    except Exception as exc:  # noqa: BLE001
        raise S2SQLValidationError(f"S2SQL 语法解析失败：{exc}") from exc
    if len(statements) != 1:
        raise S2SQLValidationError("仅允许单条 SELECT 语句（含 WITH CTE）")
    tree = statements[0]
    if not isinstance(tree, exp.Select):
        raise S2SQLValidationError("仅允许 SELECT 查询语句，禁止 DML/DDL 语句")
    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODE_TYPES):
            raise S2SQLValidationError(
                f"S2SQL 包含禁止的语句类型：{type(node).__name__}"
            )
        if isinstance(node, exp.Union):
            raise S2SQLValidationError("S2SQL 仅允许单条 SELECT，不支持 UNION")
        if isinstance(node, exp.Join):
            raise S2SQLValidationError("S2SQL 必须为扁平单逻辑宽表查询，禁止 JOIN")
        if isinstance(node, exp.Star):
            # 仅允许 COUNT(*) 的聚合计数，禁止 SELECT * / table.* 透传
            if not isinstance(node.parent, exp.Count):
                raise S2SQLValidationError("S2SQL 禁止 SELECT *，必须显式引用 pool_id")
        if isinstance(node, exp.Subquery):
            raise S2SQLValidationError("S2SQL 不支持子查询嵌套")
        if isinstance(node, exp.Func):
            name = _function_name(node)
            if name in _FORBIDDEN_FUNCTIONS:
                raise S2SQLValidationError(f"S2SQL 禁止调用危险函数：{name}")
            if name and name not in _ALLOWED_FUNCTIONS:
                raise S2SQLValidationError(f"S2SQL 函数不在白名单内：{name}")
    if tree.args.get("into") is not None or tree.find(exp.Into) is not None:
        raise S2SQLValidationError("S2SQL 禁止 SELECT INTO")
    if any(isinstance(node, exp.LockingProperty) for node in tree.walk()):
        raise S2SQLValidationError("S2SQL 禁止行锁语句")

    # 收集 SELECT 别名（GROUP BY/HAVING 允许引用输出别名）
    select_aliases: set[str] = set()
    for expr in tree.expressions or []:
        if isinstance(expr, exp.Alias) and expr.alias:
            select_aliases.add(str(expr.alias).strip().lower())

    # 提取外部 SELECT 别名位置，避免被误判为未知语义列
    alias_target_ids: set[int] = set()
    for alias_node in tree.find_all(exp.Alias):
        target = alias_node.args.get("alias")
        if isinstance(target, exp.Identifier):
            alias_target_ids.add(id(target))

    pool_by_lower = {pid.lower(): pid for pid in pools.keys()}
    referenced: list[str] = []
    unknown: set[str] = set()
    for column in tree.find_all(exp.Column):
        raw_name = str(column.name or "").strip()
        if not raw_name:
            continue
        canonical = pool_by_lower.get(raw_name.lower())
        if canonical is None:
            if raw_name.lower() in select_aliases:
                continue
            unknown.add(raw_name)
            continue
        if canonical not in referenced:
            referenced.append(canonical)
        if str(column.name) != canonical:
            column.set("this", exp.to_identifier(canonical))
    if unknown:
        raise UnknownSemanticIdentifierError(
            f"S2SQL 引用了未知语义标识符：{sorted(unknown)}"
        )
    if not referenced:
        raise S2SQLValidationError("S2SQL 未引用任何合法语义字段")

    # 校验所有引用语义字段均为 ACTIVE
    inactive = [
        pid for pid in referenced
        if str(pools[pid].get("status") or "ACTIVE").upper() != "ACTIVE"
    ]
    if inactive:
        raise UnknownSemanticIdentifierError(f"S2SQL 引用了未启用语义字段：{inactive}")

    # 外层 GROUP BY 维度集合
    group_dims: list[str] = []
    group_node = tree.args.get("group")
    if group_node is None:
        group_node = next(iter(tree.find_all(exp.Group)), None)
    if group_node is not None:
        select_exprs = list(tree.expressions or [])
        for group_expr in group_node.expressions or []:
            target = group_expr
            if isinstance(group_expr, exp.Literal) and not group_expr.is_string:
                try:
                    ordinal = int(group_expr.this)
                except (TypeError, ValueError):
                    ordinal = 0
                if 1 <= ordinal <= len(select_exprs):
                    target = select_exprs[ordinal - 1]
                    if isinstance(target, exp.Alias):
                        target = target.this
            if isinstance(target, exp.Column):
                name = str(target.name or "").strip()
                canonical = pool_by_lower.get(name.lower(), name)
                if canonical and canonical not in group_dims:
                    group_dims.append(canonical)
            else:
                for col in target.find_all(exp.Column):
                    name = str(col.name or "").strip()
                    canonical = pool_by_lower.get(name.lower(), name)
                    if canonical and canonical not in group_dims:
                        group_dims.append(canonical)
    return tree, referenced, group_dims, {pid.lower(): pid for pid in pools}


# ---------------------------------------------------------------------------
# Step 2：逻辑实体连通性与严格单物理库守卫（复用 sql_router）
# ---------------------------------------------------------------------------


def _build_synthetic_dsl(pool_ids: list[str]) -> QueryDSL:
    return QueryDSL(
        status="READY",
        select=[
            {"pool_id": pool_id, "agg": "NONE", "alias": pool_id}
            for pool_id in pool_ids
        ],
        limit=DEFAULT_LIMIT,
    )


def _route_s2sql_pools(
    pool_ids: list[str],
    user_id: str | AuthUser | None = None,
    *,
    triggered_rules: list[dict[str, Any]] | None = None,
    question: str = "",
) -> RoutePlan:
    synthetic = _build_synthetic_dsl(pool_ids)
    try:
        return route_query(
            synthetic,
            user_id,
            triggered_rules=triggered_rules,
            question=question,
        )
    except (
        UnrelatedEntitiesError,
        CrossDatasourceNotSupportedError,
        DegradedMetricError,
    ):
        raise
    except CrossDatasourceJoinError as exc:
        raise CrossDatasourceNotSupportedError([], str(exc)) from exc


# ---------------------------------------------------------------------------
# Step 3：确定性内层本体 CTE 构造
# ---------------------------------------------------------------------------


def _cte_name(obj_id: str) -> str:
    if not _SAFE_CTE_IDENT_RE.match(obj_id or ""):
        raise S2SQLTranslationError(f"数据对象 ID 含非法字符：{obj_id!r}")
    return f"cte_{obj_id}"


def _time_field_by_object(
    pools: dict[str, dict[str, Any]],
    mappings: list[dict[str, Any]],
    objects: dict[str, Any],
) -> dict[str, str]:
    time_pools = {
        pid
        for pid, pool in pools.items()
        if bool(pool.get("is_time_axis"))
        and str(pool.get("status") or "ACTIVE").upper() == "ACTIVE"
    }
    result: dict[str, str] = {}
    for obj_id in objects:
        for mapping in mappings:
            if (
                str(mapping.get("obj_id") or "") == obj_id
                and str(mapping.get("pool_id") or "") in time_pools
            ):
                field_name = str(mapping.get("field_name") or "").strip()
                if field_name:
                    result[obj_id] = field_name
                    break
    return result


def _object_cte_parts(
    route_plan: RoutePlan,
    objects: dict[str, dict[str, Any]],
    pools: dict[str, dict[str, Any]],
    mappings: list[dict[str, Any]],
    rls_rules: dict[str, dict[str, Any]],
    auth_user: AuthUser,
) -> tuple[list[str], dict[str, str], list[str], str]:
    """返回 (CTE 片段列表, pool_source, RLS 表达式列表, RLS scope 文本)。"""
    time_fields = _time_field_by_object(pools, mappings, objects)
    watermark_dates: list[str] = []
    for obj_id in route_plan.objects:
        obj = objects.get(obj_id)
        if not obj:
            continue
        if obj_id in time_fields:
            latest = _normalize_date_text(obj.get("latest_biz_date"))
            if latest:
                watermark_dates.append(latest)
    common_latest = min(watermark_dates) if watermark_dates else None

    cte_parts: list[str] = []
    rls_exprs: list[str] = []
    for obj_id in route_plan.objects:
        obj = objects.get(obj_id) or {}
        template = str(obj.get("sql_template") or "").strip().rstrip(";")
        if not template:
            raise S2SQLTranslationError(f"数据对象 {obj_id} 缺少 sql_template")
        predicates: list[str] = []
        policy_key = str(obj.get("rls_policy_key") or "").strip()
        if policy_key:
            rule = rls_rules.get(policy_key)
            if (
                rule is None
                or not bool(rule.get("is_active", True))
                or str(rule.get("status") or "ACTIVE").upper() != "ACTIVE"
            ):
                raise S2SQLTranslationError(
                    f"数据对象 {obj_id} 引用的 RLS 策略不存在或未启用：{policy_key}"
                )
            expr = _render_rls_expr(rule, auth_user)
            if expr:
                predicates.append(f"({expr})")
                if expr not in rls_exprs:
                    rls_exprs.append(expr)
        if common_latest and obj_id in time_fields:
            time_col = compiler._quote_ident(time_fields[obj_id])
            predicates.append(
                f"{time_col} = {compiler._sql_literal(common_latest)}"
            )
        where_lines = ["1 = 1"]
        for predicate in predicates:
            where_lines.append(f"    AND {predicate}")
        cte_parts.append(
            f"{_cte_name(obj_id)} AS (\n"
            f"    SELECT * FROM (\n"
            f"        {template}\n"
            f"    ) AS _raw\n"
            f"    WHERE " + "\n".join(where_lines) + "\n"
            f")"
        )
    rls_scope = " AND ".join(rls_exprs) if rls_exprs else "ALL"
    return cte_parts, {}, rls_exprs, rls_scope


def _build_from_clause(
    route_plan: RoutePlan,
    cte_names: dict[str, str],
) -> str:
    if not route_plan.objects:
        raise S2SQLTranslationError("路由计划未包含任何数据对象")
    first_obj = route_plan.objects[0]
    if first_obj not in cte_names:
        raise S2SQLTranslationError(f"路由根对象缺少 CTE：{first_obj}")
    parts = [cte_names[first_obj]]
    joined = {first_obj}
    for step in route_plan.joins:
        if step.left_obj_id not in joined:
            raise S2SQLTranslationError(
                f"连接顺序非法：左对象 {step.left_obj_id} 尚未加入查询"
            )
        if step.right_obj_id in joined:
            raise S2SQLTranslationError(f"连接计划重复加入对象：{step.right_obj_id}")
        if step.right_obj_id not in cte_names:
            raise S2SQLTranslationError(f"连接计划引用了未路由对象：{step.right_obj_id}")
        if not step.join_keys:
            raise S2SQLTranslationError(
                f"连接 {step.left_obj_id} -> {step.right_obj_id} 缺少关联键"
            )
        on_parts = [
            f"{cte_names[step.left_obj_id]}.{compiler._quote_ident(str(key['left_field']))} = "
            f"{cte_names[step.right_obj_id]}.{compiler._quote_ident(str(key['right_field']))}"
            for key in step.join_keys
        ]
        join_type = "LEFT JOIN" if str(step.join_type or "INNER").upper() == "LEFT" else "INNER JOIN"
        parts.append(
            f"{join_type} {cte_names[step.right_obj_id]} ON " + " AND ".join(on_parts)
        )
        joined.add(step.right_obj_id)
    missing = [oid for oid in route_plan.objects if oid not in joined]
    if missing:
        raise S2SQLTranslationError(f"连接计划未覆盖全部路由对象：{missing}")
    return " ".join(parts)


def _qualified_column(
    pool_id: str,
    pool_sources: dict[str, dict[str, Any]],
    cte_names: dict[str, str],
) -> str:
    source = pool_sources.get(pool_id)
    if not source:
        raise S2SQLTranslationError(f"语义字段 {pool_id} 在路由对象中没有可用物理映射")
    obj_id = str(source.get("obj_id") or "")
    field_name = str(source.get("field_name") or "")
    if obj_id not in cte_names or not field_name:
        raise S2SQLTranslationError(f"语义字段 {pool_id} 映射信息不完整")
    return f"{cte_names[obj_id]}.{compiler._quote_ident(field_name)}"


def _formula_sql_expr(
    pool_id: str,
    pools: dict[str, dict[str, Any]],
    pool_sources: dict[str, dict[str, Any]],
    cte_names: dict[str, str],
    stack: set[str] | None = None,
) -> str:
    seen = set(stack or set())
    if pool_id in seen:
        raise S2SQLTranslationError(f"衍生公式存在循环依赖：{pool_id}")
    seen.add(pool_id)
    pool = pools.get(pool_id) or {}
    expr = str(pool.get("formula_expr") or "").strip()
    if not expr:
        raise S2SQLTranslationError(f"公式语义字段 {pool_id} 缺少 formula_expr")

    def _replace(match: re.Match[str]) -> str:
        dep = match.group(1)
        dep_pool = pools.get(dep) or {}
        if str(dep_pool.get("pool_kind") or "BASE").upper() == "FORMULA":
            return _formula_sql_expr(dep, pools, pool_sources, cte_names, seen)
        return _qualified_column(dep, pool_sources, cte_names)

    return _FORMULA_PLACEHOLDER_RE.sub(_replace, expr)


def _build_inner_base_select(
    route_plan: RoutePlan,
    pool_ids: list[str],
    pools: dict[str, dict[str, Any]],
    pool_sources: dict[str, dict[str, Any]],
    cte_names: dict[str, str],
) -> str:
    from_clause = _build_from_clause(route_plan, cte_names)
    select_items: list[str] = []
    for pool_id in pool_ids:
        pool = pools.get(pool_id) or {}
        is_formula = str(pool.get("pool_kind") or "BASE").upper() == "FORMULA"
        if is_formula:
            expr = _formula_sql_expr(pool_id, pools, pool_sources, cte_names)
        else:
            expr = _qualified_column(pool_id, pool_sources, cte_names)
        select_items.append(
            f"{expr} AS {compiler._quote_ident(pool_id)}"
        )
    if not select_items:
        raise S2SQLTranslationError("内层本体 CTE 无可用输出列")
    return "SELECT\n    " + ",\n    ".join(select_items) + f"\nFROM {from_clause}"


def _literal_expression(value: Any) -> exp.Expression:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, (int, float)):
        return exp.Literal.number(value)
    return exp.Literal.string(str(value))


def _rule_condition_expression(
    condition: dict[str, Any],
    pool_by_lower: dict[str, str],
) -> exp.Expression | None:
    pool_id = str(condition.get("pool_id") or "").strip()
    canonical = pool_by_lower.get(pool_id.lower(), pool_id)
    if not canonical:
        return None
    column = exp.Column(this=exp.to_identifier(canonical))
    op = str(condition.get("op") or "EQ").upper()
    raw_values = condition.get("value")
    values = raw_values if isinstance(raw_values, list) else [raw_values]
    if op == "IS_NULL":
        return exp.Is(this=column, expression=exp.Null())
    if not values:
        return None
    if op in {"IN", "NOT_IN"} or (op == "EQ" and len(values) > 1):
        in_expr = exp.In(
            this=column, expressions=[_literal_expression(value) for value in values]
        )
        return exp.Not(this=in_expr) if op == "NOT_IN" else in_expr
    if op == "BETWEEN":
        if len(values) != 2:
            return None
        return exp.Between(
            this=column,
            low=_literal_expression(values[0]),
            high=_literal_expression(values[1]),
        )
    right = _literal_expression(values[0])
    if op == "EQ":
        return exp.EQ(this=column, expression=right)
    if op == "NEQ":
        return exp.NEQ(this=column, expression=right)
    if op == "GT":
        return exp.GT(this=column, expression=right)
    if op == "GTE":
        return exp.GTE(this=column, expression=right)
    if op == "LT":
        return exp.LT(this=column, expression=right)
    if op == "LTE":
        return exp.LTE(this=column, expression=right)
    if op == "LIKE":
        return exp.Like(this=column, expression=right)
    return None


def _column_name_of(node: exp.Expression | None) -> str:
    if isinstance(node, exp.Column):
        return str(node.name or "").strip().lower()
    if isinstance(node, exp.Paren):
        return _column_name_of(node.this)
    return ""


def _s2sql_condition_present(
    tree: exp.Select,
    condition: dict[str, Any],
    pool_by_lower: dict[str, str],
) -> bool:
    where = tree.args.get("where")
    root = where.this if isinstance(where, exp.Where) else where
    if root is None:
        return False
    pool_id = str(condition.get("pool_id") or "").strip()
    canonical = pool_by_lower.get(pool_id.lower(), pool_id)
    target = canonical.lower()
    op = str(condition.get("op") or "EQ").upper()
    raw_values = condition.get("value")
    values = raw_values if isinstance(raw_values, list) else [raw_values]
    expected = sorted({str(item) for item in values})
    if op == "IS_NULL":
        for node in root.find_all(exp.Is):
            if _column_name_of(node.this) == target and isinstance(node.expression, exp.Null):
                return True
        return False
    if op in {"IN", "NOT_IN"} or (op == "EQ" and len(expected) > 1):
        for node in root.find_all(exp.In):
            if _column_name_of(node.this) != target:
                continue
            literals = sorted(
                {
                    str(item.this)
                    for item in (node.expressions or [])
                    if isinstance(item, exp.Literal)
                }
            )
            if literals == expected:
                is_not = node.parent is not None and isinstance(node.parent, exp.Not)
                if op == "NOT_IN" and is_not:
                    return True
                if op != "NOT_IN" and not is_not:
                    return True
        return False
    if op == "BETWEEN":
        for node in root.find_all(exp.Between):
            if _column_name_of(node.this) != target:
                continue
            low = node.args.get("low")
            high = node.args.get("high")
            if (
                isinstance(low, exp.Literal)
                and isinstance(high, exp.Literal)
                and sorted({str(low.this), str(high.this)}) == expected
            ):
                return True
        return False
    comparator_map = {
        "EQ": (exp.EQ,),
        "NEQ": (exp.NEQ,),
        "GT": (exp.GT,),
        "GTE": (exp.GTE,),
        "LT": (exp.LT,),
        "LTE": (exp.LTE,),
        "LIKE": (exp.Like,),
    }
    node_types = comparator_map.get(op, (exp.EQ,))
    for node in root.find_all(*node_types):
        left = node.this
        right = node.expression
        target_node = left if _column_name_of(left) == target else None
        literal_node = right
        if target_node is None and _column_name_of(right) == target:
            target_node = right
            literal_node = left
        if target_node is None or not isinstance(literal_node, exp.Literal):
            continue
        if len(expected) == 1 and str(literal_node.this) == expected[0]:
            return True
    return False


def _inject_rule_conditions_into_s2sql(
    tree: exp.Select,
    conditions: list[dict[str, Any]],
    pool_by_lower: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """将缺失的强制规则过滤条件注入外层 S2SQL WHERE，返回 (已存在, 新注入)。"""
    existing: list[dict[str, Any]] = []
    injected: list[dict[str, Any]] = []
    for condition in conditions or []:
        if _s2sql_condition_present(tree, condition, pool_by_lower):
            existing.append(condition)
            continue
        expr = _rule_condition_expression(condition, pool_by_lower)
        if expr is None:
            continue
        where = tree.args.get("where")
        if isinstance(where, exp.Where) and where.this is not None:
            where.set("this", exp.And(this=where.this, expression=expr))
        else:
            tree.set("where", exp.Where(this=expr))
        injected.append(condition)
    return existing, injected


# ---------------------------------------------------------------------------
# Step 4：外层 S2SQL 改写、字典物理值落译与方言编译
# ---------------------------------------------------------------------------


def _dict_items_cached(
    cache: dict[str, list[dict[str, Any]]],
    dict_id: str,
) -> list[dict[str, Any]]:
    if dict_id not in cache:
        try:
            cache[dict_id] = dictionary_service.list_items(dict_id)
        except Exception:  # noqa: BLE001
            cache[dict_id] = []
    return cache[dict_id]


def _translate_dict_literal(
    dict_id: str,
    raw_value: Any,
    *,
    datasource_id: str,
    object_id: str | None,
    cache: dict[str, list[dict[str, Any]]],
) -> tuple[Any, bool]:
    """将外层 S2SQL 字面量按绑定标准字典落译为目标数据源物理值。"""
    if not isinstance(raw_value, str) or not raw_value.strip():
        return raw_value, False
    text = raw_value.strip()
    items = _dict_items_cached(cache, dict_id)
    logical_code: str | None = None
    for item in items:
        code = str(item.get("logical_code") or "").strip()
        if not code:
            continue
        synonyms = [
            str(value).strip()
            for value in (item.get("synonyms") or [])
            if str(value).strip()
        ]
        candidates = {
            code.casefold(),
            str(item.get("display_label") or "").strip().casefold(),
            str(item.get("default_physical_value") or "").strip().casefold(),
            *[syn.casefold() for syn in synonyms],
        }
        candidates.discard("")
        if text.casefold() in candidates:
            logical_code = code
            break
    if logical_code is None:
        logical_code = text
    try:
        physical = dictionary_service.to_physical_value(
            dict_id,
            logical_code,
            datasource_id=datasource_id,
            object_id=object_id,
        )
    except Exception:  # noqa: BLE001 - 未命中字典项时安全原样保留
        return raw_value, False
    if physical is None:
        return raw_value, False
    return str(physical), str(physical) != text


def _target_column_pool(
    node: exp.Expression | None,
    pool_by_lower: dict[str, str],
    pools: dict[str, dict[str, Any]],
) -> tuple[str, str] | None:
    """在表达式左值中寻找绑定标准字典的语义字段，返回 (pool_id, dict_id)。"""
    if node is None:
        return None
    if isinstance(node, exp.Column):
        canonical = pool_by_lower.get(str(node.name or "").lower())
        if canonical:
            dict_id = str((pools.get(canonical) or {}).get("dict_id") or "").strip()
            if dict_id:
                return canonical, dict_id
        return None
    for column in node.find_all(exp.Column):
        canonical = pool_by_lower.get(str(column.name or "").lower())
        if not canonical:
            continue
        dict_id = str((pools.get(canonical) or {}).get("dict_id") or "").strip()
        if dict_id:
            return canonical, dict_id
    return None


def _rewrite_outer_literals(
    tree: exp.Select,
    *,
    pool_by_lower: dict[str, str],
    pools: dict[str, dict[str, Any]],
    pool_sources: dict[str, dict[str, Any]],
    datasource_id: str,
    cache: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    translated_records: list[dict[str, Any]] = []

    def _translate_one(
        pool_id: str,
        dict_id: str,
        literal: exp.Literal,
    ) -> exp.Expression:
        object_id = str((pool_sources.get(pool_id) or {}).get("obj_id") or "") or None
        original = str(literal.this) if literal.is_string else literal.this
        physical, changed = _translate_dict_literal(
            dict_id,
            str(original) if not isinstance(original, str) else original,
            datasource_id=datasource_id,
            object_id=object_id,
            cache=cache,
        )
        translated_records.append(
            {
                "pool_id": pool_id,
                "dict_id": dict_id,
                "original": original,
                "physical_value": physical,
                "changed": bool(changed),
                "datasource_id": datasource_id,
            }
        )
        return exp.Literal.string(str(physical))

    # 比较运算（WHERE/HAVING/CASE WHEN）
    for node in list(tree.find_all(exp.Binary)):
        if not isinstance(
            node,
            (
                exp.EQ,
                exp.NEQ,
                exp.GT,
                exp.GTE,
                exp.LT,
                exp.LTE,
                exp.Like,
                exp.ILike,
            ),
        ):
            continue
        left = node.this
        right = node.expression
        target = _target_column_pool(left, pool_by_lower, pools)
        if target is not None and isinstance(right, exp.Literal):
            pool_id, dict_id = target
            node.set("expression", _translate_one(pool_id, dict_id, right))
            continue
        right_target = _target_column_pool(right, pool_by_lower, pools)
        if right_target is not None and isinstance(left, exp.Literal):
            pool_id, dict_id = right_target
            node.set("this", _translate_one(pool_id, dict_id, left))

    # IN / NOT IN 列表
    for node in list(tree.find_all(exp.In)):
        target = _target_column_pool(node.this, pool_by_lower, pools)
        if target is None:
            continue
        pool_id, dict_id = target
        exprs = list(node.expressions or [])
        new_exprs: list[exp.Expression] = []
        changed = False
        for item in exprs:
            if isinstance(item, exp.Literal):
                new_exprs.append(_translate_one(pool_id, dict_id, item))
                changed = True
            else:
                new_exprs.append(item)
        if changed:
            node.set("expressions", new_exprs)

    # BETWEEN 边界
    for node in list(tree.find_all(exp.Between)):
        target = _target_column_pool(node.this, pool_by_lower, pools)
        if target is None:
            continue
        pool_id, dict_id = target
        for key in ("low", "high"):
            value = node.args.get(key)
            if isinstance(value, exp.Literal):
                node.set(key, _translate_one(pool_id, dict_id, value))
    return translated_records


def _rewrite_outer_from(tree: exp.Select) -> None:
    cte_names: set[str] = set()
    with_node = tree.args.get("with_")
    if with_node is not None:
        for cte in with_node.expressions or []:
            alias = getattr(cte, "alias", None) or getattr(cte, "alias_or_name", "")
            if alias:
                cte_names.add(str(alias).lower())
    base_tables = 0
    for table in tree.find_all(exp.Table):
        name = str(table.name or "").strip()
        if name.lower() in cte_names:
            continue
        base_tables += 1
        if base_tables > 1:
            raise S2SQLValidationError("S2SQL 仅允许引用单张逻辑本体宽表")
        table.set("this", exp.to_identifier(ONTOLOGY_CTE_NAME))
        table.set("db", None)
        table.set("catalog", None)
    if base_tables == 0 and with_node is None:
        tree.set(
            "from_",
            exp.From(
                this=exp.Table(this=exp.to_identifier(ONTOLOGY_CTE_NAME)),
            ),
        )


def _inject_limit(tree: exp.Select, limit: int | None) -> int:
    cap = max(1, min(int(limit or DEFAULT_LIMIT), _MAX_LIMIT))
    existing = tree.args.get("limit")
    if existing is not None:
        raw_expr = getattr(existing, "expression", None)
        try:
            existing_value = int(str(getattr(raw_expr, "this", raw_expr)))
        except (TypeError, ValueError):
            existing_value = cap
        if 1 <= existing_value <= cap:
            return existing_value
        existing.set("expression", exp.Literal.number(cap))
        return cap
    tree.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
    return cap


def _build_columns_meta_and_masks(
    tree: exp.Select,
    pools: dict[str, dict[str, Any]],
    pool_by_lower: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    columns_meta: list[dict[str, Any]] = []
    masking_specs: list[dict[str, Any]] = []
    for expr in tree.expressions or []:
        alias_expr = expr
        if isinstance(expr, exp.Alias):
            output_name = str(expr.alias)
            alias_expr = expr.this
        elif isinstance(expr, exp.Column):
            output_name = str(expr.name or "")
        else:
            output_name = str(getattr(expr, "alias_or_name", "") or "")
            if not output_name:
                output_name = expr.sql(dialect="postgres", normalize=True)
        pool_id: str | None = None
        if isinstance(alias_expr, exp.Column):
            pool_id = pool_by_lower.get(str(alias_expr.name or "").lower())
        elif isinstance(alias_expr, exp.AggFunc):
            inner_cols = list(alias_expr.find_all(exp.Column))
            if len(inner_cols) == 1:
                pool_id = pool_by_lower.get(str(inner_cols[0].name or "").lower())
        if pool_id:
            pool = pools.get(pool_id) or {}
            columns_meta.append(
                {
                    "column": output_name,
                    "pool_id": pool_id,
                    "pool_name": str(pool.get("pool_name") or pool_id),
                    "dict_id": str(pool.get("dict_id") or "").strip() or None,
                    "data_type": str(pool.get("data_type") or "").strip().upper() or None,
                    "unit": pool.get("unit"),
                    "additivity": str(pool.get("additivity") or "").strip().upper() or None,
                    "pool_kind": str(pool.get("pool_kind") or "BASE").strip().upper(),
                    "is_time_axis": bool(pool.get("is_time_axis", False)),
                }
            )
            masking_rule = str(pool.get("masking_rule") or "NONE").strip().upper() or "NONE"
            if masking_rule != "NONE":
                roles_raw = pool.get("unmask_roles")
                if isinstance(roles_raw, str):
                    try:
                        roles = json.loads(roles_raw)
                    except json.JSONDecodeError:
                        roles = [roles_raw]
                elif isinstance(roles_raw, (list, tuple, set)):
                    roles = list(roles_raw)
                else:
                    roles = []
                masking_specs.append(
                    {
                        "column": output_name,
                        "pool_id": pool_id,
                        "rule": masking_rule,
                        "unmask_roles": [str(item) for item in roles if str(item).strip()],
                    }
                )
    return columns_meta, masking_specs


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------


def _indent_sql(sql: str, spaces: int = 4) -> str:
    prefix = " " * spaces
    return "\n".join(prefix + line if line.strip() else line for line in sql.splitlines())


def _append_clickhouse_settings(sql: str) -> str:
    if "JOIN_USE_NULLS" in sql.upper():
        return sql
    upper = sql.upper()
    if " SETTINGS " in upper:
        return f"{sql}, join_use_nulls = 1"
    return f"{sql}\nSETTINGS join_use_nulls = 1"


def translate_s2sql(
    corrected_s2sql: str,
    user_id: str | AuthUser = "admin",
    *,
    parsed_s2sql: str | None = None,
    question: str = "",
    limit: int | None = DEFAULT_LIMIT,
    datasource_id: str | None = None,
    group_by_dimensions: list[str] | None = None,
    triggered_rules: list[dict[str, Any]] | None = None,
    **_: Any,
) -> S2SQLTranslationResult:
    """将 S2SQL 安全下降为目标方言物理 SQL（内层本体 CTE + 外层受控改写）。"""
    try:
        auth_user = (
            user_id if isinstance(user_id, AuthUser) else resolve_auth_user(user_id)
        )
    except AuthError as exc:
        raise S2SQLTranslationError(f"未知用户身份：{user_id!r}") from exc

    meta = _load_metadata()
    pools: dict[str, dict[str, Any]] = meta["pools"]
    objects: dict[str, dict[str, Any]] = meta["objects"]
    mappings: list[dict[str, Any]] = meta["mappings"]
    rls_rules: dict[str, dict[str, Any]] = meta["rls_rules"]

    # Step 1：AST 白名单审校
    tree, pool_ids, group_dims, pool_by_lower = _parse_validate_ast(
        corrected_s2sql, pools
    )
    if group_by_dimensions:
        for dim in group_by_dimensions:
            canonical = pool_by_lower.get(str(dim).lower(), str(dim))
            if canonical and canonical not in group_dims:
                group_dims.append(canonical)

    # Step 1.2：业务口径规则解析与结构化过滤条件确定性补齐
    resolved_rules = rule_engine.resolve_triggered_rules(
        triggered_rules,
        meta.get("business_rules") or [],
        question=str(question or ""),
        pools=pools,
        scope_pool_ids=pool_ids,
    )
    rule_constraints = rule_engine.extract_rule_constraints(resolved_rules)
    valid_rule_conditions = [
        condition
        for condition in (rule_constraints.get("conditions") or [])
        if str(condition.get("pool_id") or "") in pools
    ]
    existing_rule_conditions, injected_rule_conditions = (
        _inject_rule_conditions_into_s2sql(
            tree,
            valid_rule_conditions,
            pool_by_lower,
        )
    )
    for condition in valid_rule_conditions:
        pool_id = str(condition.get("pool_id") or "").strip()
        if not pool_id:
            continue
        canonical = pool_by_lower.get(pool_id.lower(), pool_id)
        if canonical in pools and str(pools[canonical].get("status") or "ACTIVE").upper() != "ACTIVE":
            raise UnknownSemanticIdentifierError(
                f"S2SQL 规则引用了未启用语义字段：{canonical}"
            )
        if canonical in pools and canonical not in pool_ids:
            pool_ids.append(canonical)
    for pool_id in rule_engine.referenced_pool_ids(resolved_rules):
        canonical = pool_by_lower.get(str(pool_id).lower(), str(pool_id))
        if canonical in pools and canonical not in pool_ids:
            pool_ids.append(canonical)

    # Step 2：实体连通性 / 单物理库守卫（复用智能 0-JOIN 决策并绑定当前用户）
    route_plan = _route_s2sql_pools(
        pool_ids,
        auth_user,
        triggered_rules=resolved_rules,
        question=question,
    )
    if route_plan.datasource_id and datasource_id and datasource_id != route_plan.datasource_id:
        raise CrossDatasourceNotSupportedError([route_plan.datasource_id, datasource_id])

    pool_sources = _pool_source_map(pools, route_plan, mappings)
    pool_metadata: dict[str, Any] = {}

    # Step 3：确定性内层本体 CTE
    cte_parts, _unused, rls_exprs, rls_scope = _object_cte_parts(
        route_plan, objects, pools, mappings, rls_rules, auth_user
    )
    cte_names = {obj_id: _cte_name(obj_id) for obj_id in route_plan.objects}
    preagg_parts, final_cte_names = _build_nm_preagg(
        route_plan,
        pools,
        mappings,
        pool_sources,
        cte_names,
        pool_ids,
    )
    inner_base_select = _build_inner_base_select(
        route_plan,
        pool_ids,
        pools,
        pool_sources,
        final_cte_names,
    )
    ontology_cte = (
        f"{ONTOLOGY_CTE_NAME} AS (\n"
        f"{_indent_sql(inner_base_select)}\n"
        f")"
    )

    # Step 4：外层 S2SQL 改写（FROM -> __coke_ontology_base）
    _rewrite_outer_from(tree)

    # Step 4.1：绑定标准字典的 WHERE/HAVING/CASE 字面量落译
    dict_cache: dict[str, list[dict[str, Any]]] = {}
    translated_values = _rewrite_outer_literals(
        tree,
        pool_by_lower=pool_by_lower,
        pools=pools,
        pool_sources=pool_sources,
        datasource_id=route_plan.datasource_id,
        cache=dict_cache,
    )
    _ = pool_metadata

    # Step 4.2：注入安全 LIMIT
    effective_limit = _inject_limit(tree, limit)

    # 结果列元数据（字典回译 / 脱敏）基于外层投影构造
    columns_meta, masking_specs = _build_columns_meta_and_masks(
        tree, pools, pool_by_lower
    )

    # 处理输入 S2SQL 自带 WITH CTE：扁平化为同一顶层 WITH 列表
    input_ctes: list[str] = []
    with_node = tree.args.get("with_")
    if with_node is not None:
        for cte in with_node.expressions or []:
            input_ctes.append(cte.sql(dialect="postgres", normalize=True))
        tree.set("with_", None)
    outer_sql_pg = tree.sql(dialect="postgres", normalize=True)

    all_ctes = [*cte_parts, *preagg_parts, ontology_cte, *input_ctes]
    full_pg_sql = "WITH " + ",\n".join(all_ctes) + "\n" + outer_sql_pg

    dialect = str(route_plan.dialect or "postgres").strip().lower()
    if dialect == "postgresql":
        dialect = "postgres"
    try:
        final_sql = transpile_sql(full_pg_sql, dialect)
    except CompileError as exc:
        raise S2SQLTranslationError(f"物理 SQL 方言编译失败：{exc}") from exc
    if dialect == "clickhouse":
        final_sql = _append_clickhouse_settings(final_sql)

    sources = [
        str((objects.get(obj_id) or {}).get("obj_name") or obj_id)
        for obj_id in route_plan.objects
    ]
    try:
        join_explanations = compiler._build_join_explanations(route_plan, objects)
    except Exception:  # noqa: BLE001
        join_explanations = []

    join_strategy = str(
        getattr(route_plan, "join_strategy", "ANCHOR_JOIN") or "ANCHOR_JOIN"
    )
    join_strategy_reason = getattr(route_plan, "join_strategy_reason", None)
    caliber_card: dict[str, Any] = {
        "sources": sources,
        "source_object_ids": list(route_plan.objects),
        "is_downgraded": bool(route_plan.is_downgraded),
        "downgrade_reason": route_plan.downgrade_reason,
        "rls_scope": rls_scope,
        "rls_predicates": list(rls_exprs),
        "limit": effective_limit,
        "datasource_id": route_plan.datasource_id,
        "datasource_name": route_plan.datasource_name or route_plan.datasource_id,
        "dialect": dialect,
        "entity_paths": list(route_plan.entity_paths or []),
        "join_explanations": join_explanations,
        "group_by_dimensions": list(group_dims),
        "value_translations": list(translated_values),
        "inner_cte_name": ONTOLOGY_CTE_NAME,
        "s2sql": str(parsed_s2sql or corrected_s2sql),
        "corrected_s2sql": str(corrected_s2sql),
        "fanout_protected": bool(preagg_parts),
        "pre_agg_objects": list(route_plan.objects)
        if preagg_parts
        else [],
        "triggered_rules": rule_engine.triggered_rules_payload(resolved_rules),
        "join_strategy": join_strategy,
        "join_strategy_reason": join_strategy_reason,
        "rule_enforcements": {
            "injected_filters": [
                {
                    "pool_id": str(item.get("pool_id") or ""),
                    "op": str(item.get("op") or "EQ"),
                    "value": list(item.get("value") or []),
                }
                for item in injected_rule_conditions
            ],
            "existing_rule_filters": [
                {
                    "pool_id": str(item.get("pool_id") or ""),
                    "op": str(item.get("op") or "EQ"),
                    "value": list(item.get("value") or []),
                }
                for item in existing_rule_conditions
            ],
            "default_time_range": rule_constraints.get("time_range"),
        },
    }
    return S2SQLTranslationResult(
        final_sql,
        dialect=dialect,
        datasource_id=route_plan.datasource_id,
        datasource_name=route_plan.datasource_name,
        parsed_s2sql=str(parsed_s2sql or corrected_s2sql),
        corrected_s2sql=str(corrected_s2sql),
        pool_ids=pool_ids,
        group_by_dimensions=group_dims,
        inner_cte_sql=ontology_cte,
        route_plan=route_plan,
        caliber_card=caliber_card,
        columns_meta=columns_meta,
        masking_specs=masking_specs,
        rls_scope=rls_scope,
        translated_values=translated_values,
        entity_paths=list(route_plan.entity_paths or []),
        sources=sources,
    )


class S2SQLTranslator:
    """面向对象门面：固定登录用户上下文执行 S2SQL 安全翻译。"""

    def __init__(self, user_id: str | AuthUser = "admin") -> None:
        self.user_id = user_id

    def translate(self, corrected_s2sql: str, **kwargs: Any) -> S2SQLTranslationResult:
        return translate_s2sql(corrected_s2sql, self.user_id, **kwargs)

    def translate_s2sql(
        self, corrected_s2sql: str, **kwargs: Any
    ) -> S2SQLTranslationResult:
        return self.translate(corrected_s2sql, **kwargs)

    __call__ = translate


def translate(s2sql: str, user_id: str | AuthUser = "admin", **kwargs: Any) -> S2SQLTranslationResult:
    """兼容别名。"""
    return translate_s2sql(s2sql, user_id, **kwargs)


translate_s2sql_for_user = translate_s2sql
corrected_s2sql_to_physical = translate_s2sql


__all__ = [
    "DEFAULT_LIMIT",
    "LOGICAL_TABLE_NAMES",
    "ONTOLOGY_CTE_NAME",
    "S2SQLTranslationError",
    "S2SQLTranslationResult",
    "S2SQLTranslator",
    "S2SQLValidationError",
    "UnknownSemanticIdentifierError",
    "corrected_s2sql_to_physical",
    "translate",
    "translate_s2sql",
    "translate_s2sql_for_user",
]


# ---------------------------------------------------------------------------
# N:M 防膨胀：外层维度驱动的内层事实对象预聚合
# ---------------------------------------------------------------------------

_NUMERIC_POOL_TYPES = {
    "NUMBER",
    "NUMERIC",
    "DECIMAL",
    "DOUBLE",
    "FLOAT",
    "REAL",
    "INTEGER",
    "INT",
    "BIGINT",
    "SMALLINT",
    "MONEY",
}


def _is_metric_pool(pool: dict[str, Any]) -> bool:
    if bool(pool.get("is_time_axis")):
        return False
    if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA":
        return False
    data_type = str(pool.get("data_type") or "").upper()
    if data_type in _NUMERIC_POOL_TYPES:
        return True
    return bool(pool.get("is_metric"))


def _build_nm_preagg(
    route_plan: RoutePlan,
    pools: dict[str, dict[str, Any]],
    mappings: list[dict[str, Any]],
    pool_sources: dict[str, dict[str, Any]],
    base_cte_names: dict[str, str],
    referenced_pools: list[str],
) -> tuple[list[str], dict[str, str]]:
    """N:M 边自动先按关联键与外层维度聚合，防止多对多 JOIN 行膨胀。"""
    nm_steps = [
        step for step in route_plan.joins if str(step.cardinality or "").upper() == "N:M"
    ]
    if not nm_steps:
        return [], dict(base_cte_names)
    nm_objects: list[str] = []
    for step in nm_steps:
        for obj_id in (step.left_obj_id, step.right_obj_id):
            if obj_id in route_plan.objects and obj_id not in nm_objects:
                nm_objects.append(obj_id)
    if not nm_objects:
        return [], dict(base_cte_names)

    required_pool_ids = []
    for pid in [*(getattr(route_plan, "required_pools", None) or []), *referenced_pools]:
        if pid in pools and pid not in required_pool_ids:
            required_pool_ids.append(pid)

    join_fields_by_obj: dict[str, list[str]] = {}
    for step in route_plan.joins:
        if step.left_obj_id in base_cte_names and step.left_obj_id in nm_objects:
            fields = join_fields_by_obj.setdefault(step.left_obj_id, [])
            for key in step.join_keys:
                field = str(key.get("left_field") or "").strip()
                if field and field not in fields:
                    fields.append(field)
        if step.right_obj_id in base_cte_names and step.right_obj_id in nm_objects:
            fields = join_fields_by_obj.setdefault(step.right_obj_id, [])
            for key in step.join_keys:
                field = str(key.get("right_field") or "").strip()
                if field and field not in fields:
                    fields.append(field)

    preagg_parts: list[str] = []
    final_names = dict(base_cte_names)
    for obj_id in nm_objects:
        object_source = {pid: pool_sources.get(pid) or {} for pid in required_pool_ids}
        mapped_here = [
            pid
            for pid in required_pool_ids
            if str((object_source.get(pid) or {}).get("obj_id") or "") == obj_id
            and str((object_source.get(pid) or {}).get("field_name") or "").strip()
        ]
        if not mapped_here:
            continue
        group_fields: list[str] = []
        metric_fields: list[str] = []
        for field_name in join_fields_by_obj.get(obj_id, []):
            if field_name not in group_fields:
                group_fields.append(field_name)
        for pid in mapped_here:
            source = object_source[pid]
            field_name = str(source.get("field_name") or "").strip()
            if not field_name:
                continue
            if _is_metric_pool(pools.get(pid) or {}):
                if field_name not in metric_fields and field_name not in group_fields:
                    metric_fields.append(field_name)
            else:
                if field_name not in group_fields:
                    group_fields.append(field_name)
        if not group_fields and not metric_fields:
            continue
        base_cte = base_cte_names[obj_id]
        select_items: list[str] = []
        for field_name in group_fields:
            quoted = compiler._quote_ident(field_name)
            select_items.append(f'{base_cte}.{quoted} AS {quoted}')
        for field_name in metric_fields:
            quoted = compiler._quote_ident(field_name)
            select_items.append(f"SUM({base_cte}.{quoted}) AS {quoted}")
        group_clause = ""
        if group_fields:
            group_clause = "\n    GROUP BY " + ", ".join(
                f"{base_cte}.{compiler._quote_ident(field_name)}"
                for field_name in group_fields
            )
        agg_name = f"agg_cte_{obj_id}"
        preagg_parts.append(
            f"{agg_name} AS (\n"
            f"    SELECT\n        " + ",\n        ".join(select_items) + "\n"
            f"    FROM {base_cte}{group_clause}\n"
            f")"
        )
        final_names[obj_id] = agg_name
    return preagg_parts, final_names
