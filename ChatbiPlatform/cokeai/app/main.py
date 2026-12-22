"""ChatBI AI Service 独立 FastAPI 入口（语义字段召回、DSL 解析、流式 NLG）。

严格边界：本服务不引入任何数据库驱动，也不持有数据库连接串；
语义字段快照只通过 cokecatalog 内部 HTTP 接口同步。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import Response

from app.api.internal_routes import router as internal_router
from app.config import get_settings
from app.observability import render_metrics
from app.services import entity_service, recall_service
from app.services.core_client import (
    CoreServiceClientError,
    fetch_meta_snapshot,
    fetch_pools_snapshot,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时若配置了 CORE_SERVICE_URL，尝试异步拉取全量元数据快照（失败不阻塞启动）。"""
    settings = get_settings()
    if settings.CORE_SERVICE_URL:
        try:
            snapshot = await fetch_meta_snapshot(settings)
            recall_service.reload_snapshot(
                domains=snapshot["domains"],
                pools=snapshot["pools"],
                broken_pools=snapshot.get("broken_pools") or [],
                few_shots=snapshot["few_shots"],
                entities=snapshot["entities"],
                relations=snapshot.get("relations") or [],
                objects=snapshot.get("objects") or [],
                active_es_alias=snapshot.get("active_es_alias"),
                rag_config=snapshot.get("rag_config") or {},
                dictionaries=snapshot.get("dictionaries") or [],
                master_value_sources=snapshot.get("master_value_sources") or [],
                master_aliases=snapshot.get("master_aliases") or [],
                entity_relations=snapshot.get("entity_relations") or [],
                field_groups=snapshot.get("field_groups") or [],
                business_rules=snapshot.get("business_rules") or [],
            )
            if snapshot.get("model_routes"):
                from app.services import model_router

                model_router.reload_routes(snapshot["model_routes"])
            if snapshot["entities"]:
                try:
                    await entity_service.sync_entities(snapshot["entities"], settings)
                except Exception:  # noqa: BLE001 - ES 同步失败不阻塞启动
                    logger.warning("启动期实体索引同步失败", exc_info=True)
        except CoreServiceClientError:
            try:
                pools = await fetch_pools_snapshot(settings)
                recall_service.reload(pools)
            except Exception:  # noqa: BLE001 - 启动期快照同步失败不阻塞服务启动
                pass
        except Exception:  # noqa: BLE001
            pass
    yield


app = FastAPI(
    title="ChatBI AI Service",
    description="语义字段内存召回、受控 QueryDSL 语义解析与流式 NLG 解读（零数据库直连）",
    version="1.5.0",
    lifespan=lifespan,
)
app.include_router(internal_router)


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "cokeai"}


@app.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Prometheus 指标端点（内网采集器抓取，无数据库/Redis 依赖）。"""
    payload, content_type = render_metrics()
    return Response(content=payload, media_type=content_type)
