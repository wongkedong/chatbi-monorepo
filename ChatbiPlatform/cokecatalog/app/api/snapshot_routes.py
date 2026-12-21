"""结果快照读取 API：GET /api/v1/snapshots/{snapshot_id}。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from app.security.auth import AuthUser, get_current_user
from app.services import snapshot_service
from app.services.snapshot_service import (
    SnapshotNotFoundError,
    SnapshotOwnershipError,
)

router = APIRouter(prefix="/api/v1/snapshots", tags=["snapshots"])


@router.get("")
def list_snapshots(
    current_user: AuthUser = Depends(get_current_user),
) -> list[dict[str, Any]]:
    return snapshot_service.list_snapshots(current_user)


@router.get("/{snapshot_id}")
def get_snapshot(
    snapshot_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        return snapshot_service.get_snapshot(snapshot_id, current_user)
    except SnapshotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SnapshotOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
