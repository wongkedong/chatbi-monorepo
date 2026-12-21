"""CokeCatalog 独立 FastAPI 入口。

严格边界：纯确定性后端（元数据、RLS 编译、PostgreSQL SQL 引擎、SSE 编排、审计），
不挂载或渲染任何前端 HTML 文件；语义能力全部通过内部 HTTP 调用 cokeai。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import Response

from app.api.auth_routes import router as auth_router
from app.api.asset_routes import router as asset_router
from app.api.favorite_routes import router as favorite_router
from app.api.governance_routes import router as governance_router
from app.api.im_routes import router as im_router
from app.api.internal_routes import router as internal_router
from app.api.mapping_routes import router as mapping_router
from app.api.meta_routes import router as meta_router
from app.api.modelops_routes import router as modelops_router
from app.api.query_routes import router as query_router
from app.api.rag_routes import router as rag_router
from app.api.session_routes import router as session_router
from app.api.snapshot_routes import router as snapshot_router
from app.api.subscription_routes import router as subscription_router
from app.db.database import close_pools
from app.db.ds_manager import close_all_pools
from app.observability import render_metrics
from app.services import inspection_service, subscription_service


@asynccontextmanager
async def lifespan(_: FastAPI):
    """应用生命周期：启动订阅扫描与每日巡检调度；关闭时停调度器并释放连接池。"""
    subscription_service.start_scheduler()
    inspection_service.start_scheduler()
    inspection_service.sync_health_metrics()
    try:
        yield
    finally:
        inspection_service.stop_scheduler()
        subscription_service.stop_scheduler()
        close_pools()
        close_all_pools()


app = FastAPI(
    title="ChatBI Core Service",
    description="确定性核心后端：元数据管理、RLS 强注入 SQL 引擎、双服务编排与 SSE 流式问数",
    version="1.5.0",
    lifespan=lifespan,
)
app.include_router(auth_router)
app.include_router(query_router)
app.include_router(session_router)
app.include_router(meta_router)
app.include_router(internal_router)
app.include_router(favorite_router)
app.include_router(snapshot_router)
app.include_router(subscription_router)
app.include_router(im_router)
app.include_router(governance_router)
app.include_router(modelops_router)
app.include_router(rag_router)
app.include_router(asset_router)
app.include_router(mapping_router)


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok", "service": "cokecatalog"}


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    """Prometheus 指标端点（无需业务鉴权，供内网采集器抓取）。"""
    payload, content_type = render_metrics()
    return Response(content=payload, media_type=content_type)
