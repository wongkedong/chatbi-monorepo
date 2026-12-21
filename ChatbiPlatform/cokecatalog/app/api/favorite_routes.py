"""常用问数收藏 API：POST/GET/DELETE /api/v1/favorites。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.security.auth import AuthUser, get_current_user
from app.services import favorite_service
from app.services.favorite_service import (
    FavoriteNotFoundError,
    FavoriteOwnershipError,
    FavoriteValidationError,
)

router = APIRouter(prefix="/api/v1/favorites", tags=["favorites"])


class FavoriteCreateRequest(BaseModel):
    fav_name: str = Field(min_length=1)
    question: str = Field(min_length=1)
    dsl_json: dict[str, Any] = Field(default_factory=dict)
    chart_spec_json: dict[str, Any] | None = None


def _call(func: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return func(*args, **kwargs)
    except FavoriteNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FavoriteOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FavoriteValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("")
def create_favorite(
    payload: FavoriteCreateRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    return _call(
        favorite_service.create_favorite,
        current_user,
        fav_name=payload.fav_name,
        question=payload.question,
        dsl_json=payload.dsl_json,
        chart_spec_json=payload.chart_spec_json,
    )


@router.get("")
def list_favorites(
    current_user: AuthUser = Depends(get_current_user),
) -> list[dict[str, Any]]:
    return _call(favorite_service.list_favorites, current_user)


@router.delete("/{fav_id}")
def delete_favorite(
    fav_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    return _call(favorite_service.delete_favorite, fav_id, current_user)
