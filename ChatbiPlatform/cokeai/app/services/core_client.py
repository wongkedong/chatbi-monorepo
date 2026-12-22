"""cokecatalog 内部 HTTP 客户端：仅通过 HTTP 同步语义字段快照，严禁直连数据库。"""

from __future__ import annotations

from typing import Any

import httpx

from app.config import Settings, get_settings


class CoreServiceClientError(RuntimeError):
    """调用 cokecatalog 内部接口失败。"""


async def fetch_pools_snapshot(settings: Settings | None = None) -> list[dict[str, Any]]:
    """主动回拉 cokecatalog 的活跃语义字段快照。"""
    settings = settings or get_settings()
    if not settings.CORE_SERVICE_URL:
        raise CoreServiceClientError("CORE_SERVICE_URL 未配置，无法回拉语义字段快照")

    url = f"{settings.CORE_SERVICE_URL}/internal/v1/meta/pools/snapshot"
    headers = {"X-Internal-Token": settings.INTERNAL_TOKEN}
    try:
        async with httpx.AsyncClient(
            timeout=settings.CORE_SERVICE_TIMEOUT, trust_env=False
        ) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPError as exc:
        raise CoreServiceClientError(f"拉取语义字段快照失败：{exc}") from exc
    except ValueError as exc:
        raise CoreServiceClientError("语义字段快照响应不是合法 JSON") from exc

    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("pools", "items", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    raise CoreServiceClientError("语义字段快照响应格式不符合契约（缺少 pools 列表）")


async def fetch_meta_snapshot(settings: Settings | None = None) -> dict[str, Any]:
    """主动回拉 cokecatalog 全量元数据快照（domains/pools/few_shots/entities）。"""
    settings = settings or get_settings()
    if not settings.CORE_SERVICE_URL:
        raise CoreServiceClientError("CORE_SERVICE_URL 未配置，无法回拉全量元数据快照")

    url = f"{settings.CORE_SERVICE_URL}/internal/v1/meta/snapshot"
    headers = {"X-Internal-Token": settings.INTERNAL_TOKEN}
    try:
        async with httpx.AsyncClient(
            timeout=settings.CORE_SERVICE_TIMEOUT, trust_env=False
        ) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPError as exc:
        raise CoreServiceClientError(f"拉取全量元数据快照失败：{exc}") from exc
    except ValueError as exc:
        raise CoreServiceClientError("全量元数据快照响应不是合法 JSON") from exc

    if not isinstance(payload, dict):
        raise CoreServiceClientError("全量元数据快照响应必须为对象")
    normalized: dict[str, Any] = {}
    for key in (
        "domains",
        "pools",
        "broken_pools",
        "few_shots",
        "entities",
        "model_routes",
        "relations",
        "objects",
        "dictionaries",
        "master_value_sources",
        "master_aliases",
        "entity_relations",
        "field_groups",
        "business_rules",
    ):
        value = payload.get(key)
        if value is None:
            normalized[key] = []
        elif isinstance(value, list):
            normalized[key] = [item for item in value if isinstance(item, dict)]
        else:
            raise CoreServiceClientError(f"全量元数据快照字段 {key} 必须为数组")
    rag_config = payload.get("rag_config")
    normalized["rag_config"] = (
        dict(rag_config) if isinstance(rag_config, dict) else {}
    )
    alias = (
        payload.get("active_es_alias")
        or normalized["rag_config"].get("active_es_alias")
        or "coke_semantic_active"
    )
    normalized["active_es_alias"] = str(alias).strip() or "coke_semantic_active"
    active_index = (
        payload.get("active_es_index_name")
        or normalized["rag_config"].get("active_es_index_name")
    )
    normalized["active_es_index_name"] = (
        str(active_index).strip() if active_index else None
    )
    return normalized
