"""cokecatalog 内部接口：语义字段快照同步（X-Internal-Token 鉴权）。"""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException

from app.config import get_settings
from app.services import meta_service

router = APIRouter(prefix="/internal/v1", tags=["internal"])


def verify_internal_token(
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
) -> None:
    """校验内网调用令牌。"""
    settings = get_settings()
    provided = (x_internal_token or "").encode("utf-8")
    expected = settings.INTERNAL_TOKEN.encode("utf-8")
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="无效或缺失的 X-Internal-Token")


@router.get(
    "/meta/pools/snapshot",
    dependencies=[Depends(verify_internal_token)],
)
def get_pools_snapshot() -> list[dict[str, Any]]:
    """返回所有 ACTIVE 语义字段精简列表，供 cokeai 内存索引热同步（旧契约兼容）。"""
    return meta_service.get_active_pools_snapshot()


@router.get(
    "/meta/snapshot",
    dependencies=[Depends(verify_internal_token)],
)
def get_meta_snapshot() -> dict[str, Any]:
    """全量元数据快照：domains + pools + few_shots + entities（经 wh_readonly 提取）。"""
    return meta_service.get_full_snapshot()
