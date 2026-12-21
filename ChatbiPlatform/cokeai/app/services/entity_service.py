"""Elasticsearch 高基数实体索引与值对齐服务。

- 从 ``cokecatalog`` 全量快照的 ``entities`` 同步实体索引（自动建索引、批量写入）；
- 支持中文子串模糊匹配与编码/名称精确匹配；
- 按总纲阈值判定 ``EXACT_MATCH`` / ``AMBIGUOUS`` / ``NOT_FOUND``。

本模块只依赖 Elasticsearch，严禁引入任何 PostgreSQL 驱动或数据库连接串。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from elasticsearch import AsyncElasticsearch
from elasticsearch import NotFoundError

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_INDEX_PREFIX = "chatbi_entity_"
_EXACT_CODE_BOOST = 10.0
_EXACT_NAME_BOOST = 8.0
_SUBSTRING_BOOST = 4.0
_EXACT_SCORE_MIN = 3.0
_EXACT_RATIO = 1.35
_INDEX_SETTINGS = {"number_of_shards": 1, "number_of_replicas": 0}
_INDEX_MAPPINGS = {
    "properties": {
        "code": {"type": "keyword"},
        "name": {"type": "keyword"},
        "aliases": {"type": "keyword"},
    }
}


class EntityServiceError(RuntimeError):
    """实体索引同步或检索失败。"""


def index_name_for(entity_index_key: str) -> str:
    """将实体索引键规范化为合法的 Elasticsearch 索引名。"""
    key = re.sub(r"[^a-z0-9_]+", "_", str(entity_index_key or "").strip().lower())
    key = key.strip("_")
    if not key:
        raise EntityServiceError("entity_index_key 不能为空")
    return f"{_INDEX_PREFIX}{key}"


def _create_client(settings: Settings | None = None) -> AsyncElasticsearch:
    settings = settings or get_settings()
    url = (settings.ELASTICSEARCH_URL or "http://127.0.0.1:9200").strip()
    return AsyncElasticsearch(
        hosts=[url],
        request_timeout=10.0,
        max_retries=1,
    )


def _normalize_records(records: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in records or []:
        if not isinstance(raw, dict):
            continue
        code = str(raw.get("code") or "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        name = str(raw.get("name") or code).strip() or code
        aliases_raw = raw.get("aliases") or []
        if isinstance(aliases_raw, str):
            aliases_raw = [aliases_raw]
        aliases = [
            str(item).strip()
            for item in aliases_raw
            if str(item).strip() and str(item).strip() != name
        ]
        normalized.append({"code": code, "name": name, "aliases": aliases})
    return normalized


async def _delete_stale_indices(
    client: AsyncElasticsearch, desired_indices: set[str]
) -> None:
    try:
        existing = await client.indices.get(
            index=f"{_INDEX_PREFIX}*",
            allow_no_indices=True,
            expand_wildcards="all",
        )
    except NotFoundError:
        return
    except Exception:  # noqa: BLE001 - 清理失败不影响本次索引同步
        logger.debug("查询既有实体索引失败", exc_info=True)
        return
    for name in existing:
        if name in desired_indices:
            continue
        try:
            await client.indices.delete(index=name)
        except NotFoundError:
            continue
        except Exception:  # noqa: BLE001
            logger.warning("删除过期实体索引失败：%s", name, exc_info=True)


async def sync_entities(
    entities: list[dict[str, Any]] | None,
    settings: Settings | None = None,
) -> int:
    """按全量快照重建实体索引，返回写入的实体记录总数。"""
    payload = [item for item in (entities or []) if isinstance(item, dict)]
    client = _create_client(settings)
    total_records = 0
    desired_indices: set[str] = set()
    try:
        for entity in payload:
            key = str(entity.get("entity_index_key") or "").strip()
            if not key:
                continue
            try:
                index = index_name_for(key)
                desired_indices.add(index)
                records = _normalize_records(entity.get("records"))
                try:
                    await client.indices.delete(index=index)
                except NotFoundError:
                    pass
                await client.indices.create(
                    index=index,
                    settings=_INDEX_SETTINGS,
                    mappings=_INDEX_MAPPINGS,
                )
                if records:
                    actions: list[dict[str, Any]] = []
                    for record in records:
                        actions.append({"index": {"_index": index, "_id": record["code"]}})
                        actions.append(record)
                    response = await client.bulk(operations=actions)
                    if isinstance(response, dict) and response.get("errors"):
                        raise EntityServiceError(f"实体索引 {index} 批量写入存在失败记录")
                await client.indices.refresh(index=index)
                total_records += len(records)
            except EntityServiceError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise EntityServiceError(f"实体索引同步失败（{key}）：{exc}") from exc

        await _delete_stale_indices(client, desired_indices)
        return total_records
    finally:
        await client.close()


def _escape_wildcard(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("*", "\\*")
        .replace("?", "\\?")
    )


def _build_ground_query(raw_value: str) -> dict[str, Any]:
    escaped = _escape_wildcard(raw_value)
    should: list[dict[str, Any]] = [
        {"term": {"code": {"value": raw_value, "boost": _EXACT_CODE_BOOST}}},
        {"term": {"name": {"value": raw_value, "boost": _EXACT_NAME_BOOST}}},
        {"term": {"aliases": {"value": raw_value, "boost": _EXACT_NAME_BOOST}}},
    ]
    upper_value = raw_value.upper()
    if upper_value != raw_value:
        should.append(
            {"term": {"code": {"value": upper_value, "boost": _EXACT_CODE_BOOST}}}
        )
    should.extend(
        [
            {
                "wildcard": {
                    "name": {
                        "value": f"*{escaped}*",
                        "boost": _SUBSTRING_BOOST,
                        "case_insensitive": True,
                    }
                }
            },
            {
                "wildcard": {
                    "aliases": {
                        "value": f"*{escaped}*",
                        "boost": _SUBSTRING_BOOST,
                        "case_insensitive": True,
                    }
                }
            },
        ]
    )
    return {"bool": {"should": should, "minimum_should_match": 1}}


def _empty_result(status: str = "NOT_FOUND") -> dict[str, Any]:
    return {
        "match_status": status,
        "resolved_code": None,
        "resolved_name": None,
        "candidates": [],
    }


async def ground_entity(
    entity_index_key: str,
    raw_value: str,
    top_k: int = 5,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """将原始实体文本对齐到规范编码，返回 EXACT_MATCH / AMBIGUOUS / NOT_FOUND。"""
    raw = str(raw_value or "").strip()
    key = str(entity_index_key or "").strip()
    if not key or not raw:
        return _empty_result()
    try:
        index = index_name_for(key)
    except EntityServiceError:
        return _empty_result()
    fetch_size = max(int(top_k or 5), 2)
    client = _create_client(settings)
    try:
        try:
            response = await client.search(
                index=index,
                query=_build_ground_query(raw),
                size=fetch_size,
                track_scores=True,
            )
        except NotFoundError:
            return _empty_result()
        except Exception as exc:  # noqa: BLE001
            raise EntityServiceError(f"实体对齐检索失败（{key}）：{exc}") from exc
    finally:
        await client.close()

    hits = (response.get("hits") or {}).get("hits") or []
    parsed: list[dict[str, Any]] = []
    for hit in hits:
        source = hit.get("_source") or {}
        code = str(source.get("code") or "")
        if not code:
            continue
        score = float(hit.get("_score") or 0.0)
        if score <= 0:
            continue
        parsed.append(
            {
                "code": code,
                "name": str(source.get("name") or code),
                "score": score,
            }
        )
    parsed.sort(key=lambda item: (-item["score"], item["code"]))
    candidates = [
        {
            "code": item["code"],
            "name": item["name"],
            "score": round(float(item["score"]), 4),
        }
        for item in parsed[: max(int(top_k or 5), 1)]
    ]
    if not parsed:
        return _empty_result()

    top1 = parsed[0]
    top2 = parsed[1] if len(parsed) > 1 else None
    top1_score = float(top1["score"])
    if top1_score < _EXACT_SCORE_MIN:
        return {
            "match_status": "NOT_FOUND",
            "resolved_code": None,
            "resolved_name": None,
            "candidates": candidates,
        }
    is_exact = top2 is None or top1_score >= float(top2["score"]) * _EXACT_RATIO
    if is_exact:
        return {
            "match_status": "EXACT_MATCH",
            "resolved_code": top1["code"],
            "resolved_name": top1["name"],
            "candidates": candidates,
        }
    return {
        "match_status": "AMBIGUOUS",
        "resolved_code": None,
        "resolved_name": None,
        "candidates": candidates,
    }
