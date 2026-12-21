"""定时推数订阅 API：CRUD、启停、立即执行与运行日志。"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.security.auth import AuthUser, get_current_user
from app.services import subscription_service
from app.services.subscription_service import (
    SubscriptionNotFoundError,
    SubscriptionOwnershipError,
    SubscriptionValidationError,
)

router = APIRouter(prefix="/api/v1/subscriptions", tags=["subscriptions"])


class SubscriptionCreateRequest(BaseModel):
    sub_name: str = Field(min_length=1)
    question: str = Field(min_length=1)
    dsl_json: dict[str, Any] | None = None
    cron_expr: str = Field(min_length=1)
    channel_type: str = "mock_webhook"
    webhook_url: str | None = None
    sign_secret: str | None = None
    is_enabled: bool = True


class SubscriptionUpdateRequest(BaseModel):
    sub_name: str | None = None
    question: str | None = None
    dsl_json: dict[str, Any] | None = None
    cron_expr: str | None = None
    channel_type: str | None = None
    webhook_url: str | None = None
    sign_secret: str | None = None
    is_enabled: bool | None = None


class ToggleRequest(BaseModel):
    is_enabled: bool | None = None


def _call(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return func(*args, **kwargs)
    except SubscriptionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SubscriptionOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SubscriptionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("")
def create_subscription(
    payload: SubscriptionCreateRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    return _call(
        subscription_service.create_subscription,
        current_user,
        payload=payload.model_dump(exclude_none=False),
    )


@router.get("")
def list_subscriptions(
    current_user: AuthUser = Depends(get_current_user),
) -> list[dict[str, Any]]:
    return _call(subscription_service.list_subscriptions, current_user)


@router.get("/{sub_id}")
def get_subscription(
    sub_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    return _call(subscription_service.get_subscription, sub_id, current_user)


@router.put("/{sub_id}")
def update_subscription(
    sub_id: str,
    payload: SubscriptionUpdateRequest,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    return _call(
        subscription_service.update_subscription,
        sub_id,
        current_user,
        payload=payload.model_dump(exclude_unset=True),
    )


@router.delete("/{sub_id}")
def delete_subscription(
    sub_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    return _call(subscription_service.delete_subscription, sub_id, current_user)


@router.post("/{sub_id}/toggle")
def toggle_subscription(
    sub_id: str,
    payload: ToggleRequest | None = Body(default=None),
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    requested = payload.is_enabled if payload is not None else None
    return _call(
        subscription_service.toggle_subscription,
        sub_id,
        current_user,
        requested,
    )


@router.post("/{sub_id}/run-now")
async def run_subscription_now(
    sub_id: str,
    current_user: AuthUser = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        return await subscription_service.run_subscription_now(sub_id, current_user)
    except SubscriptionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SubscriptionOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SubscriptionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{sub_id}/logs")
def list_subscription_logs(
    sub_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    current_user: AuthUser = Depends(get_current_user),
) -> list[dict[str, Any]]:
    return _call(
        subscription_service.list_subscription_logs, sub_id, current_user, limit
    )
