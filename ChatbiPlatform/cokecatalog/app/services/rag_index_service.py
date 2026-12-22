"""Phase 6B Task 1：ES 8.x 多版本向量索引编排与 Alias 留优服务。

职责：
- 基于 Phase 6A 语义字段生成富语义卡片 ``card_text``；
- 调用 ``cokeai`` ``/internal/v1/rag/encode`` 批量编码（未就绪时回退确定性哈希向量）；
- 创建独立物理索引 ``coke_semantic_{version_id}`` 并写入 dense_vector 文档；
- 通过 ES ``_aliases`` 单次原子操作维护 ``coke_semantic_active`` 别名与数据库
  ``is_active`` 标记，实现零停机切换与秒级回滚；
- 支持最佳版本留存标记与历史废弃版本安全删除（同步清理物理索引）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import httpx
from elasticsearch import Elasticsearch, NotFoundError
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db.database import get_meta_conn
from app.models.rag import DEFAULT_EMBEDDING_DIM, DEFAULT_EMBEDDING_MODEL
from app.services import meta_service

logger = logging.getLogger(__name__)

INDEX_PREFIX = "coke_semantic_"
ACTIVE_ALIAS = "coke_semantic_active"
_VERSION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,55}$")
_DEFAULT_NUMBER_TYPES = {"NUMBER", "NUMERIC", "FLOAT", "DOUBLE", "INT", "INTEGER", "DECIMAL"}


class RagIndexError(RuntimeError):
    """RAG 索引编排异常。"""


class RagIndexValidationError(RagIndexError, ValueError):
    """RAG 索引参数或状态校验失败（路由映射为 400）。"""


class RagIndexNotFoundError(RagIndexError, LookupError):
    """RAG 索引版本不存在（路由映射为 404）。"""


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _response_body(response: Any) -> Any:
    """兼容 elasticsearch-py 8.x ObjectApiResponse 与普通 dict。"""
    if hasattr(response, "body"):
        return response.body
    return response


def _resolve_actor(admin_user: Any) -> str:
    """将 AuthUser / dict / 字符串统一解析为 created_by 用户标识。"""
    if admin_user is None:
        return "system"
    if isinstance(admin_user, str):
        return admin_user.strip() or "system"
    if isinstance(admin_user, Mapping):
        for key in ("user_id", "username", "sub"):
            value = str(admin_user.get(key) or "").strip()
            if value:
                return value
        return "system"
    for attr in ("user_id", "username"):
        value = str(getattr(admin_user, attr, "") or "").strip()
        if value:
            return value
    return "system"


def _to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse_json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _row_to_version(row: Any) -> dict[str, Any]:
    return {
        "version_id": str(row["version_id"]),
        "es_index_name": str(row["es_index_name"]),
        "embedding_model": str(row["embedding_model"]),
        "embedding_dim": int(row.get("embedding_dim") or DEFAULT_EMBEDDING_DIM),
        "bm25_weight": float(row.get("bm25_weight") if row.get("bm25_weight") is not None else 0.4),
        "vector_weight": float(
            row.get("vector_weight") if row.get("vector_weight") is not None else 0.6
        ),
        "rrf_k": int(row.get("rrf_k") or 60),
        "doc_count": int(row.get("doc_count") or 0),
        "status": str(row.get("status") or "BUILDING"),
        "is_active": bool(row.get("is_active")),
        "is_best": bool(row.get("is_best")),
        "metrics_json": _parse_json_dict(row.get("metrics_json")),
        "notes": row.get("notes"),
        "created_by": row.get("created_by"),
        "created_at": _to_iso(row.get("created_at")),
    }


def index_name_for_version(version_id: str) -> str:
    """返回版本对应的物理 ES 索引名 ``coke_semantic_{version_id}``。"""
    normalized = str(version_id or "").strip().lower()
    if not normalized or not _VERSION_ID_RE.match(normalized):
        raise RagIndexValidationError(
            "version_id 仅允许小写字母、数字、下划线和中划线，且长度不超过 56"
        )
    return f"{INDEX_PREFIX}{normalized}"


build_index_name = index_name_for_version


# ---------------------------------------------------------------------------
# 富语义字段卡片构建
# ---------------------------------------------------------------------------


def _normalize_synonyms(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            value = parsed if isinstance(parsed, list) else [value]
        except json.JSONDecodeError:
            value = [item.strip() for item in value.split(",") if item.strip()]
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _normalize_enum_values(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        value = parsed
    return dict(value) if isinstance(value, dict) else {}


def _infer_field_role(pool: Mapping[str, Any]) -> str:
    """基于既有元数据推断字段角色（时间维度 / 衍生指标 / 指标 / 维度）。"""
    if bool(pool.get("is_time_axis")):
        return "时间维度"
    if str(pool.get("pool_kind") or "BASE").upper() == "FORMULA":
        return "衍生指标"
    if str(pool.get("data_type") or "").upper() in _DEFAULT_NUMBER_TYPES:
        return "指标"
    return "维度"


def _format_enum_values(enum_values: Mapping[str, Any], limit: int = 20) -> str:
    items: list[str] = []
    for index, (label, code) in enumerate(enum_values.items()):
        if index >= limit:
            break
        label_text = str(label).strip()
        code_text = str(code).strip()
        if not label_text and not code_text:
            continue
        if code_text and code_text != label_text:
            items.append(f"{label_text}({code_text})")
        else:
            items.append(label_text or code_text)
    return "、".join(items)


def _build_card_text(
    *,
    pool: Mapping[str, Any],
    domain_name: str,
    object_names: list[str],
    role: str,
    synonyms: list[str],
    enum_values: Mapping[str, Any],
) -> str:
    pool_id = str(pool.get("pool_id") or "")
    pool_name = str(pool.get("pool_name") or pool_id)
    pool_desc = str(pool.get("pool_desc") or "").strip()
    column_comment = str(pool.get("column_comment") or "").strip()
    data_type = str(pool.get("data_type") or "STRING")
    unit = str(pool.get("unit") or "").strip()
    scope_type = str(pool.get("scope_type") or "SHARED_POOL")
    pool_kind = str(pool.get("pool_kind") or "BASE").upper()
    formula_expr = str(pool.get("formula_expr") or "").strip()

    lines = [
        f"字段名称：{pool_name}",
        f"字段标识：{pool_id}",
        f"所属业务域：{domain_name or str(pool.get('domain_id') or '')}",
        f"所属数据对象：{'、'.join(object_names) if object_names else '未映射'}",
        f"字段角色：{role}",
        f"数据类型：{data_type}",
    ]
    if unit:
        lines.append(f"单位：{unit}")
    if column_comment:
        lines.append(f"字段注释：{column_comment}")
    if pool_desc and pool_desc != column_comment:
        lines.append(f"字段说明：{pool_desc}")
    if synonyms:
        lines.append(f"同义词：{'、'.join(synonyms)}")
    enum_text = _format_enum_values(enum_values)
    if enum_text:
        lines.append(f"典型枚举值：{enum_text}")
    lines.append(
        "字段范围：局部字段 LOCAL_FIELD"
        if scope_type == "LOCAL_FIELD"
        else "字段范围：共享语义字段 SHARED_POOL"
    )
    if pool_kind == "FORMULA" and formula_expr:
        lines.append(f"计算公式：{formula_expr}")
    return "\n".join(lines)


def build_semantic_cards() -> list[dict[str, Any]]:
    """读取全部活跃且非熔断语义字段，拼装结构化富语义卡片。

    返回列表按 ``pool_id`` 排序；每项包含 ES 写入所需的全部元数据与 ``card_text``。
    """
    conn = get_meta_conn()
    try:
        pool_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM meta_field_pool WHERE status = 'ACTIVE' ORDER BY pool_id"
            ).fetchall()
        ]
        object_rows = [
            dict(row)
            for row in conn.execute("SELECT * FROM meta_data_object ORDER BY obj_id").fetchall()
        ]
        mapping_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT mapping_id, pool_id, obj_id, field_name, is_primary "
                "FROM meta_pool_mapping ORDER BY pool_id, is_primary DESC, obj_id"
            ).fetchall()
        ]
        domain_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT domain_id, domain_name FROM meta_domain ORDER BY domain_id"
            ).fetchall()
        ]
    finally:
        conn.close()

    available_ids, _broken = meta_service._evaluate_pool_health(  # noqa: SLF001
        pool_rows, object_rows, mapping_rows
    )
    available_set = set(available_ids)

    objects = {str(row["obj_id"]): row for row in object_rows}
    healthy_object_ids = {
        obj_id
        for obj_id, obj in objects.items()
        if str(obj.get("status") or "ACTIVE").upper() == "ACTIVE"
        and str(obj.get("health_status") or "HEALTHY").upper() != "BROKEN"
    }
    object_names_by_id = {
        obj_id: str(obj.get("obj_name") or obj_id) for obj_id, obj in objects.items()
    }
    domain_names = {
        str(row["domain_id"]): str(row.get("domain_name") or row["domain_id"])
        for row in domain_rows
    }
    mapping_object_ids: dict[str, list[str]] = {}
    for row in mapping_rows:
        pool_id = str(row.get("pool_id") or "")
        obj_id = str(row.get("obj_id") or "")
        if not pool_id or not obj_id:
            continue
        bucket = mapping_object_ids.setdefault(pool_id, [])
        if obj_id not in bucket:
            bucket.append(obj_id)

    cards: list[dict[str, Any]] = []
    for pool in pool_rows:
        pool_id = str(pool["pool_id"])
        scope_type = str(pool.get("scope_type") or "SHARED_POOL").upper()
        owner_object_id = str(pool.get("owner_object_id") or "").strip() or None
        if pool_id not in available_set:
            continue
        if scope_type == "LOCAL_FIELD" and owner_object_id:
            if owner_object_id not in healthy_object_ids:
                continue

        candidate_object_ids: list[str] = []
        if scope_type == "LOCAL_FIELD" and owner_object_id:
            candidate_object_ids.append(owner_object_id)
        for obj_id in mapping_object_ids.get(pool_id, []):
            if obj_id not in candidate_object_ids:
                candidate_object_ids.append(obj_id)
        object_ids = [obj_id for obj_id in candidate_object_ids if obj_id in healthy_object_ids]
        object_names = [object_names_by_id.get(obj_id, obj_id) for obj_id in object_ids]

        domain_id = str(pool.get("domain_id") or "")
        domain_name = domain_names.get(domain_id, domain_id)
        synonyms = _normalize_synonyms(pool.get("synonyms"))
        enum_values = _normalize_enum_values(pool.get("enum_values"))
        role = _infer_field_role(pool)
        card_text = _build_card_text(
            pool=pool,
            domain_name=domain_name,
            object_names=object_names,
            role=role,
            synonyms=synonyms,
            enum_values=enum_values,
        )
        cards.append(
            {
                "pool_id": pool_id,
                "pool_name": str(pool.get("pool_name") or pool_id),
                "pool_desc": str(pool.get("pool_desc") or ""),
                "domain_id": domain_id,
                "domain_name": domain_name,
                "object_ids": object_ids,
                "object_names": object_names,
                "scope_type": scope_type,
                "owner_object_id": owner_object_id,
                "column_comment": str(pool.get("column_comment") or ""),
                "synonyms": synonyms,
                "enum_values": enum_values,
                "data_type": str(pool.get("data_type") or "STRING"),
                "unit": pool.get("unit"),
                "pool_kind": str(pool.get("pool_kind") or "BASE").upper(),
                "is_time_axis": bool(pool.get("is_time_axis")),
                "field_role": role,
                "formula_expr": pool.get("formula_expr"),
                "card_text": card_text,
            }
        )
    return cards


# ---------------------------------------------------------------------------
# Elasticsearch 8.x 混合索引 Mapping 与客户端
# ---------------------------------------------------------------------------


def build_index_mapping(embedding_dim: int = DEFAULT_EMBEDDING_DIM) -> dict[str, Any]:
    """构造 ES 8.x 混合索引 Mapping：BM25 文本字段 + dense_vector cosine。"""
    dims = int(embedding_dim or DEFAULT_EMBEDDING_DIM)
    if dims <= 0:
        raise RagIndexValidationError("embedding_dim 必须为正整数")
    return {
        "dynamic": False,
        "properties": {
            "pool_id": {"type": "keyword"},
            "domain_id": {"type": "keyword"},
            "domain_name": {"type": "keyword"},
            "object_ids": {"type": "keyword"},
            "object_names": {"type": "keyword"},
            "scope_type": {"type": "keyword"},
            "owner_object_id": {"type": "keyword"},
            "pool_kind": {"type": "keyword"},
            "data_type": {"type": "keyword"},
            "field_role": {"type": "keyword"},
            "unit": {"type": "keyword"},
            "is_time_axis": {"type": "boolean"},
            "column_comment": {"type": "text", "analyzer": "standard"},
            "pool_name": {
                "type": "text",
                "analyzer": "standard",
                "search_analyzer": "standard",
                "fields": {
                    "keyword": {"type": "keyword", "ignore_above": 256},
                },
            },
            "synonyms": {
                "type": "text",
                "analyzer": "standard",
                "search_analyzer": "standard",
            },
            "card_text": {
                "type": "text",
                "analyzer": "standard",
                "search_analyzer": "standard",
            },
            "formula_expr": {"type": "text", "analyzer": "standard"},
            "enum_values": {"type": "object", "enabled": False},
            "embedding": {
                "type": "dense_vector",
                "dims": dims,
                "index": True,
                "similarity": "cosine",
            },
        },
    }


build_es_mapping = build_index_mapping


def _create_es_client() -> Elasticsearch:
    settings = get_settings()
    url = (settings.ELASTICSEARCH_URL or "http://127.0.0.1:9200").strip()
    return Elasticsearch(
        hosts=[url],
        request_timeout=30.0,
        max_retries=1,
    )


# ---------------------------------------------------------------------------
# 向量编码（cokeai 优先 + 确定性回退）
# ---------------------------------------------------------------------------


def _deterministic_embedding(text: str, dim: int = DEFAULT_EMBEDDING_DIM) -> list[float]:
    """轻量确定性特征哈希向量（L2 单位化），用于 Task 2 未就绪或离线测试。"""
    dimensions = max(1, int(dim or DEFAULT_EMBEDDING_DIM))
    features: set[str] = set()
    lowered = str(text or "").lower()
    for token in re.findall(r"[a-z0-9]+", lowered):
        features.add(f"w:{token}")
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]", lowered))
    for index, char in enumerate(cjk):
        features.add(f"c:{char}")
        if index + 1 < len(cjk):
            features.add(f"b:{cjk[index:index + 2]}")
        if index + 2 < len(cjk):
            features.add(f"t:{cjk[index:index + 3]}")
    if not features:
        features.add(f"raw:{lowered or 'empty'}")

    vector = [0.0] * dimensions
    for feature in sorted(features):
        digest = hashlib.sha256(feature.encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if (digest[4] & 1) else -1.0
        weight = 1.0 + (digest[5] / 255.0) * 0.5
        vector[bucket] += sign * weight
    if not any(vector):
        digest = hashlib.sha256(lowered.encode("utf-8")).digest()
        vector[int.from_bytes(digest[:4], "big") % dimensions] = 1.0
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


def _call_cokeai_encode(texts: list[str], model_name: str) -> list[list[float]]:
    """调用 cokeai ``POST /internal/v1/rag/encode``。"""
    settings = get_settings()
    base = settings.AI_SERVICE_URL.rstrip("/")
    timeout = httpx.Timeout(min(float(settings.AI_SERVICE_TIMEOUT or 60.0), 60.0), connect=3.0)
    payload = {"texts": texts, "model_name": model_name}
    headers = {"X-Internal-Token": settings.INTERNAL_TOKEN}
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        response = client.post(
            f"{base}/internal/v1/rag/encode",
            json=payload,
            headers=headers,
        )
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise RagIndexError("cokeai 编码响应格式非法")
    vectors = data.get("vectors")
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise RagIndexError("cokeai 编码响应 vectors 数量与入参不一致")
    return vectors


def _normalize_vectors(
    vectors: Any,
    expected_count: int,
    expected_dim: int | None,
) -> list[list[float]]:
    if not isinstance(vectors, (list, tuple)) or len(vectors) != expected_count:
        raise RagIndexError("向量编码返回数量与文本数量不一致")
    normalized: list[list[float]] = []
    dim: int | None = expected_dim
    for raw in vectors:
        if not isinstance(raw, (list, tuple)) or not raw:
            raise RagIndexError("向量编码返回空向量或格式非法")
        vector = [float(value) for value in raw]
        if any(not math.isfinite(value) for value in vector):
            raise RagIndexError("向量包含非法数值（NaN/Inf）")
        if dim is None:
            dim = len(vector)
        if len(vector) != dim:
            raise RagIndexError("向量编码返回维度不一致")
        normalized.append(vector)
    return normalized


def encode_texts(
    texts: list[str],
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    embedding_dim: int | None = None,
) -> list[list[float]]:
    """批量编码文本；优先调用 cokeai，不可用时回退确定性哈希向量。"""
    if not texts:
        return []
    settings = get_settings()
    batch_size = max(1, int(getattr(settings, "RAG_ENCODE_BATCH_SIZE", 64) or 64))
    try:
        vectors: list[list[float]] = []
        for offset in range(0, len(texts), batch_size):
            batch = texts[offset : offset + batch_size]
            vectors.extend(_call_cokeai_encode(batch, model_name))
        return _normalize_vectors(vectors, len(texts), embedding_dim)
    except Exception as exc:  # noqa: BLE001 - Task 2 未就绪/编码服务异常时降级
        if not bool(getattr(settings, "RAG_ENCODE_FALLBACK_ENABLED", True)):
            if isinstance(exc, RagIndexError):
                raise
            raise RagIndexError(f"调用 cokeai 向量编码失败：{exc}") from exc
        logger.warning("cokeai 向量编码不可用，回退确定性哈希向量：%s", exc)
        dim = int(embedding_dim or getattr(settings, "RAG_EMBEDDING_DIM", DEFAULT_EMBEDDING_DIM) or DEFAULT_EMBEDDING_DIM)
        return [_deterministic_embedding(text, dim) for text in texts]


# ---------------------------------------------------------------------------
# 版本查询与生成
# ---------------------------------------------------------------------------


def _generate_version_id(conn: Any) -> str:
    """生成全局递增版本号 ``v{n}_{YYYYMMDD_HHMM}`` 并规避既有冲突。"""
    sequence = 0
    for row in conn.execute("SELECT version_id FROM rag_index_version").fetchall():
        match = re.match(r"^v(\d+)(?:_|$)", str(row.get("version_id") or ""))
        if match:
            sequence = max(sequence, int(match.group(1)))
    timestamp = datetime.now().strftime("%Y%m%d_%H%M")
    while True:
        sequence += 1
        candidate = f"v{sequence}_{timestamp}"
        exists = conn.execute(
            "SELECT 1 FROM rag_index_version WHERE version_id = %s", (candidate,)
        ).fetchone()
        if exists:
            continue
        return candidate


def _get_version_row(version_id: str) -> dict[str, Any] | None:
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM rag_index_version WHERE version_id = %s",
            (str(version_id),),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def get_version(version_id: str) -> dict[str, Any]:
    row = _get_version_row(version_id)
    if row is None:
        raise RagIndexNotFoundError(f"索引版本不存在：{version_id}")
    return _row_to_version(row)


def list_versions() -> list[dict[str, Any]]:
    conn = get_meta_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM rag_index_version ORDER BY created_at DESC, version_id DESC"
        ).fetchall()
        return [_row_to_version(row) for row in rows]
    finally:
        conn.close()


def _update_version_status(version_id: str, status: str, **extra: Any) -> None:
    fields = ["status = %s"]
    params: list[Any] = [status]
    if "embedding_dim" in extra:
        fields.append("embedding_dim = %s")
        params.append(int(extra["embedding_dim"]))
    if "doc_count" in extra:
        fields.append("doc_count = %s")
        params.append(int(extra["doc_count"]))
    params.append(version_id)
    conn = get_meta_conn()
    try:
        conn.execute(
            f"UPDATE rag_index_version SET {', '.join(fields)} WHERE version_id = %s",
            tuple(params),
        )
        conn.commit()
    finally:
        conn.close()


def _delete_es_index_if_exists(client: Elasticsearch, index_name: str) -> bool:
    try:
        exists = bool(client.indices.exists(index=index_name))
    except NotFoundError:
        exists = False
    if not exists:
        return False
    try:
        client.indices.delete(index=index_name)
    except NotFoundError:
        return False
    return True


# ---------------------------------------------------------------------------
# 构建新版本索引
# ---------------------------------------------------------------------------


def build_new_version(
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    bm25_weight: float = 0.4,
    vector_weight: float = 0.6,
    notes: str = "",
    admin_user: Any = None,
    *,
    rrf_k: int = 60,
    version_id: str | None = None,
    embedding_dim: int | None = None,
) -> dict[str, Any]:
    """构建新的 ES 8.x 物理索引版本并写入 ``rag_index_version``。"""
    model_name = str(embedding_model or "").strip()
    if not model_name:
        raise RagIndexValidationError("embedding_model 不能为空")
    try:
        bm25 = float(bm25_weight)
        vector = float(vector_weight)
        resolved_rrf_k = int(rrf_k)
    except (TypeError, ValueError) as exc:
        raise RagIndexValidationError("bm25_weight / vector_weight / rrf_k 必须为数值") from exc
    if bm25 < 0 or vector < 0:
        raise RagIndexValidationError("bm25_weight 与 vector_weight 不能为负数")
    if resolved_rrf_k < 1:
        raise RagIndexValidationError("rrf_k 必须大于等于 1")
    if embedding_dim is not None and int(embedding_dim) <= 0:
        raise RagIndexValidationError("embedding_dim 必须为正整数")

    created_by = _resolve_actor(admin_user)
    conn = get_meta_conn()
    try:
        if version_id:
            normalized_version_id = str(version_id).strip().lower()
            index_name_for_version(normalized_version_id)
            existing = conn.execute(
                "SELECT 1 FROM rag_index_version WHERE version_id = %s",
                (normalized_version_id,),
            ).fetchone()
            if existing:
                raise RagIndexValidationError(f"索引版本已存在：{normalized_version_id}")
            resolved_version_id = normalized_version_id
        else:
            resolved_version_id = _generate_version_id(conn)
        resolved_index_name = index_name_for_version(resolved_version_id)
        resolved_dim = int(embedding_dim) if embedding_dim is not None else DEFAULT_EMBEDDING_DIM
        conn.execute(
            "INSERT INTO rag_index_version "
            "(version_id, es_index_name, embedding_model, embedding_dim, "
            " bm25_weight, vector_weight, rrf_k, doc_count, status, is_active, "
            " is_best, metrics_json, notes, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 'BUILDING', FALSE, FALSE, %s, %s, %s)",
            (
                resolved_version_id,
                resolved_index_name,
                model_name,
                resolved_dim,
                bm25,
                vector,
                resolved_rrf_k,
                Jsonb({}),
                str(notes or ""),
                created_by,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    client: Elasticsearch | None = None
    try:
        cards = build_semantic_cards()
        card_texts = [str(card["card_text"]) for card in cards]
        vectors = encode_texts(
            card_texts,
            model_name=model_name,
            embedding_dim=int(embedding_dim) if embedding_dim is not None else None,
        )
        actual_dim = (
            len(vectors[0])
            if vectors
            else int(embedding_dim or getattr(get_settings(), "RAG_EMBEDDING_DIM", DEFAULT_EMBEDDING_DIM) or DEFAULT_EMBEDDING_DIM)
        )
        if embedding_dim is not None and actual_dim != int(embedding_dim):
            raise RagIndexError(
                f"向量维度不一致：期望 {int(embedding_dim)}，实际 {actual_dim}"
            )

        client = _create_es_client()
        _delete_es_index_if_exists(client, resolved_index_name)
        client.indices.create(
            index=resolved_index_name,
            settings={"number_of_shards": 1, "number_of_replicas": 0},
            mappings=build_index_mapping(actual_dim),
        )
        if cards:
            operations: list[dict[str, Any]] = []
            for card, vector in zip(cards, vectors):
                document = dict(card)
                document["embedding"] = vector
                operations.append(
                    {
                        "index": {
                            "_index": resolved_index_name,
                            "_id": str(card["pool_id"]),
                        }
                    }
                )
                operations.append(document)
            response = client.bulk(operations=operations, refresh=True)
            body = _response_body(response)
            if isinstance(body, Mapping) and body.get("errors"):
                failed_items = [
                    item
                    for item in (body.get("items") or [])
                    if isinstance(item, Mapping)
                    and any(isinstance(value, Mapping) and value.get("error") for value in item.values())
                ]
                raise RagIndexError(
                    f"ES 批量写入存在失败记录（{len(failed_items)} 条）：{failed_items[:2]}"
                )
        else:
            client.indices.refresh(index=resolved_index_name)

        _update_version_status(
            resolved_version_id,
            "READY",
            embedding_dim=actual_dim,
            doc_count=len(cards),
        )
        return get_version(resolved_version_id)
    except Exception as exc:  # noqa: BLE001 - 统一标记 FAILED 并清理半成品
        try:
            _update_version_status(resolved_version_id, "FAILED")
        except Exception:  # noqa: BLE001
            logger.warning("标记索引版本 FAILED 失败：%s", resolved_version_id, exc_info=True)
        if client is not None:
            try:
                _delete_es_index_if_exists(client, resolved_index_name)
            except Exception:  # noqa: BLE001
                logger.warning("清理失败索引残余失败：%s", resolved_index_name, exc_info=True)
        if isinstance(exc, RagIndexError):
            raise
        raise RagIndexError(f"构建索引版本 {resolved_version_id} 失败：{exc}") from exc
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                logger.debug("关闭 ES 客户端失败", exc_info=True)


# ---------------------------------------------------------------------------
# Alias 原子切换与最佳版本留存
# ---------------------------------------------------------------------------


def _get_alias_indices_with_client(client: Elasticsearch, alias: str) -> list[str]:
    try:
        response = client.indices.get_alias(name=alias)
    except NotFoundError:
        return []
    body = _response_body(response)
    if not isinstance(body, Mapping):
        return []
    return sorted(str(name) for name in body.keys())


def get_alias_indices(alias: str | None = None) -> list[str]:
    """查询指定别名当前指向的全部物理索引（不存在时返回空列表）。"""
    resolved_alias = alias or getattr(get_settings(), "RAG_ACTIVE_ALIAS", ACTIVE_ALIAS) or ACTIVE_ALIAS
    client = _create_es_client()
    try:
        return _get_alias_indices_with_client(client, resolved_alias)
    finally:
        client.close()


def get_active_alias_indices() -> list[str]:
    """返回线上活跃别名 ``coke_semantic_active`` 指向的物理索引列表。"""
    return get_alias_indices(ACTIVE_ALIAS)


def activate_version(version_id: str, admin_user: Any = None) -> dict[str, Any]:
    """使用 ES ``_aliases`` 单次原子请求将活跃别名切换至目标版本。"""
    del admin_user  # 预留审计入参，当前版本切换保持签名兼容
    version = get_version(version_id)
    if version["status"] != "READY":
        raise RagIndexValidationError(
            f"仅 READY 状态的索引版本允许激活（当前 {version_id} 为 {version['status']}）"
        )
    target_index = version["es_index_name"]
    alias = getattr(get_settings(), "RAG_ACTIVE_ALIAS", ACTIVE_ALIAS) or ACTIVE_ALIAS

    client = _create_es_client()
    try:
        if not bool(client.indices.exists(index=target_index)):
            raise RagIndexValidationError(f"目标物理索引不存在：{target_index}")
        old_indices = _get_alias_indices_with_client(client, alias)
        actions: list[dict[str, Any]] = []
        for old_index in old_indices:
            if old_index != target_index:
                actions.append(
                    {"remove": {"index": old_index, "alias": alias}}
                )
        if target_index not in old_indices:
            actions.append({"add": {"index": target_index, "alias": alias}})
        if actions:
            client.indices.update_aliases(actions=actions)
    except RagIndexError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RagIndexError(f"切换 ES Alias 失败：{exc}") from exc
    finally:
        client.close()

    conn = get_meta_conn()
    try:
        conn.execute(
            "UPDATE rag_index_version SET is_active = (version_id = %s)",
            (str(version_id),),
        )
        conn.commit()
    finally:
        conn.close()
    return get_version(version_id)


def mark_best_version(version_id: str, admin_user: Any = None) -> dict[str, Any]:
    """标记历史最佳索引版本（清除旧 is_best 标记）。"""
    del admin_user
    version = get_version(version_id)
    if version["status"] != "READY":
        raise RagIndexValidationError(
            f"仅 READY 状态的索引版本允许标记为最佳（当前 {version_id} 为 {version['status']}）"
        )
    conn = get_meta_conn()
    try:
        conn.execute("UPDATE rag_index_version SET is_best = FALSE WHERE is_best = TRUE")
        conn.execute(
            "UPDATE rag_index_version SET is_best = TRUE WHERE version_id = %s",
            (str(version_id),),
        )
        conn.commit()
    finally:
        conn.close()
    return get_version(version_id)


# ---------------------------------------------------------------------------
# 安全删除历史版本
# ---------------------------------------------------------------------------


def delete_version(version_id: str, admin_user: Any = None) -> dict[str, Any]:
    """删除历史废弃版本并同步清理 ES 物理索引；禁止删除当前 is_active 版本。"""
    del admin_user
    version = get_version(version_id)
    if bool(version["is_active"]):
        raise RagIndexValidationError(
            f"禁止删除当前 is_active 的线上版本：{version_id}，请先切换至其他版本"
        )
    alias = getattr(get_settings(), "RAG_ACTIVE_ALIAS", ACTIVE_ALIAS) or ACTIVE_ALIAS
    index_name = version["es_index_name"]

    client = _create_es_client()
    try:
        alias_indices = _get_alias_indices_with_client(client, alias)
        if index_name in alias_indices:
            raise RagIndexValidationError(
                f"禁止删除仍被活跃别名 {alias} 指向的版本：{version_id}"
            )
        _delete_es_index_if_exists(client, index_name)
    except RagIndexError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RagIndexError(f"清理 ES 物理索引失败：{exc}") from exc
    finally:
        client.close()

    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT is_active FROM rag_index_version WHERE version_id = %s",
            (str(version_id),),
        ).fetchone()
        if row is None:
            raise RagIndexNotFoundError(f"索引版本不存在：{version_id}")
        if bool(row.get("is_active")):
            raise RagIndexValidationError(
                f"禁止删除当前 is_active 的线上版本：{version_id}"
            )
        conn.execute(
            "DELETE FROM rag_index_version WHERE version_id = %s",
            (str(version_id),),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "success": True,
        "version_id": str(version_id),
        "message": f"索引版本 {version_id} 已删除",
    }


__all__ = [
    "ACTIVE_ALIAS",
    "INDEX_PREFIX",
    "RagIndexError",
    "RagIndexNotFoundError",
    "RagIndexValidationError",
    "build_semantic_cards",
    "build_index_mapping",
    "build_es_mapping",
    "index_name_for_version",
    "build_index_name",
    "encode_texts",
    "get_version",
    "list_versions",
    "build_new_version",
    "activate_version",
    "mark_best_version",
    "delete_version",
    "get_alias_indices",
    "get_active_alias_indices",
]
