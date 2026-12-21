"""统一 IM 机器人网关 API：签名回调、绑定管理（ADMIN）与 Mock Sink 接收槽。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.config import get_settings
from app.security.auth import AuthUser, require_admin, resolve_auth_user
from app.services import im_adapter, query_orchestrator

router = APIRouter(prefix="/api/v1/im", tags=["im"])


class BindingCreateRequest(BaseModel):
    channel_type: str = Field(default="mock_webhook", min_length=1)
    im_open_id: str = Field(min_length=1)
    platform_user_id: str = Field(min_length=1)
    status: str = "ACTIVE"


def _require_mock_sink() -> None:
    if not im_adapter.mock_sink_enabled():
        raise HTTPException(status_code=404, detail="Mock Sink 未开启（IM_MOCK_ENABLED=false）")


# ---------------------------------------------------------------------------
# 绑定管理（仅 ADMIN）
# ---------------------------------------------------------------------------


@router.get("/bindings")
def list_bindings(
    channel_type: str | None = Query(default=None),
    current_user: AuthUser = Depends(require_admin),
) -> list[dict[str, Any]]:
    return im_adapter.list_im_bindings(channel_type)


@router.post("/bindings")
def create_or_update_binding(
    payload: BindingCreateRequest,
    current_user: AuthUser = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return im_adapter.upsert_im_binding(
            channel_type=payload.channel_type,
            im_open_id=payload.im_open_id,
            platform_user_id=payload.platform_user_id,
            status=payload.status,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/bindings")
def delete_binding_by_keys(
    channel_type: str | None = Query(default=None),
    im_open_id: str | None = Query(default=None),
    current_user: AuthUser = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return im_adapter.delete_im_binding(
            channel_type=channel_type, im_open_id=im_open_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/bindings/{binding_id}")
def delete_binding_by_id(
    binding_id: int,
    current_user: AuthUser = Depends(require_admin),
) -> dict[str, Any]:
    return im_adapter.delete_im_binding(binding_id=binding_id)


# ---------------------------------------------------------------------------
# Mock Sink 接收槽（受 IM_MOCK_ENABLED 开关控制）
# ---------------------------------------------------------------------------


@router.post("/mock-sink")
async def post_mock_sink(request: Request) -> dict[str, Any]:
    _require_mock_sink()
    raw_body = await request.body()
    payload: Any
    if raw_body:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:  # noqa: BLE001
            payload = raw_body.decode("utf-8", errors="replace")
    else:
        payload = {}
    stored = im_adapter.record_mock_sink_message(payload, channel="mock_webhook")
    return {"success": True, "id": stored["id"], "message": stored}


@router.get("/mock-sink/messages")
def get_mock_sink_messages() -> list[dict[str, Any]]:
    _require_mock_sink()
    return im_adapter.get_mock_sink_messages()


@router.delete("/mock-sink/messages")
def delete_mock_sink_messages() -> dict[str, Any]:
    _require_mock_sink()
    deleted = im_adapter.clear_mock_sink_messages()
    return {"success": True, "deleted": deleted}


# ---------------------------------------------------------------------------
# IM 回调问数
# ---------------------------------------------------------------------------


def _extract_signature(request: Request) -> tuple[str | None, str | None]:
    headers = {key.lower(): value for key, value in request.headers.items()}
    signature = (
        headers.get("x-im-signature")
        or headers.get("x-signature")
        or headers.get("x-callback-signature")
        or headers.get("x-hub-signature-256")
        or headers.get("sign")
    )
    if not signature:
        signature = request.query_params.get("sign") or request.query_params.get("signature")
    timestamp = (
        headers.get("x-im-timestamp")
        or headers.get("x-timestamp")
        or headers.get("timestamp")
    )
    if not timestamp:
        timestamp = request.query_params.get("timestamp")
    return signature, timestamp


@router.post("/callback/{channel}")
async def im_callback(channel: str, request: Request) -> dict[str, Any]:
    """IM 机器人回调：验签 -> 绑定映射 -> RLS/脱敏问数 -> 快照 -> 渠道卡片 JSON。"""
    raw_body = await request.body()
    signature, timestamp = _extract_signature(request)
    secret = str(getattr(get_settings(), "IM_CALLBACK_SECRET", "") or "")
    if not im_adapter.verify_callback_signature(
        raw_body, signature, secret, timestamp=timestamp
    ):
        raise HTTPException(status_code=401, detail="非法或缺失的 IM 回调签名")

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="回调请求体不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="回调请求体必须为 JSON 对象")

    channel_type = str(channel or "mock_webhook").strip().lower()
    im_open_id = str(
        payload.get("im_open_id")
        or payload.get("open_id")
        or payload.get("from_user")
        or payload.get("user_id")
        or ""
    ).strip()
    question = str(
        payload.get("question")
        or payload.get("text")
        or payload.get("content")
        or payload.get("query")
        or ""
    ).strip()
    if not im_open_id:
        raise HTTPException(status_code=400, detail="回调缺少 im_open_id")
    if not question:
        raise HTTPException(status_code=400, detail="回调缺少 question")

    binding = im_adapter.find_active_im_binding(channel_type, im_open_id)
    if binding is None:
        guide_message = (
            "该 IM 账号尚未绑定平台用户，请联系管理员在「IM 绑定管理」中完成绑定后再提问。"
        )
        return {
            "success": False,
            "bound": False,
            "channel": channel_type,
            "im_open_id": im_open_id,
            "message": guide_message,
            "reply": guide_message,
            "guide": {
                "action": "BIND_REQUIRED",
                "endpoint": "/api/v1/im/bindings",
                "message": guide_message,
            },
            "card": {
                "title": "账号未绑定",
                "content": guide_message,
                "snapshot_url": None,
            },
        }

    user_id = binding["platform_user_id"]
    try:
        auth_user = resolve_auth_user(user_id)
    except Exception:  # noqa: BLE001
        guide_message = "该 IM 绑定关联的平台用户不存在，请联系管理员修正绑定关系。"
        return {
            "success": False,
            "bound": False,
            "channel": channel_type,
            "im_open_id": im_open_id,
            "platform_user_id": user_id,
            "message": guide_message,
            "reply": guide_message,
            "card": {"title": "绑定异常", "content": guide_message},
        }

    response = await query_orchestrator.ask(question, auth_user)
    if response.status != "SUCCESS":
        message = (
            response.clarification_msg
            or response.error
            or response.summary
            or "问数未成功，请补充更明确的指标、对象或时间范围。"
        )
        card_data = im_adapter.build_card_data(
            title="ChatBI 智能问数",
            caliber_card=response.caliber_card or {},
            columns=[],
            rows=[],
            summary=message,
            snapshot_id=response.snapshot_id,
            question=question,
        )
        card_payload = im_adapter.build_card_payload(channel_type, card_data)
        return {
            "success": True,
            "bound": True,
            "channel": channel_type,
            "im_open_id": im_open_id,
            "platform_user_id": user_id,
            "status": response.status,
            "message": message,
            "reply": card_data["markdown"],
            "markdown": card_data["markdown"],
            "card": card_payload,
            "payload": card_payload,
            "snapshot_id": response.snapshot_id,
            "snapshot_url": card_data["snapshot_url"],
            "rows_preview": [],
        }

    title = question[:40] if question else "ChatBI 智能问数"
    card_data = im_adapter.build_card_data(
        title=title,
        caliber_card=response.caliber_card,
        columns=response.columns,
        rows=response.rows,
        summary=response.summary,
        snapshot_id=response.snapshot_id,
        question=question,
    )
    card_payload = im_adapter.build_card_payload(channel_type, card_data)
    return {
        "success": True,
        "bound": True,
        "channel": channel_type,
        "im_open_id": im_open_id,
        "platform_user_id": user_id,
        "trace_id": response.trace_id,
        "snapshot_id": response.snapshot_id,
        "snapshot_url": card_data["snapshot_url"],
        "title": card_data["title"],
        "caliber_summary": card_data["caliber_summary"],
        "columns": response.columns,
        "rows_preview": card_data["rows_preview"],
        "summary": response.summary,
        "masked_columns": response.masked_columns,
        "chart_spec": response.chart_spec,
        "analysis_mode": response.analysis_mode,
        "sandbox_code": response.sandbox_code,
        "card": card_payload,
        "payload": card_payload,
        "reply": card_data["markdown"],
        "markdown": card_data["markdown"],
    }
