"""Phase 3B-1 治理 API 路由：五级血缘图谱、巡检引擎与告警通道。

所有 ``/api/v1/governance/*`` 接口强制仅 ``ADMIN`` 角色可访问。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.models.governance import (
    AlertChannelCreate,
    AlertChannelOut,
    AlertChannelTestResponse,
    AlertChannelUpdate,
    ImpactAssessmentRequest,
    ImpactAssessmentResponse,
    InspectionRunListResponse,
    InspectionRunOut,
    InspectionRunRequest,
    InspectionSummaryResponse,
    LineageGraphResponse,
    LineageRebuildResponse,
)
from app.models.meta import DeleteResponse
from app.security.auth import AuthUser, get_current_user, require_roles
from app.services import inspection_service, lineage_service
from app.services.inspection_service import (
    InspectionNotFoundError,
    InspectionValidationError,
)
from app.services.lineage_service import (
    LineageNotFoundError,
    LineageValidationError,
)

router = APIRouter(
    prefix="/api/v1/governance",
    tags=["governance"],
    dependencies=[Depends(require_roles(["ADMIN"]))],
)


# ---------------------------------------------------------------------------
# 五级全链路血缘与变更影响评估
# ---------------------------------------------------------------------------


@router.get("/lineage/graph", response_model=LineageGraphResponse)
def get_lineage_graph(
    domain_id: str | None = Query(default=None),
    datasource_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """获取五级全链路血缘节点与边（支持按业务域 / 数据源过滤）。"""
    return lineage_service.get_lineage_graph(
        domain_id=domain_id, datasource_id=datasource_id
    )


@router.post("/lineage/rebuild", response_model=LineageRebuildResponse)
def rebuild_lineage() -> dict[str, Any]:
    """强制重建全量血缘图谱。"""
    try:
        return lineage_service.rebuild_lineage()
    except LineageValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/lineage/impact", response_model=ImpactAssessmentResponse)
def assess_lineage_impact(payload: ImpactAssessmentRequest) -> dict[str, Any]:
    """变更前置影响评估：支持物理表（可精确到列）/ 数据对象 / 语义字段起点。"""
    try:
        return lineage_service.assess_impact(
            payload.node_type, payload.node_id, payload.column_name
        )
    except LineageValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LineageNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 三方言自动巡检
# ---------------------------------------------------------------------------


@router.post("/inspection/run", response_model=InspectionRunOut)
async def run_inspection_endpoint(
    payload: InspectionRunRequest | None = None,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    """手动触发全量或单对象 / 单数据源只读巡检。"""
    body = payload or InspectionRunRequest()
    try:
        return await inspection_service.run_inspection(
            object_id=body.object_id,
            datasource_id=body.datasource_id,
            trigger_type="MANUAL",
            triggered_by=current_user.user_id,
        )
    except InspectionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except InspectionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/inspection/summary", response_model=InspectionSummaryResponse)
def get_inspection_summary() -> dict[str, Any]:
    """按 postgres / mysql / clickhouse 统计健康概览与对象状态列表。"""
    return inspection_service.get_inspection_summary()


@router.get("/inspection/runs", response_model=InspectionRunListResponse)
def list_inspection_runs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    object_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """分页查询历史巡检批次与明细。"""
    return inspection_service.list_inspection_runs(
        page=page, page_size=page_size, object_id=object_id
    )


@router.get("/inspection/runs/{run_id}", response_model=InspectionRunOut)
def get_inspection_run(run_id: str) -> dict[str, Any]:
    """查询单个巡检批次与明细。"""
    try:
        return inspection_service.get_inspection_run(run_id)
    except InspectionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 治理告警通道（URL / 密钥 Fernet 加密落库，GET 恒掩码）
# ---------------------------------------------------------------------------


@router.get("/alert-channels", response_model=list[AlertChannelOut])
def list_alert_channels() -> list[dict[str, Any]]:
    return inspection_service.list_alert_channels()


@router.post("/alert-channels", response_model=AlertChannelOut)
def create_alert_channel(payload: AlertChannelCreate) -> dict[str, Any]:
    try:
        return inspection_service.create_alert_channel(payload)
    except InspectionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/alert-channels/{channel_id}", response_model=AlertChannelOut)
def get_alert_channel(channel_id: str) -> dict[str, Any]:
    try:
        return inspection_service.get_alert_channel(channel_id)
    except InspectionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put("/alert-channels/{channel_id}", response_model=AlertChannelOut)
def update_alert_channel(
    channel_id: str, payload: AlertChannelUpdate
) -> dict[str, Any]:
    try:
        return inspection_service.update_alert_channel(channel_id, payload)
    except InspectionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except InspectionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/alert-channels/{channel_id}", response_model=DeleteResponse)
def delete_alert_channel(channel_id: str) -> DeleteResponse:
    try:
        inspection_service.delete_alert_channel(channel_id)
    except InspectionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return DeleteResponse(success=True, message=f"告警通道 {channel_id} 已删除")


@router.post(
    "/alert-channels/{channel_id}/test", response_model=AlertChannelTestResponse
)
async def test_alert_channel(channel_id: str) -> dict[str, Any]:
    try:
        return await inspection_service.test_alert_channel(channel_id)
    except InspectionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except InspectionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
