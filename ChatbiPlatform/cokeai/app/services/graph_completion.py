"""Phase 6B Task 3：关系网图拓扑补全器。

- 基于快照下发的 ``relations``（meta_object_relation）与 ``objects`` 元信息构建
  内存无向/有向加权图，``route_priority=PREFERRED`` 的边权重更低；
- 输入精排命中的 Top K 语义字段及其所属对象集合，若命中分布在多个对象上，
  计算最小连通子图并自动补齐路径上的桥接关联键、公共时间水位列、主键列与
  RLS 列；
- 自动提取路径上每条边的 ``relation_label`` / ``cardinality`` 并拼装结构化
  关系提示；
- 严格跳过任何处于 ``BROKEN`` / 非 ACTIVE 状态的对象与已熔断语义字段。
"""

from __future__ import annotations

import copy
import heapq
import json
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

_LOCK = threading.RLock()
_RELATIONS: list[dict[str, Any]] = []
_OBJECTS: dict[str, dict[str, Any]] = {}
_POOL_CATALOG: dict[str, dict[str, Any]] = {}
_BROKEN_POOLS: set[str] = set()
_BROKEN_OBJECTS: set[str] = set()


class GraphCompletionError(RuntimeError):
    """图拓扑补全异常。"""


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            except json.JSONDecodeError:
                pass
        return [text]
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in result:
                result.append(text)
        return result
    return []


def _normalize_join_keys(raw: Any) -> list[dict[str, str]]:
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
    keys: list[dict[str, str]] = []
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
        keys.append({"left_field": str(left), "right_field": str(right)})
    return keys


def _normalize_relation(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    source = str(
        raw.get("source_object_id")
        or raw.get("left_obj_id")
        or raw.get("source")
        or ""
    ).strip()
    target = str(
        raw.get("target_object_id")
        or raw.get("right_obj_id")
        or raw.get("target")
        or ""
    ).strip()
    if not source or not target:
        return None
    edge_id = raw.get("edge_id")
    return {
        "edge_id": edge_id,
        "source_object_id": source,
        "target_object_id": target,
        "left_obj_id": source,
        "right_obj_id": target,
        "join_keys": _normalize_join_keys(raw.get("join_keys")),
        "cardinality": str(raw.get("cardinality") or "1:N"),
        "relation_label": str(
            raw.get("relation_label") or raw.get("description") or ""
        ).strip(),
        "time_align_mode": str(raw.get("time_align_mode") or "NONE").upper(),
        "route_priority": str(raw.get("route_priority") or "NORMAL").upper(),
        "join_type": str(raw.get("join_type") or "INNER").upper(),
        "description": str(raw.get("description") or ""),
    }


def _normalize_object(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    obj_id = str(raw.get("object_id") or raw.get("obj_id") or raw.get("id") or "").strip()
    if not obj_id:
        return None
    field_mappings: list[dict[str, Any]] = []
    raw_mappings = (
        raw.get("field_mappings")
        or raw.get("mappings")
        or raw.get("columns")
        or []
    )
    if isinstance(raw_mappings, list):
        for item in raw_mappings:
            if not isinstance(item, dict):
                continue
            field_name = str(
                item.get("field_name")
                or item.get("column_name")
                or item.get("name")
                or ""
            ).strip()
            if not field_name:
                continue
            field_mappings.append(
                {
                    "field_name": field_name,
                    "pool_id": str(item.get("pool_id") or "").strip(),
                    "pool_name": str(item.get("pool_name") or "").strip(),
                    "data_type": str(item.get("data_type") or "STRING"),
                    "is_time_axis": bool(item.get("is_time_axis")),
                    "is_primary": bool(item.get("is_primary")),
                }
            )
    for map_key in ("field_pool_map", "column_pool_map", "pool_by_column"):
        raw_map = raw.get(map_key)
        if isinstance(raw_map, dict):
            for field_name, pool_ref in raw_map.items():
                field_text = str(field_name or "").strip()
                if not field_text:
                    continue
                if isinstance(pool_ref, dict):
                    pool_id = str(pool_ref.get("pool_id") or "").strip()
                    pool_name = str(pool_ref.get("pool_name") or field_text).strip()
                else:
                    pool_id = str(pool_ref or "").strip()
                    pool_name = field_text
                if not any(item["field_name"].lower() == field_text.lower() for item in field_mappings):
                    field_mappings.append(
                        {
                            "field_name": field_text,
                            "pool_id": pool_id,
                            "pool_name": pool_name,
                            "data_type": "STRING",
                            "is_time_axis": False,
                            "is_primary": False,
                        }
                    )
    primary_keys = _as_str_list(
        raw.get("primary_key_columns")
        or raw.get("primary_keys")
        or raw.get("primary_key")
    )
    join_keys = _as_str_list(
        raw.get("join_key_columns") or raw.get("key_columns") or raw.get("join_keys")
    )
    time_columns = _as_str_list(
        raw.get("time_columns")
        or raw.get("watermark_columns")
        or raw.get("time_column")
        or raw.get("watermark_column")
    )
    if not time_columns:
        time_columns = [
            item["field_name"]
            for item in field_mappings
            if item.get("is_time_axis") and item.get("field_name")
        ]
    if not time_columns:
        time_columns = [
            item["field_name"]
            for item in field_mappings
            if str(item.get("field_name") or "").lower().endswith(
                ("_date", "_dt", "_time", "_ts")
            )
            or str(item.get("field_name") or "").lower() in {"date", "time"}
        ]
    if not join_keys:
        join_keys = list(primary_keys)
    rls_columns = _as_str_list(
        raw.get("rls_columns") or raw.get("rls_column") or raw.get("rls_columns_json")
    )
    status = str(raw.get("status") or "ACTIVE").upper()
    health_status = str(raw.get("health_status") or "HEALTHY").upper()
    return {
        "object_id": obj_id,
        "object_name": str(raw.get("object_name") or raw.get("obj_name") or obj_id),
        "status": status,
        "health_status": health_status,
        "domain_id": str(raw.get("domain_id") or ""),
        "datasource_id": str(raw.get("datasource_id") or ""),
        "join_key_columns": join_keys,
        "primary_key_columns": primary_keys or join_keys,
        "time_columns": time_columns,
        "rls_columns": rls_columns,
        "rls_policy_key": str(raw.get("rls_policy_key") or ""),
        "field_mappings": field_mappings,
    }


def _normalize_pool_entry(raw: dict[str, Any]) -> dict[str, Any]:
    item = dict(raw)
    item["pool_id"] = str(item.get("pool_id") or "")
    item["object_ids"] = _as_str_list(
        item.get("object_ids") or item.get("object_ids_json") or item.get("objects")
    )
    if not item["object_ids"] and item.get("owner_object_id"):
        item["object_ids"] = [str(item["owner_object_id"])]
    item.setdefault("pool_name", item["pool_id"])
    item.setdefault("synonyms", _as_str_list(item.get("synonyms")))
    if not isinstance(item.get("synonyms"), list):
        item["synonyms"] = _as_str_list(item.get("synonyms"))
    item.setdefault("card_text", _build_card_text_fallback(item))
    return item


def _is_noise_pool_entry(entry: dict[str, Any] | None) -> bool:
    if not isinstance(entry, dict):
        return False
    ai_visible = entry.get("ai_visible", True)
    if isinstance(ai_visible, str):
        ai_visible = ai_visible.strip().lower() not in {"0", "false", "no", "off", ""}
    is_join_only = entry.get("is_join_only", False)
    if isinstance(is_join_only, str):
        is_join_only = is_join_only.strip().lower() in {"1", "true", "yes", "on"}
    return (not bool(ai_visible)) or bool(is_join_only)


def _build_card_text_fallback(pool: dict[str, Any]) -> str:
    parts = [
        f"字段名称：{pool.get('pool_name') or pool.get('pool_id') or ''}",
        f"字段说明：{pool.get('pool_desc') or ''}",
    ]
    synonyms = _as_str_list(pool.get("synonyms"))
    if synonyms:
        parts.append(f"同义词：{'、'.join(synonyms)}")
    column_comment = str(pool.get("column_comment") or "").strip()
    if column_comment:
        parts.append(f"字段注释：{column_comment}")
    return "\n".join(parts)


def reload_snapshot(
    relations: list[dict[str, Any]] | None = None,
    objects: list[dict[str, Any]] | None = None,
    pools: list[dict[str, Any]] | None = None,
    broken_pools: list[dict[str, Any]] | None = None,
    broken_pool_ids: list[str] | set[str] | None = None,
) -> int:
    """刷新内存关系图与对象/语义字段元数据，返回有效关系边数量。"""
    normalized_relations: list[dict[str, Any]] = []
    seen_edges: set[tuple[Any, ...]] = set()
    for raw in relations or []:
        relation = _normalize_relation(raw)
        if relation is None:
            continue
        key = (
            relation.get("edge_id"),
            relation["source_object_id"],
            relation["target_object_id"],
        )
        if key in seen_edges:
            continue
        seen_edges.add(key)
        normalized_relations.append(relation)

    normalized_objects: dict[str, dict[str, Any]] = {}
    for raw in objects or []:
        obj = _normalize_object(raw)
        if obj is None:
            continue
        normalized_objects[obj["object_id"]] = obj

    normalized_pools: dict[str, dict[str, Any]] = {}
    for raw in pools or []:
        if not isinstance(raw, dict):
            continue
        pool = _normalize_pool_entry(raw)
        if pool["pool_id"]:
            normalized_pools[pool["pool_id"]] = pool

    broken_pool_set: set[str] = set()
    for raw in broken_pools or []:
        if isinstance(raw, dict):
            pool_id = str(raw.get("pool_id") or "").strip()
            if pool_id:
                broken_pool_set.add(pool_id)
        else:
            pool_id = str(raw or "").strip()
            if pool_id:
                broken_pool_set.add(pool_id)
    for value in broken_pool_ids or []:
        pool_id = str(value or "").strip()
        if pool_id:
            broken_pool_set.add(pool_id)

    broken_object_set = {
        obj_id
        for obj_id, obj in normalized_objects.items()
        if obj["health_status"] == "BROKEN" or obj["status"] != "ACTIVE"
    }

    with _LOCK:
        global _RELATIONS, _OBJECTS, _POOL_CATALOG, _BROKEN_POOLS, _BROKEN_OBJECTS
        _RELATIONS = normalized_relations
        _OBJECTS = normalized_objects
        _POOL_CATALOG = normalized_pools
        _BROKEN_POOLS = broken_pool_set
        _BROKEN_OBJECTS = broken_object_set
    return len(normalized_relations)


reload_graph = reload_snapshot


def get_graph_snapshot() -> dict[str, Any]:
    with _LOCK:
        return {
            "relations": copy.deepcopy(_RELATIONS),
            "objects": copy.deepcopy(list(_OBJECTS.values())),
            "pools": copy.deepcopy(_POOL_CATALOG),
            "broken_pools": sorted(_BROKEN_POOLS),
            "broken_objects": sorted(_BROKEN_OBJECTS),
        }


def _build_adjacency(
    relations: list[dict[str, Any]],
    objects: dict[str, dict[str, Any]],
    broken_objects: set[str],
) -> dict[str, list[tuple[str, float, dict[str, Any]]]]:
    adjacency: dict[str, list[tuple[str, float, dict[str, Any]]]] = {
        obj_id: [] for obj_id in objects if obj_id not in broken_objects
    }
    for relation in relations:
        source = relation["source_object_id"]
        target = relation["target_object_id"]
        if source in broken_objects or target in broken_objects:
            continue
        if source not in adjacency or target not in adjacency:
            continue
        weight = 1.0 if relation.get("route_priority") == "PREFERRED" else 2.0
        adjacency[source].append((target, weight, relation))
        adjacency[target].append((source, weight, relation))
    for node in adjacency:
        adjacency[node].sort(
            key=lambda item: (
                item[1],
                item[0],
                str(item[2].get("edge_id") or ""),
                str(item[2].get("relation_label") or ""),
            )
        )
    return adjacency


def _shortest_path_to_any(
    adjacency: dict[str, list[tuple[str, float, dict[str, Any]]]],
    sources: set[str],
    targets: set[str],
) -> tuple[str, float, list[str], list[dict[str, Any]]] | None:
    """多源 Dijkstra：返回从连通树到最近目标终端的路径。"""
    if not sources or not targets:
        return None
    dist: dict[str, float] = {node: 0.0 for node in sources}
    previous: dict[str, tuple[str, dict[str, Any]]] = {}
    heap: list[tuple[float, str]] = [(0.0, node) for node in sorted(sources)]
    heapq.heapify(heap)
    reached: str | None = None
    while heap:
        current_dist, node = heapq.heappop(heap)
        if current_dist > dist.get(node, float("inf")) + 1e-12:
            continue
        if node in targets and current_dist > 0:
            reached = node
            break
        if node in targets and node in sources and current_dist == 0:
            reached = node
            break
        for neighbor, weight, relation in adjacency.get(node, []):
            new_dist = current_dist + weight
            old_dist = dist.get(neighbor, float("inf"))
            if new_dist < old_dist - 1e-12:
                dist[neighbor] = new_dist
                previous[neighbor] = (node, relation)
                heapq.heappush(heap, (new_dist, neighbor))
    if reached is None:
        return None
    nodes_rev = [reached]
    edges_rev: list[dict[str, Any]] = []
    node = reached
    while node in previous:
        prev_node, relation = previous[node]
        edges_rev.append(relation)
        nodes_rev.append(prev_node)
        node = prev_node
    nodes = list(reversed(nodes_rev))
    edges = list(reversed(edges_rev))
    return reached, float(dist.get(reached, 0.0)), nodes, edges


def _minimal_connected_subgraph(
    adjacency: dict[str, list[tuple[str, float, dict[str, Any]]]],
    terminals: list[str],
) -> tuple[set[str], list[dict[str, Any]], list[list[str]], set[str]]:
    """迭代连接全部命中对象，返回连通节点、边、路径与不可达终端。"""
    if not terminals:
        return set(), [], [], set()
    tree_nodes = {terminals[0]}
    tree_edges: list[dict[str, Any]] = []
    seen_edge_keys: set[tuple[Any, ...]] = set()
    paths: list[list[str]] = []
    remaining = {node for node in terminals[1:] if node in adjacency}
    unreachable: set[str] = set()
    while remaining:
        result = _shortest_path_to_any(adjacency, tree_nodes, remaining)
        if result is None:
            unreachable.update(remaining)
            break
        target, _distance, path_nodes, path_edges = result
        paths.append(path_nodes)
        tree_nodes.update(path_nodes)
        remaining.discard(target)
        for relation in path_edges:
            key = (
                relation.get("edge_id"),
                relation["source_object_id"],
                relation["target_object_id"],
            )
            if key not in seen_edge_keys:
                seen_edge_keys.add(key)
                tree_edges.append(relation)
    return tree_nodes, tree_edges, paths, unreachable


def _catalog_lookup(
    pool_id: str,
    pool_catalog: dict[str, dict[str, Any]],
    mapping: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if pool_id and pool_id in pool_catalog:
        entry = copy.deepcopy(pool_catalog[pool_id])
        entry.setdefault("pool_id", pool_id)
        if mapping and not entry.get("pool_name"):
            entry["pool_name"] = mapping.get("pool_name") or mapping.get("field_name") or pool_id
        entry.setdefault("card_text", _build_card_text_fallback(entry))
        return entry
    if mapping and pool_id:
        return {
            "pool_id": pool_id,
            "pool_name": mapping.get("pool_name") or mapping.get("field_name") or pool_id,
            "pool_desc": "",
            "data_type": mapping.get("data_type") or "STRING",
            "is_time_axis": bool(mapping.get("is_time_axis")),
            "synonyms": [],
            "card_text": _build_card_text_fallback(
                {
                    "pool_id": pool_id,
                    "pool_name": mapping.get("pool_name")
                    or mapping.get("field_name")
                    or pool_id,
                    "pool_desc": "",
                }
            ),
            "object_ids": [],
        }
    return None


def _find_field_mapping(
    obj_meta: dict[str, Any],
    field_name: str,
) -> dict[str, Any] | None:
    target = str(field_name or "").strip().lower()
    if not target:
        return None
    for mapping in obj_meta.get("field_mappings") or []:
        if str(mapping.get("field_name") or "").strip().lower() == target:
            return mapping
    return None


def _mapping_for_pool(
    obj_meta: dict[str, Any],
    pool_id: str,
) -> dict[str, Any] | None:
    for mapping in obj_meta.get("field_mappings") or []:
        if str(mapping.get("pool_id") or "") == pool_id:
            return mapping
    return None


def complete_topology(
    recalled_pools: Any,
    question: Any = "",
    *,
    relations: list[dict[str, Any]] | None = None,
    objects: list[dict[str, Any]] | None = None,
    pools: list[dict[str, Any]] | None = None,
    pool_catalog: dict[str, dict[str, Any]] | None = None,
    broken_pools: list[dict[str, Any]] | None = None,
    broken_pool_ids: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """对精排候选补齐多对象最小连通子图所需的结构字段与关系提示。"""
    if isinstance(recalled_pools, str):
        # 兼容 complete_topology(question, recalled_pools) 位置参数顺序
        actual_question = recalled_pools
        actual_pools = list(question) if isinstance(question, (list, tuple)) else []
    else:
        actual_question = str(question or "")
        actual_pools = list(recalled_pools or [])

    with _LOCK:
        base_relations = copy.deepcopy(_RELATIONS)
        base_objects = copy.deepcopy(_OBJECTS)
        base_catalog = copy.deepcopy(_POOL_CATALOG)
        base_broken_pools = set(_BROKEN_POOLS)

    if relations is not None:
        base_relations = [
            relation
            for raw in relations
            if (relation := _normalize_relation(raw)) is not None
        ]
    if objects is not None:
        normalized_objects: dict[str, dict[str, Any]] = {}
        for raw in objects or []:
            obj = _normalize_object(raw)
            if obj is not None:
                normalized_objects[obj["object_id"]] = obj
        base_objects = normalized_objects
    broken_objects = {
        obj_id
        for obj_id, obj in base_objects.items()
        if obj.get("health_status") == "BROKEN" or obj.get("status") != "ACTIVE"
    }
    if broken_pool_ids is not None:
        for value in broken_pool_ids:
            text = str(value or "").strip()
            if text:
                base_broken_pools.add(text)
    for raw in broken_pools or []:
        if isinstance(raw, dict):
            text = str(raw.get("pool_id") or "").strip()
        else:
            text = str(raw or "").strip()
        if text:
            base_broken_pools.add(text)

    catalog: dict[str, dict[str, Any]] = dict(base_catalog)
    if pools is not None:
        catalog = {}
        for raw in pools:
            if not isinstance(raw, dict):
                continue
            entry = _normalize_pool_entry(raw)
            if entry["pool_id"]:
                catalog[entry["pool_id"]] = entry
    if pool_catalog:
        for pool_id, raw in pool_catalog.items():
            if isinstance(raw, dict):
                entry = _normalize_pool_entry(raw)
                entry["pool_id"] = str(entry.get("pool_id") or pool_id)
                catalog[str(pool_id)] = entry

    # 1. 过滤命中语义字段与熔断对象
    filtered: list[dict[str, Any]] = []
    skipped_broken: list[str] = []
    object_meta_loaded = bool(base_objects)
    for raw_candidate in actual_pools:
        if not isinstance(raw_candidate, dict):
            continue
        candidate = copy.deepcopy(raw_candidate)
        pool_id = str(candidate.get("pool_id") or "")
        if pool_id and pool_id in base_broken_pools:
            skipped_broken.append(pool_id)
            continue
        catalog_entry = catalog.get(pool_id) if pool_id else None
        if _is_noise_pool_entry(catalog_entry) or _is_noise_pool_entry(candidate):
            continue
        raw_object_ids = candidate.get("object_ids")
        if not raw_object_ids and catalog_entry is not None:
            raw_object_ids = catalog_entry.get("object_ids")
        object_ids = _as_str_list(raw_object_ids)
        if not object_ids:
            owner = candidate.get("owner_object_id") or (
                catalog_entry.get("owner_object_id") if catalog_entry else None
            )
            if owner:
                object_ids = [str(owner)]
        if object_meta_loaded:
            healthy_object_ids = [
                obj_id
                for obj_id in object_ids
                if obj_id in base_objects and obj_id not in broken_objects
            ]
            if object_ids and not healthy_object_ids:
                skipped_broken.append(pool_id)
                continue
            candidate["object_ids"] = healthy_object_ids
        else:
            candidate["object_ids"] = object_ids
        filtered.append(candidate)

    existing_pool_ids = {
        str(item.get("pool_id") or "")
        for item in filtered
        if item.get("pool_id")
    }

    # 2. 收集命中对象并构建健康子图
    hit_objects: list[str] = []
    for candidate in filtered:
        for obj_id in _as_str_list(candidate.get("object_ids")):
            if obj_id in broken_objects:
                continue
            if obj_id not in hit_objects:
                hit_objects.append(obj_id)

    adjacency = _build_adjacency(base_relations, base_objects, broken_objects)
    usable_terminals = [obj_id for obj_id in hit_objects if obj_id in adjacency]
    tree_nodes, tree_edges, paths, unreachable = _minimal_connected_subgraph(
        adjacency, usable_terminals
    )

    completions: list[dict[str, Any]] = []
    completion_by_key: dict[str, dict[str, Any]] = {}
    added_pools: list[dict[str, Any]] = []

    def _register_completion(
        completion_type: str,
        object_id: str,
        field_name: str,
        pool_id: str | None,
        mapping: dict[str, Any] | None,
        reason: str,
        extra_object_ids: list[str] | None = None,
    ) -> None:
        pool_key = str(pool_id or "").strip()
        already_recalled = bool(pool_key and pool_key in existing_pool_ids)
        if pool_key and (
            pool_key not in catalog
            or _is_noise_pool_entry(catalog.get(pool_key))
        ):
            pool_key = ""
        key = f"pool:{pool_key}" if pool_key else f"column:{field_name.lower()}"
        if key in completion_by_key:
            entry = completion_by_key[key]
            for obj_id in [object_id, *(extra_object_ids or [])]:
                if obj_id and obj_id not in entry["object_ids"]:
                    entry["object_ids"].append(obj_id)
            return
        pool_entry = (
            _catalog_lookup(pool_key, catalog, mapping) if pool_key else None
        )
        if _is_noise_pool_entry(pool_entry):
            pool_entry = None
            pool_key = ""
        pool_name = (
            str(pool_entry.get("pool_name") or "")
            if pool_entry
            else str((mapping or {}).get("pool_name") or field_name)
        )
        object_ids = [object_id] if object_id else []
        for obj_id in extra_object_ids or []:
            if obj_id and obj_id not in object_ids:
                object_ids.append(obj_id)
        entry = {
            "pool_id": pool_key or None,
            "pool_name": pool_name,
            "field_name": field_name,
            "object_id": object_id,
            "object_ids": object_ids,
            "completion_type": completion_type,
            "reason": reason,
            "already_recalled": already_recalled,
        }
        completion_by_key[key] = entry
        completions.append(entry)
        if pool_entry and pool_key and not already_recalled:
            added = copy.deepcopy(pool_entry)
            added["pool_id"] = pool_key
            if not added.get("object_ids"):
                added["object_ids"] = list(object_ids)
            elif object_ids:
                merged_ids = list(added["object_ids"])
                for obj_id in object_ids:
                    if obj_id not in merged_ids and obj_id not in broken_objects:
                        merged_ids.append(obj_id)
                added["object_ids"] = merged_ids
            added["graph_completed"] = True
            added["completion_type"] = completion_type
            added["completion_reason"] = reason
            added.setdefault("card_text", _build_card_text_fallback(added))
            added.setdefault("pool_name", pool_name)
            added.setdefault("synonyms", [])
            added.setdefault("score", 0.0)
            added.setdefault("rrf_score", 0.0)
            added["score"] = float(added.get("score") or 0.0)
            added_pools.append(added)

    def _resolve_pool_for_field(
        object_id: str, field_name: str
    ) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
        obj_meta = base_objects.get(object_id)
        if obj_meta is None:
            return None, None, None
        mapping = _find_field_mapping(obj_meta, field_name)
        if mapping is not None:
            pool_id = str(mapping.get("pool_id") or "").strip() or None
            if pool_id and pool_id in base_broken_pools:
                return None, mapping, obj_meta
            if pool_id and (
                pool_id not in catalog
                or _is_noise_pool_entry(catalog.get(pool_id))
            ):
                return None, mapping, obj_meta
            return pool_id, mapping, obj_meta
        # 尝试从语义字段目录按池名/对象映射反查
        for pool_id, entry in catalog.items():
            if pool_id in base_broken_pools or _is_noise_pool_entry(entry):
                continue
            if object_id in _as_str_list(entry.get("object_ids")) and str(
                entry.get("pool_name") or ""
            ).strip().lower() == str(field_name).strip().lower():
                return pool_id, None, obj_meta
        return None, None, obj_meta

    connected_object_ids = [
        obj_id
        for obj_id in sorted(tree_nodes)
        if obj_id in base_objects and obj_id not in broken_objects
    ]

    # 3. 关系边：桥接关联键 + 结构化关系提示
    relation_hints_struct: list[dict[str, Any]] = []
    relation_hint_strings: list[str] = []
    seen_relation_keys: set[tuple[Any, ...]] = set()
    for relation in tree_edges:
        key = (
            relation.get("edge_id"),
            relation["source_object_id"],
            relation["target_object_id"],
        )
        if key in seen_relation_keys:
            continue
        seen_relation_keys.add(key)
        source_id = relation["source_object_id"]
        target_id = relation["target_object_id"]
        if source_id in broken_objects or target_id in broken_objects:
            continue
        source_name = str(
            (base_objects.get(source_id) or {}).get("object_name") or source_id
        )
        target_name = str(
            (base_objects.get(target_id) or {}).get("object_name") or target_id
        )
        join_descriptions: list[str] = []
        source_meta = base_objects.get(source_id) or {}
        target_meta = base_objects.get(target_id) or {}
        path_time_columns = {
            str(column).lower()
            for column in (
                _as_str_list(source_meta.get("time_columns"))
                + _as_str_list(target_meta.get("time_columns"))
            )
            if column
        }
        for key_pair in relation.get("join_keys") or []:
            left_field = str(key_pair.get("left_field") or "")
            right_field = str(key_pair.get("right_field") or "")
            for obj_id, field_name in (
                (source_id, left_field),
                (target_id, right_field),
            ):
                if not field_name or obj_id in broken_objects:
                    continue
                pool_id, mapping, obj_meta = _resolve_pool_for_field(obj_id, field_name)
                if pool_id and pool_id in base_broken_pools:
                    continue
                if mapping is not None and mapping.get("pool_id") in base_broken_pools:
                    continue
                if not pool_id and mapping is None:
                    # 仍尝试查找同名语义字段（按 pool_name 精确）
                    for candidate_pool_id, entry in catalog.items():
                        if candidate_pool_id in base_broken_pools or _is_noise_pool_entry(entry):
                            continue
                        if str(entry.get("pool_name") or "").strip().lower() == field_name.lower():
                            pool_id = candidate_pool_id
                            mapping = _mapping_for_pool(obj_meta, pool_id) if obj_meta else None
                            break
                is_time_join = field_name.lower() in path_time_columns
                _register_completion(
                    "TIME_WATERMARK" if is_time_join else "JOIN_KEY",
                    obj_id,
                    field_name,
                    pool_id,
                    mapping,
                    (
                        f"补齐 {source_name} 与 {target_name} 的时间水位列/关联键字段 {field_name}"
                        if is_time_join
                        else f"补齐 {source_name} 与 {target_name} 的关联键字段 {field_name}"
                    ),
                    extra_object_ids=[target_id if obj_id == source_id else source_id],
                )
                join_descriptions.append(f"{left_field} = {right_field}")
        relation_hint = {
            "edge_id": relation.get("edge_id"),
            "source_object_id": source_id,
            "source_object_name": source_name,
            "target_object_id": target_id,
            "target_object_name": target_name,
            "relation_label": relation.get("relation_label") or "",
            "cardinality": relation.get("cardinality") or "",
            "time_align_mode": relation.get("time_align_mode") or "NONE",
            "route_priority": relation.get("route_priority") or "NORMAL",
            "join_type": relation.get("join_type") or "INNER",
            "join_keys": relation.get("join_keys") or [],
            "description": relation.get("description") or "",
            "relation_hint": (
                f"{source_name} -[{relation.get('relation_label') or '关联'}"
                f"({relation.get('cardinality')})]-> {target_name} "
                f"ON {' AND '.join(join_descriptions) if join_descriptions else '关联键'}"
            ),
        }
        relation_hints_struct.append(relation_hint)
        relation_hint_strings.append(relation_hint["relation_hint"])

    # 4. 公共时间水位列（路径对象并集中存在的时间列，跨事实/维度对象均可补齐）
    for obj_id in connected_object_ids:
        obj_meta = base_objects[obj_id]
        for time_column in _as_str_list(obj_meta.get("time_columns")):
            pool_id, mapping, _ = _resolve_pool_for_field(obj_id, time_column)
            if pool_id and pool_id in base_broken_pools:
                continue
            if mapping is not None and mapping.get("pool_id") in base_broken_pools:
                continue
            _register_completion(
                "TIME_WATERMARK",
                obj_id,
                time_column,
                pool_id,
                mapping,
                f"补齐对象 {obj_meta.get('object_name') or obj_id} 的公共时间水位列 {time_column}",
                extra_object_ids=list(connected_object_ids),
            )

    # 5. 主键字段（join key 已补齐时不重复）
    for obj_id in connected_object_ids:
        obj_meta = base_objects[obj_id]
        for pk_field in _as_str_list(obj_meta.get("primary_key_columns")):
            pool_id, mapping, _ = _resolve_pool_for_field(obj_id, pk_field)
            if pool_id and pool_id in base_broken_pools:
                continue
            if mapping is not None and mapping.get("pool_id") in base_broken_pools:
                continue
            _register_completion(
                "PRIMARY_KEY",
                obj_id,
                pk_field,
                pool_id,
                mapping,
                f"补齐对象 {obj_meta.get('object_name') or obj_id} 的主键字段 {pk_field}",
            )

    # 6. RLS 权限列
    for obj_id in connected_object_ids:
        obj_meta = base_objects[obj_id]
        for rls_column in _as_str_list(obj_meta.get("rls_columns")):
            pool_id, mapping, _ = _resolve_pool_for_field(obj_id, rls_column)
            if pool_id and pool_id in base_broken_pools:
                continue
            if mapping is not None and mapping.get("pool_id") in base_broken_pools:
                continue
            _register_completion(
                "RLS_COLUMN",
                obj_id,
                rls_column,
                pool_id,
                mapping,
                f"补齐对象 {obj_meta.get('object_name') or obj_id} 的 RLS 权限列 {rls_column}",
            )

    completed_pools = list(filtered)
    for candidate in added_pools:
        candidate_pool_id = str(candidate.get("pool_id") or "")
        if candidate_pool_id and candidate_pool_id in existing_pool_ids:
            continue
        if candidate_pool_id and any(
            str(item.get("pool_id") or "") == candidate_pool_id
            for item in completed_pools
        ):
            continue
        # 过滤掉仍包含熔断对象关联的补齐池（仅在全部关联对象均熔断时拒绝）
        raw_candidate_object_ids = _as_str_list(candidate.get("object_ids"))
        candidate_object_ids = [
            obj_id
            for obj_id in raw_candidate_object_ids
            if obj_id not in broken_objects
        ]
        if raw_candidate_object_ids and not candidate_object_ids:
            continue
        candidate["object_ids"] = candidate_object_ids
        completed_pools.append(candidate)

    return {
        "question": actual_question,
        "pools": completed_pools,
        "completed_pools": completed_pools,
        "graph_completed": completions,
        "completed_pool_ids": [
            str(item.get("pool_id"))
            for item in added_pools
            if item.get("pool_id")
        ],
        "relations": relation_hints_struct,
        "relation_hints": relation_hint_strings,
        "relation_hint": "；".join(relation_hint_strings),
        "paths": paths,
        "hit_objects": hit_objects,
        "connected_objects": connected_object_ids,
        "unreachable_objects": sorted(unreachable),
        "skipped_broken_pools": skipped_broken,
    }


complete_graph = complete_topology


def get_relation_hints(recalled_pools: list[dict[str, Any]] | None = None) -> list[str]:
    """便捷入口：从当前图状态按候选所属对象推导关系提示列表。"""
    result = complete_topology(recalled_pools or [])
    return list(result.get("relation_hints") or [])


__all__ = [
    "GraphCompletionError",
    "reload_snapshot",
    "reload_graph",
    "get_graph_snapshot",
    "complete_topology",
    "complete_graph",
    "get_relation_hints",
]
