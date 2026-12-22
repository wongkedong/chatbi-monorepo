"""确定性 SQL 选优路由器（PostgreSQL 元数据版）。

路由规则（动态读取 chatbi_meta，不写死表名/字段）：
1. 提取查询涉及的全部语义字段 P，并对衍生公式池递归展开 formula_deps；
2. 硬过滤：仅保留 status='ACTIVE' 的数据对象与活跃语义字段；
3. 口径锁校验 + 单表最小覆盖直出（0-JOIN 优解，兼容公式依赖全在单表）；
4. 多表模式：在活跃对象拓扑图上枚举可行覆盖子图，按综合代价
   ``TotalCost = 100 * join_hops + 30 * primary_deviation_count + sum(layer_weight)``
   选择近似 Steiner Tree 最优方案；
5. 防膨胀检测：2 个及以上含时间轴的明细事实对象、或关联涉及 N:M 边且存在
   聚合/公式指标时，标记 requires_pre_agg 并计算各事实对象局部 Group Keys。
"""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from app.db.database import get_meta_conn, get_warehouse_ro_conn
from app.models.dsl import QueryDSL
from app.security.auth import AuthError, AuthUser, resolve_auth_user
from app.services import business_rule_engine as rule_engine

# 当前版本支持的关联基数（正式支持 N:M，由编译器先聚合防膨胀）
_SUPPORTED_CARDINALITIES = {"1:1", "1:N", "N:1", "N:M"}
_FORMULA_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_JOIN_HOP_COST = 100
_PRIMARY_DEVIATION_COST = 30
DEFAULT_DATASOURCE_ID = "ds_default_pg"


class RoutingError(ValueError):
    """路由失败（语义字段缺失、拓扑不连通、公式依赖异常等）。"""


class CrossDatasourceJoinError(RoutingError):
    """跨物理数据源关联守卫：单次查询仅允许访问同一物理数据源。"""


class UnrelatedEntitiesError(RoutingError):
    """逻辑实体关系图白名单拦截：实体间无连通路径时禁止强行拼 JOIN。"""

    def __init__(self, entities: list[str], message: str | None = None) -> None:
        self.entities = [str(item) for item in entities if str(item)]
        default_message = (
            f"【{'】与【'.join(self.entities) or '未知实体'}】之间未配置业务关联，无法合并查询"
        )
        self.message = str(message or default_message)
        super().__init__(self.message)


class CrossDatasourceNotSupportedError(RoutingError):
    """严格单库守卫：不存在可完整覆盖全部所需字段的单一物理数据源。"""

    def __init__(self, datasources: list[str], message: str | None = None) -> None:
        self.datasources = [str(item) for item in datasources if str(item)]
        detail = "、".join(self.datasources) if self.datasources else "多个物理数据源"
        self.message = str(
            message
            or (
                f"所选指标分属多个物理数据源（{detail}），当前仅支持同库查询，"
                "如需合并分析请在数据映射层补充同源维度映射"
            )
        )
        super().__init__(self.message)


class DegradedMetricError(RoutingError):
    """语义字段或其依赖语义字段已熔断维护，无任何健康映射可用。"""

    def __init__(
        self,
        message: str,
        *,
        degraded_pools: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.degraded_pools = list(degraded_pools or [])


def resolve_route_datasource(
    objects: dict[str, dict[str, Any]],
    object_ids: list[str],
    datasources: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, str, str | None]:
    """校验路由涉及对象属于同一物理数据源，返回 (datasource_id, dialect, ds_name)。"""
    ds_order: list[str] = []
    objects_by_ds: dict[str, list[str]] = {}
    for obj_id in object_ids:
        obj = objects.get(obj_id) or {}
        ds_id = str(obj.get("datasource_id") or DEFAULT_DATASOURCE_ID).strip()
        if not ds_id:
            ds_id = DEFAULT_DATASOURCE_ID
        if ds_id not in objects_by_ds:
            objects_by_ds[ds_id] = []
            ds_order.append(ds_id)
        objects_by_ds[ds_id].append(obj_id)

    if len(ds_order) > 1:
        detail = "；".join(
            f"{ds_id}({', '.join(objects_by_ds[ds_id])})" for ds_id in ds_order
        )
        raise CrossDatasourceJoinError(
            f"检测到跨物理数据源关联（{detail}），单次查询仅允许访问同一物理数据源，禁止跨库 JOIN"
        )

    ds_id = ds_order[0] if ds_order else DEFAULT_DATASOURCE_ID
    ds_row = (datasources or {}).get(ds_id) or {}
    dialect = str(ds_row.get("dialect") or "postgres").strip().lower()
    if dialect in ("postgresql", "pg"):
        dialect = "postgres"
    ds_name = str(ds_row.get("ds_name") or "") or None
    return ds_id, dialect, ds_name


@dataclass
class JoinStep:
    """一步连接：left 为已加入查询的对象，right 为通过该边新加入的对象。"""

    left_obj_id: str
    right_obj_id: str
    cardinality: str
    join_keys: list[dict[str, str]]
    relation_label: str = ""
    time_align_mode: str = "NONE"
    route_priority: str = "NORMAL"
    join_type: str = "INNER"


@dataclass
class RoutePlan:
    """路由结果。"""

    required_pools: list[str]
    objects: list[str]
    joins: list[JoinStep] = field(default_factory=list)
    is_downgraded: bool = False
    downgrade_reason: str | None = None
    primary_objects: list[str] = field(default_factory=list)
    requires_pre_agg: bool = False
    fact_objects: list[str] = field(default_factory=list)
    fact_group_keys: dict[str, list[str]] = field(default_factory=dict)
    estimated_cost: float | None = None
    datasource_id: str = "ds_default_pg"
    dialect: str = "postgres"
    datasource_name: str | None = None
    failover_notes: list[dict[str, Any]] = field(default_factory=list)
    effective_mappings: dict[str, dict[str, Any]] = field(default_factory=dict)
    entity_paths: list[dict[str, Any]] = field(default_factory=list)
    join_strategy: str = "ANCHOR_JOIN"
    join_strategy_reason: str | None = None
    snapshot_object_id: str | None = None
    anchor_object_id: str | None = None

    @property
    def selected_objects(self) -> list[str]:
        """兼容别名：参与查询的数据对象顺序列表。"""
        return self.objects

    @property
    def join_path(self) -> list[JoinStep]:
        """兼容别名：连接步骤列表。"""
        return self.joins


def _parse_join_keys(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, str):
        try:
            keys = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RoutingError(f"meta_join_edge.join_keys 解析失败：{raw!r}") from exc
    else:
        keys = raw
    if not isinstance(keys, list) or not keys:
        raise RoutingError("meta_join_edge.join_keys 必须为非空数组")
    normalized: list[dict[str, str]] = []
    for key in keys:
        if (
            not isinstance(key, dict)
            or not key.get("left_field")
            or not key.get("right_field")
        ):
            raise RoutingError("meta_join_edge.join_keys 元素必须包含 left_field/right_field")
        normalized.append(
            {"left_field": str(key["left_field"]), "right_field": str(key["right_field"])}
        )
    return normalized


def _pool_kind(pool: dict[str, Any]) -> str:
    return str(pool.get("pool_kind") or "BASE").upper()


def _parse_text_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            parsed = [item.strip() for item in value.split(",") if item.strip()]
    else:
        parsed = value
    if isinstance(parsed, (list, tuple, set)):
        return [str(item).strip() for item in parsed if str(item).strip()]
    return []


def _formula_dependencies(pool: dict[str, Any]) -> list[str]:
    deps = _parse_text_list(pool.get("formula_deps"))
    if deps:
        return deps
    expr = str(pool.get("formula_expr") or "")
    return list(dict.fromkeys(_FORMULA_PLACEHOLDER_RE.findall(expr)))


def _expand_required_pools(
    original_pools: list[str],
    pools: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """展开衍生公式依赖，返回 (全量涉及语义字段, 需物理路由的基础语义字段)。"""
    expanded: list[str] = []
    physical: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(pool_id: str, stack: list[str]) -> None:
        if pool_id in visiting:
            cycle = " -> ".join(stack + [pool_id])
            raise RoutingError(f"衍生公式存在循环依赖：{cycle}")
        if pool_id in visited:
            return
        pool = pools.get(pool_id)
        if pool is None:
            raise RoutingError(f"存在未定义语义字段：{pool_id}")
        if pool.get("status") != "ACTIVE":
            raise RoutingError(f"语义字段未启用：{pool_id}")
        visiting.add(pool_id)
        if pool_id not in expanded:
            expanded.append(pool_id)
        present = any(item == pool_id for item in stack)
        if present:
            raise RoutingError(f"衍生公式存在循环依赖：{' -> '.join(stack + [pool_id])}")
        if _pool_kind(pool) == "FORMULA":
            deps = _formula_dependencies(pool)
            if not deps:
                raise RoutingError(f"衍生公式池 {pool_id} 缺少 formula_deps/formula_expr 依赖")
            for dep in deps:
                visit(dep, stack + [pool_id])
        else:
            if pool_id not in physical:
                physical.append(pool_id)
        visiting.remove(pool_id)
        visited.add(pool_id)

    for pool_id in original_pools:
        visit(pool_id, [])
    return expanded, physical


def _is_connected(
    nodes: set[str],
    adjacency: dict[str, list[tuple[str, dict[str, Any], bool]]],
    root: str,
) -> bool:
    visited = {root}
    queue: deque[str] = deque([root])
    while queue:
        current = queue.popleft()
        for neighbor, _, _ in adjacency.get(current, []):
            if neighbor not in nodes or neighbor in visited:
                continue
            visited.add(neighbor)
            queue.append(neighbor)
    return visited == nodes


def _build_tree_joins(
    selected_nodes: set[str],
    root: str,
    adjacency: dict[str, list[tuple[str, dict[str, Any], bool]]],
) -> tuple[list[JoinStep], list[str]]:
    visited: set[str] = {root}
    parent: dict[str, tuple[str, dict[str, Any], bool]] = {}
    discovery_order: list[str] = []
    queue: deque[str] = deque([root])
    while queue:
        current = queue.popleft()
        for neighbor, edge, reversed_dir in adjacency.get(current, []):
            if neighbor not in selected_nodes or neighbor in visited:
                continue
            visited.add(neighbor)
            parent[neighbor] = (current, edge, reversed_dir)
            discovery_order.append(neighbor)
            queue.append(neighbor)

    joins: list[JoinStep] = []
    objects_order: list[str] = [root]
    for child in discovery_order:
        parent_node, edge, reversed_dir = parent[child]
        raw_keys = _parse_join_keys(edge["join_keys"])
        if reversed_dir:
            oriented_keys = [
                {"left_field": key["right_field"], "right_field": key["left_field"]}
                for key in raw_keys
            ]
        else:
            oriented_keys = raw_keys
        joins.append(
            JoinStep(
                left_obj_id=parent_node,
                right_obj_id=child,
                cardinality=edge["cardinality"],
                join_keys=oriented_keys,
                relation_label=str(edge.get("relation_label") or ""),
                time_align_mode=str(edge.get("time_align_mode") or "NONE"),
                route_priority=str(edge.get("route_priority") or "NORMAL"),
                join_type=str(edge.get("join_type") or "INNER"),
            )
        )
        objects_order.append(child)
    return joins, objects_order


def _compute_aggregation_plan(
    dsl: QueryDSL,
    pools: dict[str, dict[str, Any]],
    objects_order: list[str],
    joins: list[JoinStep],
    mapping_rows: list[dict[str, Any]],
    active_objects: dict[str, dict[str, Any]],
) -> tuple[bool, list[str], dict[str, list[str]]]:
    """检测是否需要先聚合防膨胀，并计算事实对象局部 Group Keys（物理字段名）。"""
    time_axis_pools = {
        pool_id
        for pool_id, pool in pools.items()
        if bool(pool.get("is_time_axis")) and pool.get("status") == "ACTIVE"
    }
    mapping_lookup: dict[tuple[str, str], str] = {}
    selected_set = set(objects_order)
    fact_set: set[str] = set()
    for mapping in mapping_rows:
        obj_id = mapping["obj_id"]
        pool_id = mapping["pool_id"]
        if obj_id not in active_objects or obj_id not in selected_set:
            continue
        if pool_id not in pools or pools[pool_id].get("status") != "ACTIVE":
            continue
        mapping_lookup.setdefault((pool_id, obj_id), str(mapping["field_name"]))
        if pool_id in time_axis_pools:
            fact_set.add(obj_id)

    # 若关联涉及 N:M 边但两端均无时间轴映射，仍按多行事实对象纳入预聚合
    if any(step.cardinality == "N:M" for step in joins) and not fact_set:
        for step in joins:
            if step.cardinality == "N:M":
                for endpoint in (step.left_obj_id, step.right_obj_id):
                    if endpoint in selected_set and endpoint in active_objects:
                        fact_set.add(endpoint)

    fact_objects = [obj_id for obj_id in objects_order if obj_id in fact_set]
    formula_pools = {
        pid for pid, pool in pools.items() if _pool_kind(pool) == "FORMULA"
    }
    referenced_pools = set(dsl.collect_pool_ids())
    has_aggregation = (
        any(pid in formula_pools for pid in referenced_pools)
        or any(item.agg != "NONE" for item in dsl.select)
        or any(
            cond.agg != "NONE" for cond in (dsl.filters.conditions if dsl.filters else [])
        )
        or any(item.agg != "NONE" for item in dsl.order_by)
    )
    has_nm_edge = any(step.cardinality == "N:M" for step in joins)
    requires_pre_agg = bool(
        has_aggregation and (len(fact_objects) >= 2 or has_nm_edge)
    )

    join_fields_by_obj: dict[str, list[str]] = {obj_id: [] for obj_id in objects_order}
    for step in joins:
        for key in step.join_keys:
            left_field = key["left_field"]
            right_field = key["right_field"]
            if (
                step.left_obj_id in join_fields_by_obj
                and left_field not in join_fields_by_obj[step.left_obj_id]
            ):
                join_fields_by_obj[step.left_obj_id].append(left_field)
            if (
                step.right_obj_id in join_fields_by_obj
                and right_field not in join_fields_by_obj[step.right_obj_id]
            ):
                join_fields_by_obj[step.right_obj_id].append(right_field)

    selected_dims_by_obj: dict[str, list[str]] = {
        obj_id: [] for obj_id in objects_order
    }
    for item in dsl.select:
        if item.agg != "NONE":
            continue
        for obj_id in fact_objects:
            field_name = mapping_lookup.get((item.pool_id, obj_id))
            if field_name and field_name not in selected_dims_by_obj[obj_id]:
                selected_dims_by_obj[obj_id].append(field_name)

    group_keys: dict[str, list[str]] = {}
    for obj_id in fact_objects:
        fields: list[str] = []
        for field_name in join_fields_by_obj.get(obj_id, []) + selected_dims_by_obj.get(
            obj_id, []
        ):
            if field_name not in fields:
                fields.append(field_name)
        group_keys[obj_id] = fields
    return requires_pre_agg, fact_objects, group_keys


def _select_steiner_subset(
    active_ids: list[str],
    active_objects: dict[str, dict[str, Any]],
    physical_pools: list[str],
    pools: dict[str, dict[str, Any]],
    primary_by_pool: dict[str, str],
    coverage_by_pool: dict[str, set[str]],
    adjacency: dict[str, list[tuple[str, dict[str, Any], bool]]],
) -> tuple[set[str], float] | None:
    """枚举覆盖子图并按综合代价选取最优方案（近似 Steiner Tree）。"""
    node_count = len(active_ids)
    best_key: tuple[Any, ...] | None = None
    best_nodes: set[str] | None = None
    best_cost: float | None = None

    # 活跃对象规模较大时退回以主映射对象为种子的贪心/最短路方案，避免组合爆炸
    if node_count > 16:
        seed = set(primary_by_pool[p] for p in physical_pools)
        # 逐对补齐连通路径（BFS 最短路）
        for target in list(seed):
            if target in seed:
                continue
        start = next(iter(seed))
        nodes = {start}
        for target in seed - {start}:
            parent: dict[str, tuple[str, Any, bool]] = {}
            queue: deque[str] = deque([start])
            visited = {start}
            while queue and target not in visited:
                current = queue.popleft()
                for neighbor, edge, rev in adjacency.get(current, []):
                    if neighbor in visited:
                        continue
                    visited.add(neighbor)
                    parent[neighbor] = (current, edge, rev)
                    queue.append(neighbor)
            if target not in visited:
                return None
            cursor = target
            while cursor != start:
                nodes.add(cursor)
                cursor = parent[cursor][0]
        deviation = sum(1 for p in physical_pools if primary_by_pool[p] not in nodes)
        node_weight = sum(int(active_objects[oid].get("layer_weight") or 10) for oid in nodes)
        cost = float(_JOIN_HOP_COST * (len(nodes) - 1) + _PRIMARY_DEVIATION_COST * deviation + node_weight)
        return nodes, cost

    for mask in range(1, 1 << node_count):
        selected = {active_ids[idx] for idx in range(node_count) if mask & (1 << idx)}
        valid = True
        for pool_id in physical_pools:
            if pools[pool_id].get("lock_level") == "HARD" and primary_by_pool[pool_id] not in selected:
                valid = False
                break
            if not (coverage_by_pool[pool_id] & selected):
                valid = False
                break
        if not valid:
            continue
        root = next(
            (primary_by_pool[p] for p in physical_pools if primary_by_pool[p] in selected),
            sorted(selected)[0],
        )
        if not _is_connected(selected, adjacency, root):
            continue
        hops = len(selected) - 1
        deviation = sum(1 for p in physical_pools if primary_by_pool[p] not in selected)
        node_weight = sum(int(active_objects[oid].get("layer_weight") or 10) for oid in selected)
        cost = float(_JOIN_HOP_COST * hops + _PRIMARY_DEVIATION_COST * deviation + node_weight)
        key = (cost, hops, deviation, node_weight, tuple(sorted(selected)))
        if best_key is None or key < best_key:
            best_key = key
            best_nodes = selected
            best_cost = cost
    if best_nodes is None or best_cost is None:
        return None
    return best_nodes, best_cost


def _transitive_deps(
    pool_id: str,
    pools: dict[str, dict[str, Any]],
    seen: set[str] | None = None,
) -> set[str]:
    """收集语义字段的传递依赖池集合（用于定位受影响公式池）。"""
    visited = set(seen or set())
    result: set[str] = set()
    stack = [pool_id]
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        pool = pools.get(current) or {}
        if _pool_kind(pool) != "FORMULA":
            continue
        for dep in _formula_dependencies(pool):
            if dep not in result:
                result.add(dep)
                stack.append(dep)
    return result


def _build_degraded_pools_payload(
    broken_pool_id: str,
    broken_obj_ids: list[str],
    expanded_pools: list[str],
    pools: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """构建 DegradedMetricError 携带的 degraded_pools（含受影响衍生公式池）。"""
    pool = pools.get(broken_pool_id) or {}
    pool_name = str(pool.get("pool_name") or broken_pool_id)
    obj_text = "、".join(broken_obj_ids) if broken_obj_ids else "无健康映射"
    reason = f"依赖数据对象已熔断维护：{obj_text}"
    degraded: list[dict[str, Any]] = [
        {
            "pool_id": broken_pool_id,
            "pool_name": pool_name,
            "synonyms": [str(item) for item in (pool.get("synonyms") or [])],
            "domain_id": str(pool.get("domain_id") or ""),
            "reason": reason,
            "object_ids": list(broken_obj_ids),
        }
    ]
    for pool_id in expanded_pools:
        if pool_id == broken_pool_id:
            continue
        candidate = pools.get(pool_id) or {}
        if _pool_kind(candidate) != "FORMULA":
            continue
        if broken_pool_id not in _transitive_deps(pool_id, pools):
            continue
        degraded.append(
            {
                "pool_id": pool_id,
                "pool_name": str(candidate.get("pool_name") or pool_id),
                "synonyms": [str(item) for item in (candidate.get("synonyms") or [])],
                "domain_id": str(candidate.get("domain_id") or ""),
                "reason": f"依赖语义字段 {pool_name} 已熔断维护",
            }
        )
    return degraded


_CARDINALITY_INVERSE = {"1:1": "1:1", "1:N": "N:1", "N:1": "1:N", "N:M": "N:M"}
_BINDING_ROLE_ORDER = {"ANCHOR": 0, "SNAPSHOT": 1, "WIDE_COPY": 2}

SQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SQL_FILTER_KEYWORDS = {
    "in",
    "not",
    "and",
    "or",
    "is",
    "null",
    "like",
    "ilike",
    "between",
    "true",
    "false",
    "case",
    "when",
    "then",
    "else",
    "end",
    "coalesce",
    "lower",
    "upper",
    "cast",
    "as",
    "distinct",
    "param",
}


def _resolve_auth_user_safe(user_id: str | AuthUser | None) -> AuthUser:
    if isinstance(user_id, AuthUser):
        return user_id
    if user_id is None or str(user_id).strip() == "":
        return resolve_auth_user("admin")
    try:
        return resolve_auth_user(str(user_id))
    except AuthError as exc:
        raise RoutingError(f"未知用户身份：{user_id!r}") from exc


def _rule_bypasses_rls(rule: dict[str, Any], auth_user: AuthUser) -> bool:
    roles = {str(role).strip().upper() for role in auth_user.roles if str(role).strip()}
    bypass = {
        str(role).strip().upper()
        for role in _parse_text_list(rule.get("allow_bypass_roles"))
    }
    return bool(roles & bypass)


def _parse_rls_filter_columns(rule: dict[str, Any]) -> set[str]:
    expr = str(rule.get("filter_expr") or "")
    if not expr.strip():
        return set()
    cleaned = re.sub(r"'(?:[^']|'')*'", " ", expr)
    cleaned = re.sub(r":[A-Za-z_][A-Za-z0-9_]*", " :param ", cleaned)
    columns: set[str] = set()
    for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", cleaned):
        lowered = token.lower()
        if lowered in _SQL_FILTER_KEYWORDS:
            continue
        columns.add(lowered)
    return columns


def _parse_select_columns_from_template(template: str) -> set[str] | None:
    """解析 sql_template 中显式 SELECT 列；SELECT * 或无法判定时返回 None。"""
    text = re.sub(r"/\*.*?\*/", " ", str(template or ""), flags=re.S)
    match = re.search(r"\bselect\b(.*?)\bfrom\b", text, flags=re.I | re.S)
    if not match:
        return None
    select_part = match.group(1).strip()
    if not select_part or "*" in select_part:
        return None
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in select_part:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if current:
        parts.append("".join(current))
    columns: set[str] = set()
    for raw_part in parts:
        part = raw_part.strip()
        if not part:
            continue
        part = re.sub(r"^(?:distinct|all)\s+", "", part, flags=re.I).strip()
        part = re.split(r"\s+as\s+", part, maxsplit=1, flags=re.I)[0].strip()
        tokens = part.split()
        token = tokens[0] if tokens else ""
        if "(" in token or token in {
            "case",
            "cast",
            "coalesce",
            "nullif",
        }:
            continue
        token = token.strip('"')
        if "." in token:
            token = token.rsplit(".", 1)[-1].strip('"')
        if SQL_IDENTIFIER_RE.match(token):
            columns.add(token.lower())
    return columns if columns else None


def _load_object_physical_columns(
    obj_id: str,
    obj: dict[str, Any],
    datasource_id: str | None = None,
    cache: dict[tuple[str, str], set[str]] | None = None,
) -> set[str]:
    table_name = str(obj.get("table_name") or "").strip()
    cache_key = (obj_id, table_name.lower())
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    columns: set[str] = set()
    for field in ("physical_columns", "columns", "column_names"):
        raw = obj.get(field)
        if isinstance(raw, (list, tuple, set)):
            columns.update(str(item).strip().lower() for item in raw if str(item).strip())
        elif isinstance(raw, str) and raw.strip():
            columns.update(
                item.strip().lower()
                for item in raw.split(",")
                if item.strip()
            )
    if not columns:
        parsed = _parse_select_columns_from_template(str(obj.get("sql_template") or ""))
        if parsed is not None:
            columns = parsed
    if not columns and table_name:
        try:
            conn = get_warehouse_ro_conn()
            try:
                rows = conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE lower(table_name) = lower(%s)",
                    (table_name,),
                ).fetchall()
            finally:
                conn.close()
            columns = {
                str(row["column_name"] if isinstance(row, dict) else row[0]).strip().lower()
                for row in rows or []
                if str(row["column_name"] if isinstance(row, dict) else row[0]).strip()
            }
        except Exception:  # noqa: BLE001 - 元仓不可用时按未知列处理（安全回退 ANCHOR_JOIN）
            columns = set()
    if cache is not None:
        cache[cache_key] = set(columns)
    return columns


def _rls_requirements_for_object(
    obj: dict[str, Any],
    rls_rules: dict[str, dict[str, Any]],
    auth_user: AuthUser,
) -> tuple[list[str], set[str], str | None]:
    """返回 (生效策略列表, 所需物理列集合, 错误原因)。"""
    policy_key = str(obj.get("rls_policy_key") or "").strip()
    if not policy_key:
        return [], set(), None
    rule = rls_rules.get(policy_key)
    if rule is None:
        return [], set(), f"RLS 策略不存在或未启用：{policy_key}"
    if not bool(rule.get("is_active", True)) or str(rule.get("status") or "ACTIVE").upper() != "ACTIVE":
        return [], set(), f"RLS 策略未激活：{policy_key}"
    if _rule_bypasses_rls(rule, auth_user):
        return [], set(), None
    columns = _parse_rls_filter_columns(rule)
    return [policy_key], columns, None


def _rules_missing_on_snapshot(
    resolved_rules: list[dict[str, Any]],
    snapshot_obj_id: str,
    mapping_by_pool_obj: dict[tuple[str, str], dict[str, Any]],
) -> str | None:
    for rule in resolved_rules or []:
        rule_type = str(rule.get("rule_type") or "").upper()
        if rule_type not in {"NAMED_FILTER", "DEFAULT_SCOPE"}:
            continue
        constraints = rule_engine.extract_rule_constraints([rule])
        for condition in constraints.get("conditions") or []:
            pool_id = str(condition.get("pool_id") or "")
            mapping = mapping_by_pool_obj.get((pool_id, snapshot_obj_id))
            if mapping is None or not str(mapping.get("field_name") or "").strip():
                return f"规则 {rule.get('rule_id')} 依赖字段 {pool_id} 在快照对象 {snapshot_obj_id} 上无映射"
        time_range = constraints.get("time_range")
        if isinstance(time_range, dict) and time_range.get("time_pool_id"):
            time_pool = str(time_range.get("time_pool_id"))
            mapping = mapping_by_pool_obj.get((time_pool, snapshot_obj_id))
            if mapping is None or not str(mapping.get("field_name") or "").strip():
                return f"规则 {rule.get('rule_id')} 默认时间字段 {time_pool} 在快照对象 {snapshot_obj_id} 上无映射"
    return None


def _check_snapshot_smart_eligible(
    snapshot_obj_id: str,
    anchor_obj_id: str | None,
    *,
    physical_pools: list[str],
    mapping_by_pool_obj: dict[tuple[str, str], dict[str, Any]],
    objects: dict[str, dict[str, Any]],
    rls_rules: dict[str, dict[str, Any]],
    auth_user: AuthUser,
    resolved_rules: list[dict[str, Any]],
    datasource_id: str | None,
    columns_cache: dict[tuple[str, str], set[str]],
) -> tuple[bool, str | None]:
    # 条件 1：全部查询字段（含规则引用的结构化过滤字段）在快照对象上有有效映射
    for pool_id in physical_pools:
        mapping = mapping_by_pool_obj.get((pool_id, snapshot_obj_id))
        if mapping is None or not str(mapping.get("field_name") or "").strip():
            return False, f"语义字段 {pool_id} 在快照对象 {snapshot_obj_id} 上缺少有效物理映射"

    snapshot_obj = objects.get(snapshot_obj_id) or {}
    anchor_obj = objects.get(anchor_obj_id) if anchor_obj_id else None

    # 条件 2：当前用户生效的 RLS 列在快照对象上存在且语义等价
    snapshot_policies, snapshot_columns_needed, snapshot_error = (
        _rls_requirements_for_object(snapshot_obj, rls_rules, auth_user)
    )
    if snapshot_error:
        return False, snapshot_error
    if snapshot_policies:
        return (
            False,
            f"当前用户命中 RLS 行级隔离策略 {snapshot_policies}，需回退主表 Anchor 关联以确保权限语义一致",
        )
    if isinstance(anchor_obj, dict):
        anchor_policies, anchor_columns, anchor_error = _rls_requirements_for_object(
            anchor_obj, rls_rules, auth_user
        )
        if anchor_error:
            return False, anchor_error
        if anchor_policies:
            return (
                False,
                f"当前用户命中主表 RLS 行级隔离策略 {anchor_policies}，必须锚定主表 Anchor JOIN",
            )
    else:
        anchor_columns = set()
    required_rls_columns = set(anchor_columns) | set(snapshot_columns_needed)
    if required_rls_columns:
        snapshot_physical_columns = _load_object_physical_columns(
            snapshot_obj_id,
            snapshot_obj,
            datasource_id,
            columns_cache,
        )
        if not snapshot_physical_columns:
            return False, "快照对象物理列未知，无法确认 RLS 列可下推"
        missing_rls = sorted(required_rls_columns - snapshot_physical_columns)
        if missing_rls:
            return (
                False,
                f"RLS 依赖列 {missing_rls} 在快照对象 {snapshot_obj_id} 上不存在",
            )

    # 条件 3：本次触发的 NAMED_FILTER / DEFAULT_SCOPE 所需列均在快照对象上存在
    missing_rule = _rules_missing_on_snapshot(
        resolved_rules, snapshot_obj_id, mapping_by_pool_obj
    )
    if missing_rule:
        return False, missing_rule
    return True, None


def _invert_cardinality(cardinality: Any) -> str:
    text = str(cardinality or "1:1").strip().upper()
    return _CARDINALITY_INVERSE.get(text, text)


def _reverse_join_step(step: JoinStep) -> JoinStep:
    return JoinStep(
        left_obj_id=step.right_obj_id,
        right_obj_id=step.left_obj_id,
        cardinality=_invert_cardinality(step.cardinality),
        join_keys=[
            {"left_field": key["right_field"], "right_field": key["left_field"]}
            for key in step.join_keys
        ],
        relation_label=step.relation_label,
        time_align_mode=step.time_align_mode,
        route_priority=step.route_priority,
        join_type=step.join_type,
    )


def _parse_entity_relation_join_keys(raw: Any) -> list[tuple[str, str]]:
    if isinstance(raw, str):
        try:
            keys = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RoutingError(f"meta_entity_relation.join_keys_json 解析失败：{raw!r}") from exc
    else:
        keys = raw
    if isinstance(keys, dict):
        keys = [keys]
    if not isinstance(keys, list) or not keys:
        raise RoutingError("meta_entity_relation.join_keys_json 必须为非空逻辑键数组")
    pairs: list[tuple[str, str]] = []
    for item in keys:
        if not isinstance(item, dict):
            continue
        source_key = str(
            item.get("source_key")
            or item.get("left_field")
            or item.get("left")
            or item.get("source")
            or item.get("source_col")
            or ""
        ).strip()
        target_key = str(
            item.get("target_key")
            or item.get("right_field")
            or item.get("right")
            or item.get("target")
            or item.get("target_col")
            or ""
        ).strip()
        if source_key and target_key:
            pairs.append((source_key, target_key))
    if not pairs:
        raise RoutingError("meta_entity_relation.join_keys_json 缺少合法的 source_key/target_key")
    return pairs


def _route_by_entity_graph(
    dsl: QueryDSL,
    expanded_pools: list[str],
    physical_pools: list[str],
    pools: dict[str, dict[str, Any]],
    mapping_rows: list[dict[str, Any]],
    healthy_objects: dict[str, dict[str, Any]],
    active_objects: dict[str, dict[str, Any]],
    datasources: dict[str, dict[str, Any]],
    entities: dict[str, dict[str, Any]],
    bindings: list[dict[str, Any]],
    entity_relations: list[dict[str, Any]],
    *,
    auth_user: AuthUser | None = None,
    rls_rules: dict[str, dict[str, Any]] | None = None,
    resolved_rules: list[dict[str, Any]] | None = None,
    physical_columns_cache: dict[tuple[str, str], set[str]] | None = None,
) -> RoutePlan | None:
    """双层下降路由器：实体图白名单校验 + 严格单库守卫 + 1:N 锚点确定性下降。"""
    # 0) 若存在旧语义字段未绑定 entity_id，平滑回退原有对象路由（100% 向后兼容）
    pool_entity: dict[str, str] = {}
    for pool_id in physical_pools:
        entity_id = str((pools.get(pool_id) or {}).get("entity_id") or "").strip()
        if not entity_id:
            return None
        pool_entity[pool_id] = entity_id
    if not physical_pools:
        return None
    required_entities = list(dict.fromkeys(pool_entity[p] for p in physical_pools))

    def entity_name(entity_id: str) -> str:
        row = entities.get(entity_id) or {}
        return str(row.get("entity_name") or entity_id)

    # 1) Step 1：逻辑实体关系图白名单校验与最小连通子图
    active_relations: list[dict[str, Any]] = []
    for relation in entity_relations or []:
        if not bool(relation.get("is_active", True)):
            continue
        source_id = str(relation.get("source_entity_id") or "").strip()
        target_id = str(relation.get("target_entity_id") or "").strip()
        if not source_id or not target_id or source_id == target_id:
            continue
        item = dict(relation)
        item["source_entity_id"] = source_id
        item["target_entity_id"] = target_id
        active_relations.append(item)
    active_relations.sort(key=lambda item: (str(item.get("relation_id") or ""), str(item.get("target_entity_id") or "")))

    entity_adjacency: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    pair_relations: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for relation in active_relations:
        source_id = str(relation["source_entity_id"])
        target_id = str(relation["target_entity_id"])
        entity_adjacency.setdefault(source_id, []).append((target_id, relation))
        entity_adjacency.setdefault(target_id, []).append((source_id, relation))
        pair_key = tuple(sorted((source_id, target_id)))
        pair_relations.setdefault(pair_key, []).append(relation)

    tree_edges: list[tuple[str, str, dict[str, Any]]] = []
    if len(required_entities) > 1:
        root_entity = required_entities[0]
        parent_map: dict[str, tuple[str, dict[str, Any]]] = {}
        bfs_order = [root_entity]
        queue: deque[str] = deque([root_entity])
        while queue:
            current = queue.popleft()
            for neighbor, relation in sorted(
                entity_adjacency.get(current, []),
                key=lambda item: (str(item[1].get("relation_id") or ""), item[0]),
            ):
                if neighbor in parent_map or neighbor == root_entity:
                    continue
                parent_map[neighbor] = (current, relation)
                bfs_order.append(neighbor)
                queue.append(neighbor)
        unreachable = [eid for eid in required_entities if eid not in parent_map and eid != root_entity]
        if unreachable:
            isolated_names = [entity_name(root_entity), entity_name(unreachable[0])]
            message = (
                f"【{isolated_names[0]}】与【{isolated_names[1]}】之间未配置业务关联，无法合并查询"
            )
            if len(unreachable) > 1:
                extras = "、".join(f"【{entity_name(eid)}】" for eid in unreachable[1:])
                message += f"（另与{extras}之间亦未配置业务关联）"
            raise UnrelatedEntitiesError(sorted(required_entities), message)

        edge_map: dict[str, tuple[str, str, dict[str, Any]]] = {}
        for entity_id in required_entities:
            if entity_id == root_entity:
                continue
            cursor = entity_id
            while cursor != root_entity:
                parent_entity, relation = parent_map[cursor]
                edge_key = str(relation.get("relation_id") or f"{parent_entity}->{cursor}")
                edge_map[edge_key] = (parent_entity, cursor, relation)
                cursor = parent_entity
        # 剪除不承载必需实体的悬挂叶子，保留真正的最小连通子树
        changed = True
        while changed:
            changed = False
            degree: dict[str, int] = {}
            for parent_entity, child_entity, _relation in edge_map.values():
                degree[parent_entity] = degree.get(parent_entity, 0) + 1
                degree[child_entity] = degree.get(child_entity, 0) + 1
            for edge_key, (parent_entity, child_entity, _relation) in list(edge_map.items()):
                if parent_entity not in required_entities and degree.get(parent_entity, 0) <= 1:
                    del edge_map[edge_key]
                    changed = True
                    break
                if child_entity not in required_entities and degree.get(child_entity, 0) <= 1:
                    del edge_map[edge_key]
                    changed = True
                    break
        order_index = {entity_id: idx for idx, entity_id in enumerate(bfs_order)}
        tree_edges = sorted(
            edge_map.values(),
            key=lambda item: (
                order_index.get(item[0], 999),
                order_index.get(item[1], 999),
                str(item[2].get("relation_id") or ""),
            ),
        )
        for parent_entity, child_entity, _relation in tree_edges:
            pair_key = tuple(sorted((parent_entity, child_entity)))
            parallel = pair_relations.get(pair_key, [])
            if len(parallel) > 1:
                relation_ids = "、".join(str(item.get("relation_id") or "") for item in parallel)
                raise RoutingError(
                    f"实体【{entity_name(parent_entity)}】与【{entity_name(child_entity)}】之间存在多条等权关联路径"
                    f"（{relation_ids}），请在实体关系配置中指定优先路径后再查询"
                )

    entity_paths: list[dict[str, Any]] = []
    for _parent_entity, _child_entity, relation in tree_edges:
        entity_paths.append(
            {
                "source_entity": entity_name(str(relation.get("source_entity_id") or "")),
                "relation_label": str(relation.get("relation_label") or ""),
                "target_entity": entity_name(str(relation.get("target_entity_id") or "")),
                "cardinality": str(relation.get("cardinality") or "1:N"),
            }
        )

    # 绑定按实体与对象归一化（仅活跃对象进入候选，健康对象参与路由）
    bindings_by_entity_active: dict[str, list[dict[str, Any]]] = {}
    binding_by_entity_obj: dict[tuple[str, str], dict[str, Any]] = {}
    for binding in bindings or []:
        entity_id = str(binding.get("entity_id") or "").strip()
        object_id = str(binding.get("object_id") or "").strip()
        if not entity_id or not object_id:
            continue
        obj = active_objects.get(object_id)
        if obj is None:
            continue
        normalized = dict(binding)
        normalized["object_id"] = object_id
        normalized["_ds"] = str(obj.get("datasource_id") or DEFAULT_DATASOURCE_ID).strip() or DEFAULT_DATASOURCE_ID
        normalized["_healthy"] = object_id in healthy_objects
        raw_grain = (
            binding.get("grain_cols")
            if binding.get("grain_cols") is not None
            else binding.get("grain_cols_json")
        )
        normalized["grain_cols"] = _parse_text_list(raw_grain)
        bindings_by_entity_active.setdefault(entity_id, []).append(normalized)
        binding_by_entity_obj[(entity_id, object_id)] = normalized

    mapping_by_pool_obj: dict[tuple[str, str], dict[str, Any]] = {}
    mappings_by_obj: dict[str, list[dict[str, Any]]] = {}
    all_mapping_pairs: set[tuple[str, str]] = set()
    for mapping in mapping_rows:
        pool_id = str(mapping.get("pool_id") or "")
        obj_id = str(mapping.get("obj_id") or "")
        if not pool_id or not obj_id:
            continue
        all_mapping_pairs.add((pool_id, obj_id))
        if obj_id not in healthy_objects:
            continue
        mapping_by_pool_obj.setdefault((pool_id, obj_id), mapping)
        mappings_by_obj.setdefault(obj_id, []).append(mapping)

    known_fields_by_obj: dict[str, set[str]] = {obj_id: set() for obj_id in healthy_objects}
    for obj_id, mappings in mappings_by_obj.items():
        for mapping in mappings:
            field_name = str(mapping.get("field_name") or "").strip()
            if field_name:
                known_fields_by_obj[obj_id].add(field_name)
    for binding in bindings_by_entity_active.values():
        for item in binding:
            obj_id = str(item.get("object_id") or "")
            if not item.get("_healthy") or obj_id not in known_fields_by_obj:
                continue
            business_key_col = str(item.get("business_key_col") or "").strip()
            if business_key_col:
                known_fields_by_obj[obj_id].add(business_key_col)
            for column in item.get("grain_cols") or []:
                known_fields_by_obj[obj_id].add(str(column))

    healthy_bindings_by_entity: dict[str, list[dict[str, Any]]] = {}
    for entity_id, items in bindings_by_entity_active.items():
        healthy_bindings_by_entity[entity_id] = [item for item in items if item.get("_healthy")]

    # 2) Step 2：严格单物理数据源分桶过滤
    candidate_objs_by_pool: dict[str, list[str]] = {}
    datasource_sets: list[set[str]] = []
    all_involved_datasources: set[str] = set()
    for pool_id in physical_pools:
        entity_id = pool_entity[pool_id]
        candidates: list[str] = []
        for binding in healthy_bindings_by_entity.get(entity_id, []):
            obj_id = str(binding.get("object_id") or "")
            if (pool_id, obj_id) in mapping_by_pool_obj and obj_id not in candidates:
                candidates.append(obj_id)
        if not candidates:
            broken_objs = sorted(
                {
                    str(binding.get("object_id") or "")
                    for binding in bindings_by_entity_active.get(entity_id, [])
                    if not binding.get("_healthy")
                    and (pool_id, str(binding.get("object_id") or "")) in all_mapping_pairs
                }
            )
            if broken_objs:
                pool_name = str((pools.get(pool_id) or {}).get("pool_name") or pool_id)
                degraded = _build_degraded_pools_payload(
                    pool_id, broken_objs, expanded_pools, pools
                )
                raise DegradedMetricError(
                    f"语义字段 {pool_name}（{pool_id}）依赖的数据对象已熔断维护："
                    + "、".join(broken_objs),
                    degraded_pools=degraded,
                )
            raise RoutingError(
                f"语义字段 {pool_id} 在实体【{entity_name(entity_id)}】下没有任何健康对象的可用映射"
            )
        candidate_objs_by_pool[pool_id] = candidates
        ds_set = {
            str(healthy_objects[obj_id].get("datasource_id") or DEFAULT_DATASOURCE_ID).strip()
            or DEFAULT_DATASOURCE_ID
            for obj_id in candidates
        }
        datasource_sets.append(ds_set)
        all_involved_datasources |= ds_set

    common_datasources = set.intersection(*datasource_sets) if datasource_sets else set()
    if not common_datasources:
        raise CrossDatasourceNotSupportedError(sorted(all_involved_datasources))

    def _anchor_binding(entity_id: str, ds_id: str) -> dict[str, Any] | None:
        candidates = [
            item
            for item in bindings_by_entity_active.get(entity_id, [])
            if item.get("_healthy")
            and str(item.get("_ds") or "") == ds_id
            and str(item.get("binding_role") or "").upper() == "ANCHOR"
        ]
        candidates.sort(
            key=lambda item: (int(item.get("binding_id") or 0), str(item.get("object_id") or ""))
        )
        return candidates[0] if candidates else None

    primary_hit_ds: dict[str, int] = {}
    anchor_hit_ds: dict[str, int] = {}
    for ds_id in common_datasources:
        primary_hits = 0
        for pool_id in physical_pools:
            for mapping in mapping_rows:
                if (
                    str(mapping.get("pool_id") or "") == pool_id
                    and bool(mapping.get("is_primary"))
                    and str(mapping.get("obj_id") or "") in healthy_objects
                    and str(mapping.get("obj_id") or "") in candidate_objs_by_pool[pool_id]
                    and (
                        str(healthy_objects[str(mapping.get("obj_id"))].get("datasource_id") or DEFAULT_DATASOURCE_ID)
                        .strip()
                        or DEFAULT_DATASOURCE_ID
                    )
                    == ds_id
                ):
                    primary_hits += 1
                    break
        primary_hit_ds[ds_id] = primary_hits
        anchor_hit_ds[ds_id] = sum(
            1 for entity_id in required_entities if _anchor_binding(entity_id, ds_id) is not None
        )
    chosen_ds = sorted(
        common_datasources,
        key=lambda ds_id: (-primary_hit_ds.get(ds_id, 0), -anchor_hit_ds.get(ds_id, 0), ds_id),
    )[0]

    bindings_by_entity_ds: dict[str, dict[str, dict[str, Any]]] = {}
    for entity_id in required_entities:
        items = {
            str(binding.get("object_id") or ""): binding
            for binding in bindings_by_entity_active.get(entity_id, [])
            if binding.get("_healthy") and str(binding.get("_ds") or "") == chosen_ds
        }
        if not items:
            raise RoutingError(
                f"实体【{entity_name(entity_id)}】在数据源 {chosen_ds} 下未配置可用的物理对象绑定"
            )
        bindings_by_entity_ds[entity_id] = items

    # Phase 10B 智能 0-JOIN 物理选表决策器：单一实体且查询列可由快照对象完整承载时免连主表
    auth_user_resolved = auth_user or resolve_auth_user("admin")
    rule_list = list(resolved_rules or [])
    columns_cache = physical_columns_cache if physical_columns_cache is not None else {}
    rls_map = rls_rules or {}
    smart_failure_reason: str | None = None
    if len(required_entities) == 1:
        entity_id = required_entities[0]
        ds_bindings = bindings_by_entity_ds.get(entity_id, {})
        anchor_binding = _anchor_binding(entity_id, chosen_ds)
        anchor_obj_id = (
            str(anchor_binding.get("object_id") or "")
            if anchor_binding is not None
            else None
        )
        if anchor_obj_id and anchor_obj_id not in ds_bindings:
            anchor_obj_id = None
        smart_candidates: list[str] = []
        for obj_id, binding in ds_bindings.items():
            role = str(binding.get("binding_role") or "").upper()
            if role != "SNAPSHOT":
                continue
            eligible, failure = _check_snapshot_smart_eligible(
                obj_id,
                anchor_obj_id,
                physical_pools=physical_pools,
                mapping_by_pool_obj=mapping_by_pool_obj,
                objects=healthy_objects,
                rls_rules=rls_map,
                auth_user=auth_user_resolved,
                resolved_rules=rule_list,
                datasource_id=chosen_ds,
                columns_cache=columns_cache,
            )
            if eligible:
                smart_candidates.append(obj_id)
            elif smart_failure_reason is None:
                smart_failure_reason = failure
        if smart_candidates:
            best_snapshot = sorted(
                smart_candidates,
                key=lambda obj_id: (
                    int(healthy_objects[obj_id].get("layer_weight") or 10),
                    str(ds_bindings.get(obj_id, {}).get("binding_id") or 0),
                    obj_id,
                ),
            )[0]
            effective_smart: dict[str, dict[str, Any]] = {}
            for pool_id in physical_pools:
                mapping_row = mapping_by_pool_obj.get((pool_id, best_snapshot)) or {}
                effective_smart[pool_id] = {
                    "obj_id": best_snapshot,
                    "field_name": str(mapping_row.get("field_name") or ""),
                    "mapping_id": mapping_row.get("mapping_id"),
                }
            ds_id, dialect, ds_name = resolve_route_datasource(
                healthy_objects, [best_snapshot], datasources
            )
            return RoutePlan(
                required_pools=expanded_pools,
                objects=[best_snapshot],
                joins=[],
                is_downgraded=True,
                downgrade_reason=(
                    f"智能 0-JOIN 命中：快照对象 {best_snapshot} 完整覆盖查询列、"
                    "RLS 隔离列与默认规则列，自动降级为 0-JOIN 查询，免除主表冗余关联"
                ),
                primary_objects=[best_snapshot],
                requires_pre_agg=False,
                fact_objects=[],
                fact_group_keys={},
                estimated_cost=float(
                    int(healthy_objects[best_snapshot].get("layer_weight") or 10)
                ),
                datasource_id=ds_id,
                dialect=dialect,
                datasource_name=ds_name,
                failover_notes=[],
                effective_mappings=effective_smart,
                entity_paths=entity_paths,
                join_strategy="SMART_0_JOIN",
                join_strategy_reason="已启用智能单表优化，免除主表冗余关联",
                snapshot_object_id=best_snapshot,
                anchor_object_id=anchor_obj_id,
            )

    # 3) Step 3：1:N 锚点确定性下降
    # 3.1 语义字段分配：优先主映射对象，其次按 ANCHOR/SNAPSHOT/WIDE_COPY 与层权重确定性选择
    pool_assignment: dict[str, dict[str, Any]] = {}
    selected_by_entity: dict[str, set[str]] = {entity_id: set() for entity_id in required_entities}
    primary_objects: list[str] = []
    candidates_in_ds_by_pool: dict[str, set[str]] = {}
    for pool_id in physical_pools:
        entity_id = pool_entity[pool_id]
        ds_bindings = bindings_by_entity_ds[entity_id]
        candidates = [
            obj_id
            for obj_id in candidate_objs_by_pool[pool_id]
            if obj_id in ds_bindings
            and str(healthy_objects[obj_id].get("datasource_id") or DEFAULT_DATASOURCE_ID).strip()
            == chosen_ds
        ]
        if not candidates:
            raise CrossDatasourceNotSupportedError(sorted(all_involved_datasources))
        candidates_in_ds_by_pool[pool_id] = set(candidates)
        primary_candidates = [
            obj_id
            for obj_id in candidates
            if bool((mapping_by_pool_obj.get((pool_id, obj_id)) or {}).get("is_primary"))
        ]
        if primary_candidates:
            chosen_obj = sorted(
                primary_candidates,
                key=lambda obj_id: (int(healthy_objects[obj_id].get("layer_weight") or 10), obj_id),
            )[0]
        else:
            chosen_obj = sorted(
                candidates,
                key=lambda obj_id: (
                    _BINDING_ROLE_ORDER.get(
                        str(ds_bindings[obj_id].get("binding_role") or "").upper(), 9
                    ),
                    int(healthy_objects[obj_id].get("layer_weight") or 10),
                    obj_id,
                ),
            )[0]
        # ANCHOR_JOIN 模式下主表业务键统一优先取自 ANCHOR 主表
        anchor_binding_for_entity = _anchor_binding(entity_id, chosen_ds)
        if anchor_binding_for_entity is not None:
            anchor_candidate_obj = str(anchor_binding_for_entity.get("object_id") or "")
            anchor_bk_col = str(
                anchor_binding_for_entity.get("business_key_col") or ""
            ).strip()
            anchor_mapping_row = mapping_by_pool_obj.get(
                (pool_id, anchor_candidate_obj)
            )
            if (
                anchor_candidate_obj in ds_bindings
                and anchor_mapping_row is not None
                and str(anchor_mapping_row.get("field_name") or "").strip()
                == anchor_bk_col
                and anchor_bk_col
            ):
                chosen_obj = anchor_candidate_obj
        mapping_row = mapping_by_pool_obj.get((pool_id, chosen_obj))
        if mapping_row is None:
            raise RoutingError(f"语义字段 {pool_id} 在对象 {chosen_obj} 上缺少有效物理映射")
        pool_assignment[pool_id] = {
            "obj_id": chosen_obj,
            "field_name": str(mapping_row.get("field_name") or ""),
            "mapping_id": mapping_row.get("mapping_id"),
        }
        selected_by_entity[entity_id].add(chosen_obj)
        if chosen_obj not in primary_objects:
            primary_objects.append(chosen_obj)

    # 3.2 0-JOIN 宽表单表优先（单一对象完整覆盖全部所需字段）
    single_candidates = set.intersection(
        *(candidates_in_ds_by_pool.get(pool_id, set()) for pool_id in physical_pools)
    ) if physical_pools else set()
    if single_candidates:
        best_obj = sorted(
            single_candidates,
            key=lambda obj_id: (int(healthy_objects[obj_id].get("layer_weight") or 10), obj_id),
        )[0]
        anchor_binding_for_single = None
        if len(required_entities) == 1:
            anchor_binding_for_single = _anchor_binding(required_entities[0], chosen_ds)
        anchor_obj_for_single = (
            str(anchor_binding_for_single.get("object_id") or "")
            if anchor_binding_for_single is not None
            else None
        )
        single_eligible, single_failure = _check_snapshot_smart_eligible(
            best_obj,
            anchor_obj_for_single,
            physical_pools=physical_pools,
            mapping_by_pool_obj=mapping_by_pool_obj,
            objects=healthy_objects,
            rls_rules=rls_map,
            auth_user=auth_user_resolved,
            resolved_rules=rule_list,
            datasource_id=chosen_ds,
            columns_cache=columns_cache,
        )
        if single_eligible:
            effective_single: dict[str, dict[str, Any]] = {}
            for pool_id in physical_pools:
                mapping_row = mapping_by_pool_obj.get((pool_id, best_obj)) or {}
                effective_single[pool_id] = {
                    "obj_id": best_obj,
                    "field_name": str(mapping_row.get("field_name") or ""),
                    "mapping_id": mapping_row.get("mapping_id"),
                }
            ds_id, dialect, ds_name = resolve_route_datasource(
                healthy_objects, [best_obj], datasources
            )
            return RoutePlan(
                required_pools=expanded_pools,
                objects=[best_obj],
                joins=[],
                is_downgraded=True,
                downgrade_reason=(
                    f"智能 0-JOIN 命中：快照对象 {best_obj} 完整覆盖查询列、"
                    "RLS 隔离列与默认规则列，自动降级为 0-JOIN 查询，免除主表冗余关联"
                ),
                primary_objects=[best_obj],
                requires_pre_agg=False,
                fact_objects=[],
                fact_group_keys={},
                estimated_cost=float(int(healthy_objects[best_obj].get("layer_weight") or 10)),
                datasource_id=ds_id,
                dialect=dialect,
                datasource_name=ds_name,
                failover_notes=[],
                effective_mappings=effective_single,
                entity_paths=entity_paths,
                join_strategy="SMART_0_JOIN",
                join_strategy_reason="已启用智能单表优化，免除主表冗余关联",
                snapshot_object_id=best_obj,
                anchor_object_id=anchor_obj_for_single,
            )
        if smart_failure_reason is None:
            smart_failure_reason = single_failure

    def _binding_for(entity_id: str, obj_id: str) -> dict[str, Any]:
        binding = binding_by_entity_obj.get((entity_id, obj_id))
        if binding is None:
            raise RoutingError(f"对象 {obj_id} 未绑定到实体 {entity_name(entity_id)}")
        return binding

    def _object_sort_key(entity_id: str, obj_id: str) -> tuple[int, int, str]:
        binding = _binding_for(entity_id, obj_id)
        role = str(binding.get("binding_role") or "").upper()
        return (
            _BINDING_ROLE_ORDER.get(role, 9),
            int(binding.get("binding_id") or 0),
            obj_id,
        )

    def _business_key_col(entity_id: str, obj_id: str) -> str:
        column = str(_binding_for(entity_id, obj_id).get("business_key_col") or "").strip()
        if not column:
            raise RoutingError(
                f"实体【{entity_name(entity_id)}】对象 {obj_id} 缺少唯一业务键列绑定"
            )
        return column

    def _grain_cols(entity_id: str, obj_id: str) -> list[str]:
        grains = _binding_for(entity_id, obj_id).get("grain_cols") or []
        return [str(item).strip() for item in grains if str(item).strip()]

    def _resolve_key_on_obj(entity_id: str, obj_id: str, logical_key: str) -> str | None:
        key = str(logical_key or "").strip()
        if not key:
            return None
        binding = binding_by_entity_obj.get((entity_id, obj_id))
        if binding is None or not binding.get("_healthy"):
            return None
        business_key_col = str(binding.get("business_key_col") or "").strip()
        entity_row = entities.get(entity_id) or {}
        business_key_name = str(entity_row.get("business_key_name") or "").strip()
        fields = known_fields_by_obj.get(obj_id, set())
        if key in fields:
            return key
        if business_key_col and key == business_key_col:
            return business_key_col
        if business_key_name and key == business_key_name and business_key_col:
            return business_key_col
        for field_name in fields:
            if field_name.lower() == key.lower():
                return field_name
        for mapping in mappings_by_obj.get(obj_id, []):
            pool_id = str(mapping.get("pool_id") or "")
            pool = pools.get(pool_id) or {}
            candidate_names = {pool_id, str(pool.get("pool_name") or "").strip()}
            candidate_names.update(_parse_text_list(pool.get("synonyms")))
            candidate_names.discard("")
            if key in candidate_names:
                return str(mapping.get("field_name") or "").strip() or None
        return None

    def _resolve_keys_on_obj(
        entity_id: str, obj_id: str, logical_keys: list[str]
    ) -> list[str] | None:
        resolved: list[str] = []
        for logical_key in logical_keys:
            column = _resolve_key_on_obj(entity_id, obj_id, logical_key)
            if column is None:
                return None
            resolved.append(column)
        return resolved

    def _choose_connection_object(
        entity_id: str, logical_keys: list[str]
    ) -> tuple[str, list[str]]:
        ds_bindings = bindings_by_entity_ds.get(entity_id, {})
        anchor_binding = _anchor_binding(entity_id, chosen_ds)
        anchor_obj = (
            str(anchor_binding.get("object_id") or "") if anchor_binding is not None else None
        )
        anchor_cols = (
            _resolve_keys_on_obj(entity_id, anchor_obj, logical_keys)
            if anchor_obj is not None
            else None
        )
        referenced_candidates: list[tuple[str, list[str]]] = []
        for obj_id in sorted(
            selected_by_entity.get(entity_id, set()),
            key=lambda item: _object_sort_key(entity_id, item),
        ):
            if obj_id not in ds_bindings:
                continue
            columns = _resolve_keys_on_obj(entity_id, obj_id, logical_keys)
            if columns is not None:
                referenced_candidates.append((obj_id, columns))
        if anchor_obj is not None and anchor_cols is not None and any(
            obj_id == anchor_obj for obj_id, _cols in referenced_candidates
        ):
            selected_by_entity[entity_id].add(anchor_obj)
            return anchor_obj, anchor_cols
        if len(referenced_candidates) == 1:
            obj_id, columns = referenced_candidates[0]
            selected_by_entity[entity_id].add(obj_id)
            return obj_id, columns
        if len(referenced_candidates) > 1:
            if anchor_obj is not None and anchor_cols is not None:
                selected_by_entity[entity_id].add(anchor_obj)
                return anchor_obj, anchor_cols
            obj_ids = "、".join(obj_id for obj_id, _cols in referenced_candidates)
            raise RoutingError(
                f"实体【{entity_name(entity_id)}】存在多个本次已引用对象可作为关联连接点（{obj_ids}），"
                "且无唯一 ANCHOR 主表可裁决，请在实体映射配置中指定优先路径"
            )
        if anchor_obj is not None and anchor_cols is not None:
            selected_by_entity[entity_id].add(anchor_obj)
            return anchor_obj, anchor_cols
        fallback_candidates: list[tuple[str, list[str]]] = []
        for obj_id, _binding in sorted(
            ds_bindings.items(),
            key=lambda pair: (
                int(pair[1].get("binding_id") or 0),
                str(pair[0]),
            ),
        ):
            columns = _resolve_keys_on_obj(entity_id, obj_id, logical_keys)
            if columns is not None:
                fallback_candidates.append((obj_id, columns))
        if len(fallback_candidates) == 1:
            obj_id, columns = fallback_candidates[0]
            selected_by_entity[entity_id].add(obj_id)
            return obj_id, columns
        if len(fallback_candidates) > 1:
            obj_ids = "、".join(obj_id for obj_id, _cols in fallback_candidates)
            raise RoutingError(
                f"实体【{entity_name(entity_id)}】存在多个等权物理对象可承接关联键（{obj_ids}），"
                "请在实体映射配置中指定优先路径"
            )
        raise RoutingError(
            f"实体【{entity_name(entity_id)}】无法将逻辑关联键 {logical_keys} 落译为物理列，"
            "请检查实体关系配置中的逻辑关联键"
        )

    # 3.3 跨实体关系逻辑关联键落译为物理列（优先引用对象/ANCHOR，禁止随机盲选）
    cross_edges: list[JoinStep] = []
    for parent_entity, child_entity, relation in tree_edges:
        relation_id = str(relation.get("relation_id") or "")
        join_key_pairs = _parse_entity_relation_join_keys(relation.get("join_keys_json"))
        source_entity = str(relation.get("source_entity_id") or "")
        target_entity = str(relation.get("target_entity_id") or "")
        source_keys = [pair[0] for pair in join_key_pairs]
        target_keys = [pair[1] for pair in join_key_pairs]
        if parent_entity == source_entity and child_entity == target_entity:
            parent_keys = source_keys
            child_keys = target_keys
            cardinality = str(relation.get("cardinality") or "1:N").upper()
        elif parent_entity == target_entity and child_entity == source_entity:
            parent_keys = target_keys
            child_keys = source_keys
            cardinality = _invert_cardinality(relation.get("cardinality"))
        else:
            raise RoutingError(
                f"实体关系 {relation_id} 的端点与连通子图路径不一致，请检查实体关系配置"
            )
        parent_obj, parent_cols = _choose_connection_object(parent_entity, parent_keys)
        child_obj, child_cols = _choose_connection_object(child_entity, child_keys)
        cross_edges.append(
            JoinStep(
                left_obj_id=parent_obj,
                right_obj_id=child_obj,
                cardinality=cardinality,
                join_keys=[
                    {"left_field": left_field, "right_field": right_field}
                    for left_field, right_field in zip(parent_cols, child_cols)
                ],
                relation_label=str(relation.get("relation_label") or ""),
                time_align_mode=str(relation.get("time_align_mode") or "NONE").upper(),
                route_priority="PREFERRED",
                join_type=str(relation.get("join_type") or "LEFT").upper(),
            )
        )

    # 3.4 同实体多对象星型 + 公共水位线对齐
    internal_edges: list[JoinStep] = []
    for entity_id in required_entities:
        ds_bindings = bindings_by_entity_ds[entity_id]
        selected_objs = [
            obj_id for obj_id in selected_by_entity[entity_id] if obj_id in ds_bindings
        ]
        if not selected_objs:
            raise RoutingError(
                f"实体【{entity_name(entity_id)}】在数据源 {chosen_ds} 下没有命中任何物理对象"
            )
        anchor_objs = [
            obj_id
            for obj_id in selected_objs
            if str(_binding_for(entity_id, obj_id).get("binding_role") or "").upper() == "ANCHOR"
        ]
        snapshot_objs = sorted(
            [
                obj_id
                for obj_id in selected_objs
                if str(_binding_for(entity_id, obj_id).get("binding_role") or "").upper()
                == "SNAPSHOT"
            ],
            key=lambda obj_id: _object_sort_key(entity_id, obj_id),
        )
        other_objs = sorted(
            [
                obj_id
                for obj_id in selected_objs
                if obj_id not in anchor_objs and obj_id not in snapshot_objs
            ],
            key=lambda obj_id: _object_sort_key(entity_id, obj_id),
        )
        anchor_obj = anchor_objs[0] if anchor_objs else None
        if anchor_obj is not None:
            anchor_bk = _business_key_col(entity_id, anchor_obj)
            first_snapshot: str | None = None
            for snapshot_obj in snapshot_objs:
                snapshot_bk = _business_key_col(entity_id, snapshot_obj)
                if first_snapshot is None:
                    internal_edges.append(
                        JoinStep(
                            left_obj_id=anchor_obj,
                            right_obj_id=snapshot_obj,
                            cardinality="1:N",
                            join_keys=[
                                {"left_field": anchor_bk, "right_field": snapshot_bk}
                            ],
                            relation_label="同实体锚点快照挂载",
                            time_align_mode="NONE",
                            join_type="LEFT",
                        )
                    )
                    first_snapshot = snapshot_obj
                    continue
                base_bk = _business_key_col(entity_id, first_snapshot)
                base_grain = _grain_cols(entity_id, first_snapshot)
                snap_grain = set(_grain_cols(entity_id, snapshot_obj))
                common_grain = [
                    column
                    for column in base_grain
                    if column in snap_grain
                    and column not in {anchor_bk, base_bk, snapshot_bk}
                ]
                if common_grain:
                    keys = [
                        {"left_field": base_bk, "right_field": snapshot_bk},
                        *[
                            {"left_field": column, "right_field": column}
                            for column in common_grain
                        ],
                    ]
                    internal_edges.append(
                        JoinStep(
                            left_obj_id=first_snapshot,
                            right_obj_id=snapshot_obj,
                            cardinality="1:1",
                            join_keys=keys,
                            relation_label="同实体快照公共水位线对齐",
                            time_align_mode="COMMON_WATERMARK",
                            join_type="INNER",
                        )
                    )
                else:
                    internal_edges.append(
                        JoinStep(
                            left_obj_id=anchor_obj,
                            right_obj_id=snapshot_obj,
                            cardinality="1:N",
                            join_keys=[
                                {"left_field": anchor_bk, "right_field": snapshot_bk}
                            ],
                            relation_label="同实体锚点快照挂载",
                            time_align_mode="NONE",
                            join_type="LEFT",
                        )
                    )
            for other_obj in other_objs:
                other_bk = _business_key_col(entity_id, other_obj)
                internal_edges.append(
                    JoinStep(
                        left_obj_id=anchor_obj,
                        right_obj_id=other_obj,
                        cardinality="1:1",
                        join_keys=[{"left_field": anchor_bk, "right_field": other_bk}],
                        relation_label="同实体宽表副本对齐",
                        time_align_mode="NONE",
                        join_type="LEFT",
                    )
                )
        else:
            ordered_others = sorted(
                selected_objs,
                key=lambda obj_id: _object_sort_key(entity_id, obj_id),
            )
            base_obj = ordered_others[0]
            base_bk = _business_key_col(entity_id, base_obj)
            base_role = str(
                _binding_for(entity_id, base_obj).get("binding_role") or ""
            ).upper()
            for other_obj in ordered_others[1:]:
                other_bk = _business_key_col(entity_id, other_obj)
                other_role = str(
                    _binding_for(entity_id, other_obj).get("binding_role") or ""
                ).upper()
                if base_role == "SNAPSHOT" and other_role == "SNAPSHOT":
                    base_grain = _grain_cols(entity_id, base_obj)
                    other_grain = set(_grain_cols(entity_id, other_obj))
                    common_grain = [
                        column
                        for column in base_grain
                        if column in other_grain and column not in {base_bk, other_bk}
                    ]
                    if common_grain:
                        keys = [
                            {"left_field": base_bk, "right_field": other_bk},
                            *[
                                {"left_field": column, "right_field": column}
                                for column in common_grain
                            ],
                        ]
                        internal_edges.append(
                            JoinStep(
                                left_obj_id=base_obj,
                                right_obj_id=other_obj,
                                cardinality="1:1",
                                join_keys=keys,
                                relation_label="同实体快照公共水位线对齐",
                                time_align_mode="COMMON_WATERMARK",
                                join_type="INNER",
                            )
                        )
                    else:
                        internal_edges.append(
                            JoinStep(
                                left_obj_id=base_obj,
                                right_obj_id=other_obj,
                                cardinality="1:1",
                                join_keys=[{"left_field": base_bk, "right_field": other_bk}],
                                relation_label="同实体快照对齐",
                                time_align_mode="NONE",
                                join_type="LEFT",
                            )
                        )
                else:
                    internal_edges.append(
                        JoinStep(
                            left_obj_id=base_obj,
                            right_obj_id=other_obj,
                            cardinality="1:1",
                            join_keys=[{"left_field": base_bk, "right_field": other_bk}],
                            relation_label="同实体对象对齐",
                            time_align_mode="NONE",
                            join_type="LEFT",
                        )
                    )

    all_nodes: set[str] = set()
    for entity_id in required_entities:
        all_nodes |= set(selected_by_entity[entity_id])
    all_edges = internal_edges + cross_edges
    if len(all_edges) != max(0, len(all_nodes) - 1):
        raise RoutingError(
            f"实体下降物理计划不是确定性树（对象 {len(all_nodes)}，关联边 {len(all_edges)}），"
            "请检查实体绑定与关系配置，严禁随机选择多路径"
        )

    node_adjacency: dict[str, list[tuple[int, JoinStep, bool]]] = {
        node: [] for node in all_nodes
    }
    edge_order = 0
    for step in all_edges:
        node_adjacency.setdefault(step.left_obj_id, []).append((edge_order, step, False))
        node_adjacency.setdefault(step.right_obj_id, []).append((edge_order, step, True))
        edge_order += 1
    for neighbors in node_adjacency.values():
        neighbors.sort(key=lambda item: item[0])

    root_entity = required_entities[0]
    root_anchor = _anchor_binding(root_entity, chosen_ds)
    root_anchor_obj = (
        str(root_anchor.get("object_id") or "") if root_anchor is not None else None
    )
    root_candidates = sorted(
        selected_by_entity[root_entity], key=lambda obj_id: _object_sort_key(root_entity, obj_id)
    )
    if root_anchor_obj and root_anchor_obj in selected_by_entity[root_entity]:
        root_obj = root_anchor_obj
    else:
        root_obj = root_candidates[0]
    persisted_objects: list[str] = [root_obj]
    joins: list[JoinStep] = []
    visited_nodes: set[str] = {root_obj}
    queue_nodes: deque[str] = deque([root_obj])
    while queue_nodes:
        current = queue_nodes.popleft()
        for _order, step, reversed_flag in node_adjacency.get(current, []):
            neighbor = step.left_obj_id if reversed_flag else step.right_obj_id
            if neighbor in visited_nodes:
                continue
            visited_nodes.add(neighbor)
            joins.append(_reverse_join_step(step) if reversed_flag else step)
            persisted_objects.append(neighbor)
            queue_nodes.append(neighbor)
    if visited_nodes != set(all_nodes):
        missing = sorted(set(all_nodes) - visited_nodes)
        raise RoutingError(
            f"实体下降物理计划存在未连通对象：{missing}，请检查实体绑定与实体关系配置"
        )

    requires_pre_agg, fact_objects, fact_group_keys = _compute_aggregation_plan(
        dsl, pools, persisted_objects, joins, mapping_rows, healthy_objects
    )
    ds_id, dialect, ds_name = resolve_route_datasource(
        healthy_objects, persisted_objects, datasources
    )
    estimated_cost = float(
        _JOIN_HOP_COST * len(joins)
        + sum(int(healthy_objects[obj_id].get("layer_weight") or 10) for obj_id in persisted_objects)
    )
    is_single_entity = len(required_entities) == 1
    join_strategy = "ANCHOR_JOIN" if is_single_entity else "MULTI_ENTITY_JOIN"
    if is_single_entity:
        strategy_reason = (
            "主表 Anchor 锚定关联，按唯一业务键取主表产品代码"
            + (f"（{smart_failure_reason}）" if smart_failure_reason else "")
        )
    else:
        strategy_reason = "跨实体安全关联，已通过实体关系白名单校验"
    resolved_anchor_obj: str | None = None
    if required_entities:
        anchor_for_result = _anchor_binding(required_entities[0], chosen_ds)
        if anchor_for_result is not None:
            resolved_anchor_obj = str(anchor_for_result.get("object_id") or "")
    return RoutePlan(
        required_pools=expanded_pools,
        objects=persisted_objects,
        joins=joins,
        is_downgraded=False,
        downgrade_reason=None,
        primary_objects=primary_objects,
        requires_pre_agg=requires_pre_agg,
        fact_objects=fact_objects,
        fact_group_keys=fact_group_keys,
        estimated_cost=estimated_cost,
        datasource_id=ds_id,
        dialect=dialect,
        datasource_name=ds_name,
        failover_notes=[],
        effective_mappings={pool_id: pool_assignment[pool_id] for pool_id in physical_pools},
        entity_paths=entity_paths,
        join_strategy=join_strategy,
        join_strategy_reason=strategy_reason,
        snapshot_object_id=None,
        anchor_object_id=resolved_anchor_obj,
    )


def route_query(
    dsl: QueryDSL,
    user_id: str | AuthUser | None = None,
    *,
    triggered_rules: list[dict[str, Any]] | None = None,
    question: str | None = None,
) -> RoutePlan:
    """根据 DSL 与 PostgreSQL 元数据动态计算最优路由方案（含智能 0-JOIN 决策）。"""
    auth_user = _resolve_auth_user_safe(user_id)
    original_pools = dsl.collect_pool_ids()
    if not original_pools:
        raise RoutingError("查询未涉及任何语义字段")

    conn = get_meta_conn()
    try:
        objects = {
            row["obj_id"]: dict(row)
            for row in conn.execute("SELECT * FROM meta_data_object").fetchall()
        }
        active_objects = {
            obj_id: obj for obj_id, obj in objects.items() if obj.get("status") == "ACTIVE"
        }
        # Layer 1 硬过滤：health_status == 'BROKEN' 的数据对象不参与任何路由
        healthy_objects = {
            obj_id: obj
            for obj_id, obj in active_objects.items()
            if str(obj.get("health_status") or "HEALTHY").upper() != "BROKEN"
        }
        pools = {
            row["pool_id"]: dict(row)
            for row in conn.execute("SELECT * FROM meta_field_pool").fetchall()
        }
        mapping_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM meta_pool_mapping ORDER BY is_primary DESC, mapping_id"
            ).fetchall()
        ]
        edge_rows = [
            dict(row)
            for row in conn.execute("SELECT * FROM meta_join_edge ORDER BY edge_id").fetchall()
        ]
        try:
            datasources = {
                row["ds_id"]: dict(row)
                for row in conn.execute("SELECT * FROM meta_datasource").fetchall()
            }
        except Exception:  # noqa: BLE001 - 向后兼容尚未执行 phase2b 迁移的元数据库
            datasources = {}
        try:
            entities = {
                str(row["entity_id"]): dict(row)
                for row in conn.execute("SELECT * FROM meta_entity").fetchall()
            }
            bindings = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM meta_entity_object_binding ORDER BY binding_id"
                ).fetchall()
            ]
            entity_relations = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM meta_entity_relation ORDER BY relation_id"
                ).fetchall()
            ]
        except Exception:  # noqa: BLE001 - 向后兼容尚未执行 phase7a 迁移的元数据库
            entities = {}
            bindings = []
            entity_relations = []
        try:
            rls_rule_rows = [
                dict(row)
                for row in conn.execute("SELECT * FROM meta_rls_rule").fetchall()
            ]
        except Exception:  # noqa: BLE001 - 兼容旧元数据库
            rls_rule_rows = []
        try:
            business_rule_rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM meta_business_rule ORDER BY rule_type, rule_id"
                ).fetchall()
            ]
        except Exception:  # noqa: BLE001 - 兼容尚未执行 phase10a 迁移的元数据库
            business_rule_rows = []
    finally:
        conn.close()

    rls_rules = {
        str(row.get("policy_key") or ""): row
        for row in rls_rule_rows
        if str(row.get("policy_key") or "").strip()
    }
    db_rules = rule_engine.normalize_rules(business_rule_rows)
    raw_triggered: Any = triggered_rules
    if raw_triggered is None:
        dsl_triggered = getattr(dsl, "triggered_rules", None)
        raw_triggered = dsl_triggered if dsl_triggered else None
    resolved_rules = rule_engine.resolve_triggered_rules(
        raw_triggered,
        db_rules,
        question=str(question or ""),
        pools=pools,
        scope_pool_ids=original_pools,
    )
    rule_pool_ids = [
        pool_id
        for pool_id in rule_engine.referenced_pool_ids(resolved_rules)
        if pool_id in pools
    ]
    routing_pools = list(original_pools)
    for pool_id in rule_pool_ids:
        if pool_id not in routing_pools:
            routing_pools.append(pool_id)

    # 1. 语义字段校验 + 公式依赖递归展开（含触发规则引用的语义字段）
    expanded_pools, physical_pools = _expand_required_pools(routing_pools, pools)
    physical_columns_cache: dict[tuple[str, str], set[str]] = {}

    # Phase 7B 双层下降路由：语义字段均已归属业务实体时启用实体图校验 + 严格单库 + 1:N 锚点下降
    entity_plan = _route_by_entity_graph(
        dsl,
        expanded_pools,
        physical_pools,
        pools,
        mapping_rows,
        healthy_objects,
        active_objects,
        datasources,
        entities,
        bindings,
        entity_relations,
        auth_user=auth_user,
        rls_rules=rls_rules,
        resolved_rules=resolved_rules,
        physical_columns_cache=physical_columns_cache,
    )
    if entity_plan is not None:
        return entity_plan

    # 2. 仅保留指向健康活跃对象的映射；主映射对象熔断时自动切换健康备选映射
    mappings_by_pool: dict[str, list[dict[str, Any]]] = {
        pool_id: [] for pool_id in physical_pools
    }
    active_mappings_by_pool: dict[str, list[dict[str, Any]]] = {
        pool_id: [] for pool_id in physical_pools
    }
    original_primary_by_pool: dict[str, str] = {}
    for mapping in mapping_rows:
        pool_id = mapping["pool_id"]
        if pool_id not in mappings_by_pool:
            continue
        if mapping["obj_id"] not in active_objects:
            continue
        active_mappings_by_pool[pool_id].append(mapping)
        if bool(mapping.get("is_primary")):
            if pool_id in original_primary_by_pool:
                raise RoutingError(f"语义字段 {pool_id} 存在多条主映射")
            original_primary_by_pool[pool_id] = mapping["obj_id"]
        if mapping["obj_id"] in healthy_objects:
            mappings_by_pool[pool_id].append(mapping)

    primary_by_pool: dict[str, str] = {}
    effective_mappings: dict[str, dict[str, Any]] = {}
    failover_notes: list[dict[str, Any]] = []
    for pool_id in physical_pools:
        healthy_mappings = mappings_by_pool[pool_id]
        if not healthy_mappings:
            active_mappings = active_mappings_by_pool[pool_id]
            broken_obj_ids = sorted(
                {
                    m["obj_id"]
                    for m in active_mappings
                    if m["obj_id"] in active_objects
                    and m["obj_id"] not in healthy_objects
                }
            )
            if broken_obj_ids:
                pool_name = str((pools.get(pool_id) or {}).get("pool_name") or pool_id)
                degraded = _build_degraded_pools_payload(
                    pool_id, broken_obj_ids, expanded_pools, pools
                )
                raise DegradedMetricError(
                    f"语义字段 {pool_name}（{pool_id}）依赖的数据对象已熔断维护："
                    + "、".join(broken_obj_ids),
                    degraded_pools=degraded,
                )
            raise RoutingError(f"语义字段 {pool_id} 没有任何活跃对象的可用映射")

        primary_maps = [
            m for m in healthy_mappings if bool(m.get("is_primary"))
        ]
        if len(primary_maps) > 1:
            raise RoutingError(f"语义字段 {pool_id} 存在多条主映射")
        if len(primary_maps) == 1:
            chosen = primary_maps[0]
        else:
            active_primary_broken = [
                m
                for m in active_mappings_by_pool[pool_id]
                if bool(m.get("is_primary")) and m["obj_id"] not in healthy_objects
            ]
            if not active_primary_broken:
                raise RoutingError(f"语义字段 {pool_id} 缺少主映射（is_primary=1）")
            chosen = sorted(
                healthy_mappings, key=lambda m: int(m.get("mapping_id") or 0)
            )[0]
            original_obj = original_primary_by_pool.get(pool_id) or str(
                active_primary_broken[0]["obj_id"]
            )
            pool_name = str((pools.get(pool_id) or {}).get("pool_name") or pool_id)
            failover_notes.append(
                {
                    "pool_id": pool_id,
                    "pool_name": pool_name,
                    "from_obj_id": original_obj,
                    "to_obj_id": str(chosen["obj_id"]),
                    "from_field": str(
                        active_primary_broken[0].get("field_name") or ""
                    ),
                    "to_field": str(chosen.get("field_name") or ""),
                    "reason": (
                        f"语义字段 {pool_name} 主映射对象 {original_obj} 已熔断，"
                        f"自动切换至健康备选对象 {chosen['obj_id']}"
                    ),
                }
            )
        primary_by_pool[pool_id] = str(chosen["obj_id"])
        effective_mappings[pool_id] = {
            "obj_id": str(chosen["obj_id"]),
            "field_name": str(chosen.get("field_name") or ""),
            "mapping_id": chosen.get("mapping_id"),
        }

    coverage_by_pool: dict[str, set[str]] = {
        pool_id: {m["obj_id"] for m in mappings}
        for pool_id, mappings in mappings_by_pool.items()
    }

    primary_objects: list[str] = []
    for pool_id in physical_pools:
        obj_id = primary_by_pool[pool_id]
        if obj_id not in primary_objects:
            primary_objects.append(obj_id)

    # 3. 单表最小覆盖检测（0-JOIN 优解，口径锁校验 + 智能 0-JOIN 三条件校验）
    mapping_by_pool_obj_legacy = {
        (str(m.get("pool_id") or ""), str(m.get("obj_id") or "")): m
        for m in mapping_rows
        if m.get("pool_id") and m.get("obj_id") in healthy_objects
    }
    single_candidates = set.intersection(
        *(coverage_by_pool[p] for p in physical_pools)
    )
    hard_pools = [
        p for p in physical_pools if pools[p].get("lock_level") == "HARD"
    ]
    valid_single: list[str] = []
    smart_failure_reason: str | None = None
    for obj_id in single_candidates:
        if not all(primary_by_pool[p] == obj_id for p in hard_pools):
            continue
        eligible, failure = _check_snapshot_smart_eligible(
            obj_id,
            None,
            physical_pools=physical_pools,
            mapping_by_pool_obj=mapping_by_pool_obj_legacy,
            objects=healthy_objects,
            rls_rules=rls_rules,
            auth_user=auth_user,
            resolved_rules=resolved_rules,
            datasource_id=str(healthy_objects[obj_id].get("datasource_id") or "") or None,
            columns_cache=physical_columns_cache,
        )
        if eligible:
            valid_single.append(obj_id)
        elif smart_failure_reason is None:
            smart_failure_reason = failure

    if valid_single:
        best_obj = sorted(
            valid_single,
            key=lambda oid: (int(healthy_objects[oid].get("layer_weight") or 10), oid),
        )[0]
        ds_id, dialect, ds_name = resolve_route_datasource(
            healthy_objects, [best_obj], datasources
        )
        single_effective = {
            pool_id: {
                "obj_id": best_obj,
                "field_name": str(
                    (mapping_by_pool_obj_legacy.get((pool_id, best_obj)) or {}).get(
                        "field_name"
                    )
                    or effective_mappings.get(pool_id, {}).get("field_name")
                    or ""
                ),
                "mapping_id": (
                    mapping_by_pool_obj_legacy.get((pool_id, best_obj)) or {}
                ).get("mapping_id"),
            }
            for pool_id in physical_pools
        }
        return RoutePlan(
            required_pools=expanded_pools,
            objects=[best_obj],
            joins=[],
            is_downgraded=True,
            downgrade_reason=(
                f"智能 0-JOIN 命中：对象 {best_obj} 覆盖全部语义字段且满足 HARD 主映射锁，"
                "自动降级为 0-JOIN 查询（已启用智能单表优化，免除主表冗余关联）"
            ),
            primary_objects=primary_objects,
            estimated_cost=float(int(healthy_objects[best_obj].get("layer_weight") or 10)),
            datasource_id=ds_id,
            dialect=dialect,
            datasource_name=ds_name,
            failover_notes=failover_notes,
            effective_mappings=single_effective,
            join_strategy="SMART_0_JOIN",
            join_strategy_reason="已启用智能单表优化，免除主表冗余关联",
            snapshot_object_id=best_obj,
            anchor_object_id=None,
        )

    # 4. 多表近似 Steiner Tree 代价寻路
    adjacency: dict[str, list[tuple[str, dict[str, Any], bool]]] = {
        obj_id: [] for obj_id in healthy_objects
    }
    for edge in edge_rows:
        left_id, right_id = edge["left_obj_id"], edge["right_obj_id"]
        if left_id not in healthy_objects or right_id not in healthy_objects:
            continue
        if edge.get("cardinality") not in _SUPPORTED_CARDINALITIES:
            continue
        adjacency[left_id].append((right_id, edge, False))
        adjacency[right_id].append((left_id, edge, True))
    for neighbors in adjacency.values():
        neighbors.sort(key=lambda item: (int(item[1]["edge_id"]), item[0]))

    active_ids = sorted(healthy_objects.keys())
    selection = _select_steiner_subset(
        active_ids,
        healthy_objects,
        physical_pools,
        pools,
        primary_by_pool,
        coverage_by_pool,
        adjacency,
    )
    if selection is None:
        # 拓扑无法连通时优先给出跨数据源关联的精准拦截信息
        resolve_route_datasource(healthy_objects, primary_objects, datasources)
        raise RoutingError(
            f"数据对象拓扑无法连通或无法覆盖全部语义字段：目标对象 {primary_objects}"
        )
    selected_nodes, estimated_cost = selection
    force_non_smart = False
    if len(selected_nodes) == 1:
        only_obj = next(iter(selected_nodes))
        eligible, failure = _check_snapshot_smart_eligible(
            only_obj,
            None,
            physical_pools=physical_pools,
            mapping_by_pool_obj=mapping_by_pool_obj_legacy,
            objects=healthy_objects,
            rls_rules=rls_rules,
            auth_user=auth_user,
            resolved_rules=resolved_rules,
            datasource_id=str(healthy_objects[only_obj].get("datasource_id") or "") or None,
            columns_cache=physical_columns_cache,
        )
        if not eligible:
            force_non_smart = True
            smart_failure_reason = failure
            anchor_candidates = [
                str(binding.get("object_id") or "")
                for binding in bindings
                if str(binding.get("binding_role") or "").upper() == "ANCHOR"
                and str(binding.get("object_id") or "") in healthy_objects
                and str(healthy_objects[str(binding.get("object_id"))].get("datasource_id") or "")
                == str(healthy_objects[only_obj].get("datasource_id") or "")
            ]
            if anchor_candidates:
                selected_nodes = set(selected_nodes) | {sorted(anchor_candidates)[0]}
    root = next(
        (primary_by_pool[p] for p in physical_pools if primary_by_pool[p] in selected_nodes),
        sorted(selected_nodes)[0],
    )
    joins, objects_order = _build_tree_joins(selected_nodes, root, adjacency)
    ds_id, dialect, ds_name = resolve_route_datasource(
        healthy_objects, objects_order, datasources
    )

    requires_pre_agg, fact_objects, fact_group_keys = _compute_aggregation_plan(
        dsl, pools, objects_order, joins, mapping_rows, healthy_objects
    )
    effective_outer = dict(effective_mappings)
    if len(objects_order) > 1:
        # ANCHOR_JOIN 模式下业务键统一优先取自主表（主映射）物理映射
        for pool_id in physical_pools:
            anchor_mapping = next(
                (
                    m
                    for m in mapping_rows
                    if str(m.get("pool_id") or "") == pool_id
                    and bool(m.get("is_primary"))
                    and str(m.get("obj_id") or "") in objects_order
                ),
                None,
            )
            if anchor_mapping is not None:
                effective_outer[pool_id] = {
                    "obj_id": str(anchor_mapping["obj_id"]),
                    "field_name": str(anchor_mapping.get("field_name") or ""),
                    "mapping_id": anchor_mapping.get("mapping_id"),
                }
    is_smart = len(objects_order) == 1 and not force_non_smart
    return RoutePlan(
        required_pools=expanded_pools,
        objects=objects_order,
        joins=joins,
        is_downgraded=is_smart,
        downgrade_reason=(
            f"智能 0-JOIN 命中：对象 {objects_order[0]} 自动降级为 0-JOIN 查询"
            if is_smart
            else None
        ),
        primary_objects=primary_objects,
        requires_pre_agg=requires_pre_agg,
        fact_objects=fact_objects,
        fact_group_keys=fact_group_keys,
        estimated_cost=estimated_cost,
        datasource_id=ds_id,
        dialect=dialect,
        datasource_name=ds_name,
        failover_notes=failover_notes,
        effective_mappings=effective_outer,
        join_strategy="SMART_0_JOIN" if is_smart else "ANCHOR_JOIN",
        join_strategy_reason=(
            "已启用智能单表优化，免除主表冗余关联"
            if is_smart
            else (
                "主表 Anchor 锚定关联，按唯一业务键取主表产品代码"
                + (f"（{smart_failure_reason}）" if smart_failure_reason else "")
            )
        ),
        snapshot_object_id=objects_order[0] if is_smart else None,
        anchor_object_id=objects_order[0] if len(objects_order) > 1 else None,
    )
