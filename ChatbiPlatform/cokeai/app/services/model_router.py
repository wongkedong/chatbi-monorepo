"""多版本 / LoRA Adapter 确定性分流器（纯内存快照，零数据库直连）。

选路优先级：
1. ``force_model_version``（显式强制版本）；
2. ``domain_pinning``（命中业务域绑定，如 dom_limit -> lora-finance-v1）；
3. 全局 ``traffic_weight`` 确定性灰度切分
   （``int(sha256(routing_key)) % total_weight``）；
4. ``is_fallback`` 基座路由兜底。
"""

from __future__ import annotations

import copy
import hashlib
import threading
from typing import Any

from app.services import recall_service

DEFAULT_ROUTES: list[dict[str, Any]] = [
    {
        "route_id": "base-27b",
        "display_name": "基座 27B（全量 Prompt 兜底）",
        "adapter_model_name": "base-27b",
        "prompt_mode": "FULL",
        "traffic_weight": 100,
        "domain_pinning": [],
        "is_fallback": True,
        "is_enabled": True,
        "description": "默认兜底基座模型，承接全量流量",
        "engine_mode": "DSL",
        "sc_votes": 1,
    },
    {
        "route_id": "lora-finance-v1",
        "display_name": "金融领域 LoRA v1（紧凑 Prompt）",
        "adapter_model_name": "lora-finance-v1",
        "prompt_mode": "COMPACT_LORA",
        "traffic_weight": 0,
        "domain_pinning": [],
        "is_fallback": False,
        "is_enabled": True,
        "description": "金融领域微调 Adapter，默认权重 0",
        "engine_mode": "DSL",
        "sc_votes": 1,
    },
]

_LOCK = threading.RLock()
_ROUTES: list[dict[str, Any]] = copy.deepcopy(DEFAULT_ROUTES)


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _parse_text_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            parsed = value
            import json

            loaded = json.loads(value)
            parsed = loaded if isinstance(loaded, list) else value
        except Exception:  # noqa: BLE001
            parsed = [item.strip() for item in value.split(",") if item.strip()]
    else:
        parsed = value
    if isinstance(parsed, (list, tuple, set)):
        result: list[str] = []
        for item in parsed:
            text = str(item).strip()
            if text and text not in result:
                result.append(text)
        return result
    return []


def normalize_route(raw: dict[str, Any]) -> dict[str, Any]:
    route = raw or {}
    route_id = str(route.get("route_id") or "").strip()
    adapter = str(route.get("adapter_model_name") or route_id).strip() or route_id
    prompt_mode = str(route.get("prompt_mode") or "FULL").strip().upper()
    if prompt_mode not in {"FULL", "COMPACT_LORA"}:
        prompt_mode = "FULL"
    try:
        weight = int(route.get("traffic_weight") or 0)
    except (TypeError, ValueError):
        weight = 0
    weight = max(0, min(100, weight))
    engine_mode = str(route.get("engine_mode") or "DSL").strip().upper()
    if engine_mode == "AUTO":
        engine_mode = "DSL"
    if engine_mode not in {"DSL", "S2SQL"}:
        engine_mode = "DSL"
    try:
        sc_votes = int(route.get("sc_votes") or 1)
    except (TypeError, ValueError):
        sc_votes = 1
    sc_votes = max(1, min(9, sc_votes))
    return {
        "route_id": route_id,
        "display_name": str(route.get("display_name") or route_id),
        "adapter_model_name": adapter,
        "prompt_mode": prompt_mode,
        "traffic_weight": weight,
        "domain_pinning": _parse_text_list(route.get("domain_pinning")),
        "is_fallback": _as_bool(route.get("is_fallback"), False),
        "is_enabled": _as_bool(route.get("is_enabled"), True),
        "description": str(route.get("description") or ""),
        "engine_mode": engine_mode,
        "sc_votes": sc_votes,
        "summary_model_version": (
            str(route.get("summary_model_version")).strip()
            if route.get("summary_model_version")
            else None
        ),
        "summary_enabled": _as_bool(route.get("summary_enabled"), True),
    }


def reload_routes(routes: list[dict[str, Any]] | None) -> int:
    """线程安全热刷新路由表；空列表时回退默认基座路由。"""
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in routes or []:
        if not isinstance(raw, dict):
            continue
        route = normalize_route(raw)
        route_id = route["route_id"]
        if not route_id or route_id in seen:
            continue
        seen.add(route_id)
        normalized.append(route)
    if not normalized:
        normalized = copy.deepcopy(DEFAULT_ROUTES)
    with _LOCK:
        global _ROUTES
        _ROUTES = normalized
    return len(normalized)


def get_routes() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(route) for route in _ROUTES]


def _enabled_routes() -> list[dict[str, Any]]:
    with _LOCK:
        return [copy.deepcopy(route) for route in _ROUTES if route.get("is_enabled")]


def get_fallback_route() -> dict[str, Any]:
    """返回启用的兜底路由（优先 is_fallback，其次 base-27b）。"""
    enabled = _enabled_routes()
    for route in sorted(enabled, key=lambda item: item["route_id"]):
        if route.get("is_fallback"):
            return route
    for route in enabled:
        if route.get("route_id") == "base-27b":
            return route
    if enabled:
        return enabled[0]
    return copy.deepcopy(DEFAULT_ROUTES[0])


def _matched_domain_ids(
    question: str, domains: list[Any] | None = None
) -> list[str]:
    matched: list[str] = []
    source = domains
    if source is None:
        try:
            source = recall_service.match_domains(question or "")
        except Exception:  # noqa: BLE001 - 召回异常时退化为无业务域命中
            source = []
    for item in source or []:
        if isinstance(item, dict):
            domain_id = str(item.get("domain_id") or "").strip()
        else:
            domain_id = str(item or "").strip()
        if domain_id and domain_id not in matched:
            matched.append(domain_id)
    return matched


def _select_by_weight(
    routes: list[dict[str, Any]], routing_key: str
) -> dict[str, Any] | None:
    weighted = [route for route in routes if int(route.get("traffic_weight") or 0) > 0]
    if not weighted:
        return None
    weighted.sort(key=lambda item: item["route_id"])
    total = sum(int(route["traffic_weight"]) for route in weighted)
    if total <= 0:
        return None
    digest = hashlib.sha256(str(routing_key or "").encode("utf-8")).hexdigest()
    bucket = int(digest, 16) % total
    cursor = 0
    for route in weighted:
        cursor += int(route["traffic_weight"])
        if bucket < cursor:
            return route
    return weighted[-1]


def select_route(
    question: str = "",
    *,
    domains: list[Any] | None = None,
    routing_key: str = "",
    force_model_version: str | None = None,
) -> dict[str, Any]:
    """按优先级确定性选择本次请求使用的模型路由。"""
    enabled = _enabled_routes()
    forced = str(force_model_version or "").strip()
    if forced:
        for route in sorted(enabled, key=lambda item: item["route_id"]):
            if route["route_id"] == forced or route["adapter_model_name"] == forced:
                return route
        return {
            "route_id": forced,
            "display_name": forced,
            "adapter_model_name": forced,
            "prompt_mode": "FULL",
            "traffic_weight": 100,
            "domain_pinning": [],
            "is_fallback": False,
            "is_enabled": True,
            "description": "force_model_version 指定路由",
            "engine_mode": "DSL",
            "sc_votes": 1,
        }

    matched_domains = _matched_domain_ids(question, domains)
    if matched_domains:
        pinned = [
            route
            for route in enabled
            if set(route.get("domain_pinning") or []) & set(matched_domains)
        ]
        if pinned:
            pinned.sort(
                key=lambda item: (
                    -int(item.get("traffic_weight") or 0),
                    item["route_id"],
                )
            )
            return pinned[0]

    selected = _select_by_weight(enabled, routing_key or question)
    if selected is not None:
        return selected
    return get_fallback_route()


def get_summary_route_config() -> dict[str, Any]:
    """返回 SUMMARY 阶段独立模型绑定（不影响主解析 select_route 结果）。"""
    enabled = _enabled_routes()
    candidates = sorted(
        enabled,
        key=lambda item: (
            not bool(item.get("is_fallback")),
            -int(item.get("traffic_weight") or 0),
            item["route_id"],
        ),
    )
    for route in candidates:
        if not route.get("summary_enabled", True):
            continue
        return {
            "enabled": True,
            "model_version": route.get("summary_model_version") or None,
            "route_id": route.get("route_id"),
        }
    return {"enabled": False, "model_version": None, "route_id": None}
