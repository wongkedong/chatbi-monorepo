"""Phase 7A 数据映射管理 API：物理映射反查总览（仅 ADMIN 可访问）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.models.assets import MappingOverviewOut
from app.security.auth import require_roles
from app.services import entity_service

router = APIRouter(
    prefix="/api/v1/mapping",
    tags=["mapping"],
    dependencies=[Depends(require_roles(["ADMIN"]))],
)


@router.get("/overview", response_model=MappingOverviewOut)
def get_mapping_overview(
    datasource_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """按数据源 → 物理数据对象维度反查实体绑定、语义字段、字典与孤立表预警。"""
    try:
        return entity_service.get_mapping_overview(datasource_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
