"""统一企业 IM 适配器：企微/钉钉/飞书/MockWebhook 推卡格式、回调签名与 Mock Sink。"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl

import httpx

from app.config import get_settings

MOCK_SINK_LOCK = threading.RLock()
_MOCK_SINK_MESSAGES: list[dict[str, Any]] = []


def mock_sink_enabled() -> bool:
    return bool(getattr(get_settings(), "IM_MOCK_ENABLED", True))


def _public_web_url() -> str:
    return str(getattr(get_settings(), "PUBLIC_WEB_URL", "http://localhost:8080") or "").rstrip("/")


def snapshot_deep_link(snapshot_id: str | None) -> str:
    if not snapshot_id:
        return _public_web_url()
    return f"{_public_web_url()}/#/snapshots/{snapshot_id}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_cell(value: Any) -> str:
    if value is None:
        return "-"
    text = str(value).replace("\n", " ").replace("|", "\\|")
    return text[:80]


def build_markdown_preview(
    columns: list[str],
    rows: list[dict[str, Any]],
    *,
    max_rows: int = 5,
) -> str:
    preview_rows = [row for row in rows[:max_rows] if isinstance(row, dict)]
    if not columns:
        if preview_rows:
            columns = list(preview_rows[0].keys())
        else:
            return "暂无数据预览"
    lines = [
        "| " + " | ".join(str(col) for col in columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    if not preview_rows:
        lines.append("| " + " | ".join("-" for _ in columns) + " |")
    else:
        for row in preview_rows:
            lines.append(
                "| " + " | ".join(_format_cell(row.get(col)) for col in columns) + " |"
            )
    return "\n".join(lines)


def build_card_data(
    *,
    title: str,
    caliber_card: dict[str, Any] | None,
    columns: list[str] | None,
    rows: list[dict[str, Any]] | None,
    summary: str,
    snapshot_id: str | None,
    question: str | None = None,
) -> dict[str, Any]:
    """构造统一卡片数据：标题、白盒口径摘要、Top5 预览、解读与快照深链接。"""
    card = caliber_card or {}
    effective_date = str(card.get("effective_date") or "未限定")
    datasource = str(
        card.get("datasource_name")
        or card.get("datasource_id")
        or "、".join(card.get("sources") or [])
        or "未指定数据源"
    )
    rls_scope = str(card.get("rls_scope") or "ALL")
    caliber_summary = {
        "effective_date": effective_date,
        "datasource": datasource,
        "rls_scope": rls_scope,
        "text": f"数据截止日：{effective_date} ｜ 数据源：{datasource} ｜ RLS 范围：{rls_scope}",
    }
    column_list = [str(col) for col in (columns or [])]
    row_list = [dict(row) for row in (rows or []) if isinstance(row, dict)]
    snapshot_url = snapshot_deep_link(snapshot_id)
    preview_columns = column_list
    if not preview_columns and row_list:
        preview_columns = [str(key) for key in row_list[0].keys()]
    preview_table = build_markdown_preview(preview_columns, row_list, max_rows=5)
    card_title = str(title or question or "ChatBI 智能问数").strip() or "ChatBI 智能问数"
    markdown = (
        f"### {card_title}\n"
        f"**白盒口径摘要**：{caliber_summary['text']}\n\n"
        f"**Top 5 数据预览**\n{preview_table}\n\n"
        f"**核心解读**\n{str(summary or '暂无解读')}\n\n"
        f"[查看完整快照]({snapshot_url})"
    )
    return {
        "title": card_title,
        "question": question or card_title,
        "caliber_summary": caliber_summary,
        "columns": column_list,
        "rows_preview": row_list[:5],
        "summary": str(summary or ""),
        "snapshot_id": str(snapshot_id) if snapshot_id else None,
        "snapshot_url": snapshot_url,
        "markdown": markdown,
    }


def build_mock_webhook_payload(card_data: dict[str, Any]) -> dict[str, Any]:
    return {
        "channel": "mock_webhook",
        "msgtype": "interactive",
        "title": card_data["title"],
        "caliber_summary": card_data["caliber_summary"],
        "columns": card_data["columns"],
        "rows_preview": card_data["rows_preview"],
        "summary": card_data["summary"],
        "snapshot_id": card_data.get("snapshot_id"),
        "snapshot_url": card_data["snapshot_url"],
        "markdown": card_data["markdown"],
        "card": {
            "title": card_data["title"],
            "caliber_summary": card_data["caliber_summary"],
            "columns": card_data["columns"],
            "rows_preview": card_data["rows_preview"],
            "summary": card_data["summary"],
            "snapshot_id": card_data.get("snapshot_id"),
            "snapshot_url": card_data["snapshot_url"],
            "markdown": card_data["markdown"],
        },
    }


def build_wecom_payload(card_data: dict[str, Any]) -> dict[str, Any]:
    return {
        "channel": "wecom",
        "msgtype": "markdown",
        "markdown": {"content": card_data["markdown"]},
        "snapshot_id": card_data.get("snapshot_id"),
        "snapshot_url": card_data["snapshot_url"],
        "title": card_data["title"],
    }


def build_dingtalk_signature(sign_secret: str, timestamp_ms: int | None = None) -> tuple[str, str]:
    timestamp = str(timestamp_ms if timestamp_ms is not None else int(round(time.time() * 1000)))
    string_to_sign = f"{timestamp}\n{sign_secret}"
    sign = hmac.new(
        sign_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return timestamp, sign


def sign_dingtalk_url(webhook_url: str, sign_secret: str, timestamp_ms: int | None = None) -> str:
    timestamp, sign = build_dingtalk_signature(sign_secret, timestamp_ms)
    parsed = urlparse(webhook_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({"timestamp": timestamp, "sign": sign})
    return urlunparse(parsed._replace(query=urlencode(query)))


def build_dingtalk_payload(
    card_data: dict[str, Any],
    *,
    sign_secret: str | None = None,
    timestamp_ms: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "channel": "dingtalk",
        "msgtype": "actionCard",
        "actionCard": {
            "title": card_data["title"],
            "text": card_data["markdown"],
            "singleTitle": "查看完整快照",
            "singleURL": card_data["snapshot_url"],
        },
        "snapshot_id": card_data.get("snapshot_id"),
        "snapshot_url": card_data["snapshot_url"],
        "title": card_data["title"],
    }
    if sign_secret:
        timestamp, sign = build_dingtalk_signature(sign_secret, timestamp_ms)
        payload["timestamp"] = timestamp
        payload["sign"] = sign
    return payload


def build_feishu_payload(card_data: dict[str, Any]) -> dict[str, Any]:
    return {
        "channel": "feishu",
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": card_data["title"]}
            },
            "elements": [
                {"tag": "markdown", "content": card_data["markdown"]},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "查看完整快照"},
                            "type": "primary",
                            "url": card_data["snapshot_url"],
                        }
                    ],
                },
            ],
        },
        "snapshot_id": card_data.get("snapshot_id"),
        "snapshot_url": card_data["snapshot_url"],
        "title": card_data["title"],
    }


def build_card_payload(
    channel_type: str,
    card_data: dict[str, Any],
    *,
    sign_secret: str | None = None,
) -> dict[str, Any]:
    channel = str(channel_type or "mock_webhook").strip().lower()
    if channel == "wecom":
        return build_wecom_payload(card_data)
    if channel == "dingtalk":
        return build_dingtalk_payload(card_data, sign_secret=sign_secret)
    if channel == "feishu":
        return build_feishu_payload(card_data)
    if channel in ("mock_webhook", "mock", "mock_webhook_channel"):
        return build_mock_webhook_payload(card_data)
    raise ValueError(f"不支持的 IM 渠道：{channel_type}")


# ---------------------------------------------------------------------------
# Mock Sink 接收槽（内存存储，仅 IM_MOCK_ENABLED=true 时启用）
# ---------------------------------------------------------------------------


def record_mock_sink_message(
    payload: Any,
    *,
    channel: str = "mock_webhook",
    snapshot_id: str | None = None,
    sub_id: str | None = None,
    card_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message = {
        "id": str(uuid.uuid4()),
        "received_at": _now_iso(),
        "channel": channel,
        "sub_id": sub_id,
        "snapshot_id": snapshot_id,
        "payload": payload,
        "card": payload.get("card", payload) if isinstance(payload, dict) else payload,
        "title": payload.get("title") if isinstance(payload, dict) else None,
        "snapshot_url": payload.get("snapshot_url") if isinstance(payload, dict) else None,
    }
    if card_data is not None:
        message["markdown"] = card_data.get("markdown")
        message["rows_preview"] = card_data.get("rows_preview")
        message["summary"] = card_data.get("summary")
        message["caliber_summary"] = card_data.get("caliber_summary")
    with MOCK_SINK_LOCK:
        _MOCK_SINK_MESSAGES.append(message)
    return dict(message)


def get_mock_sink_messages() -> list[dict[str, Any]]:
    with MOCK_SINK_LOCK:
        return [dict(item) for item in _MOCK_SINK_MESSAGES]


def clear_mock_sink_messages() -> int:
    with MOCK_SINK_LOCK:
        count = len(_MOCK_SINK_MESSAGES)
        _MOCK_SINK_MESSAGES.clear()
    return count


async def push_card(
    *,
    channel_type: str,
    card_data: dict[str, Any],
    webhook_url: str | None = None,
    sign_secret: str | None = None,
    sub_id: str | None = None,
) -> dict[str, Any]:
    """统一推卡出口：mock_webhook 投递本地 Mock Sink，其余渠道按格式 POST Webhook。"""
    channel = str(channel_type or "mock_webhook").strip().lower()
    payload = build_card_payload(channel, card_data, sign_secret=sign_secret)
    if channel in ("mock_webhook", "mock", "mock_webhook_channel"):
        if not mock_sink_enabled():
            return {"status": "FAILED", "error": "IM_MOCK_ENABLED=false，Mock Sink 未开启", "payload": payload}
        record_mock_sink_message(
            payload,
            channel=channel,
            snapshot_id=card_data.get("snapshot_id"),
            sub_id=sub_id,
            card_data=card_data,
        )
        return {"status": "SUCCESS", "error": None, "payload": payload}

    if not webhook_url:
        return {"status": "FAILED", "error": "缺少 webhook_url", "payload": payload}
    target_url = webhook_url
    if channel == "dingtalk" and sign_secret:
        target_url = sign_dingtalk_url(webhook_url, sign_secret)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0), trust_env=False) as client:
            response = await client.post(target_url, json=payload)
            response.raise_for_status()
        return {"status": "SUCCESS", "error": None, "payload": payload}
    except Exception as exc:  # noqa: BLE001 - 推送失败返回结构化错误
        return {"status": "FAILED", "error": f"IM Webhook 推送失败：{exc}", "payload": payload}


# ---------------------------------------------------------------------------
# 回调签名校验
# ---------------------------------------------------------------------------


def compute_callback_signature(raw_body: bytes | str, secret: str) -> str:
    data = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    return hmac.new(str(secret or "").encode("utf-8"), data, hashlib.sha256).hexdigest()


def verify_callback_signature(
    raw_body: bytes | str,
    signature: str | None,
    secret: str | None,
    *,
    timestamp: str | None = None,
) -> bool:
    """校验 IM 回调 HMAC-SHA256 签名（兼容 hex / sha256= 前缀及时间戳拼接）。"""
    if not signature or not secret:
        return False
    provided = str(signature).strip()
    if provided.lower().startswith("sha256="):
        provided = provided[len("sha256="):].strip()
    raw_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    candidates: list[bytes] = [raw_bytes]
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
        for dumped in (
            json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            json.dumps(data, ensure_ascii=False),
            json.dumps(data, sort_keys=True, separators=(",", ":")),
            json.dumps(data),
        ):
            encoded = dumped.encode("utf-8")
            if encoded not in candidates:
                candidates.append(encoded)
    except Exception:  # noqa: BLE001
        pass
    if timestamp:
        ts = str(timestamp).encode("utf-8")
        originals = list(candidates)
        for msg in originals:
            for joined in (ts + b"\n" + msg, ts + msg, msg + ts, ts + b"." + msg):
                if joined not in candidates:
                    candidates.append(joined)
    for candidate in candidates:
        expected = hmac.new(
            str(secret).encode("utf-8"), candidate, hashlib.sha256
        ).hexdigest()
        if hmac.compare_digest(provided, expected):
            return True
    return False


__all__ = [
    "mock_sink_enabled",
    "snapshot_deep_link",
    "build_markdown_preview",
    "build_card_data",
    "build_mock_webhook_payload",
    "build_wecom_payload",
    "build_dingtalk_signature",
    "sign_dingtalk_url",
    "build_dingtalk_payload",
    "build_feishu_payload",
    "build_card_payload",
    "record_mock_sink_message",
    "get_mock_sink_messages",
    "clear_mock_sink_messages",
    "push_card",
    "compute_callback_signature",
    "verify_callback_signature",
    "serialize_binding",
    "list_im_bindings",
    "find_active_im_binding",
    "upsert_im_binding",
    "delete_im_binding",
]

# ---------------------------------------------------------------------------
# IM 用户绑定表操作
# ---------------------------------------------------------------------------


def serialize_binding(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "channel_type": str(row.get("channel_type") or ""),
        "im_open_id": str(row.get("im_open_id") or ""),
        "platform_user_id": str(row.get("platform_user_id") or ""),
        "status": str(row.get("status") or "ACTIVE"),
    }


def list_im_bindings(channel_type: str | None = None) -> list[dict[str, Any]]:
    from app.db.database import get_meta_conn

    conn = get_meta_conn()
    try:
        if channel_type:
            rows = conn.execute(
                "SELECT * FROM im_user_binding WHERE channel_type = %s "
                "ORDER BY id ASC",
                (str(channel_type).strip().lower(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM im_user_binding ORDER BY id ASC"
            ).fetchall()
    finally:
        conn.close()
    return [serialize_binding(dict(row)) for row in rows]


def find_active_im_binding(
    channel_type: str, im_open_id: str
) -> dict[str, Any] | None:
    from app.db.database import get_meta_conn

    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM im_user_binding WHERE channel_type = %s "
            "AND im_open_id = %s AND status = 'ACTIVE'",
            (str(channel_type or "").strip().lower(), str(im_open_id or "").strip()),
        ).fetchone()
    finally:
        conn.close()
    return serialize_binding(dict(row)) if row is not None else None


def upsert_im_binding(
    *,
    channel_type: str,
    im_open_id: str,
    platform_user_id: str,
    status: str = "ACTIVE",
) -> dict[str, Any]:
    from app.db.database import get_meta_conn

    channel = str(channel_type or "mock_webhook").strip().lower()
    open_id = str(im_open_id or "").strip()
    user_id = str(platform_user_id or "").strip()
    state = str(status or "ACTIVE").strip().upper() or "ACTIVE"
    if not channel or not open_id or not user_id:
        raise ValueError("channel_type、im_open_id、platform_user_id 均不能为空")
    if state not in {"ACTIVE", "DISABLED"}:
        raise ValueError("status 仅支持 ACTIVE / DISABLED")
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "INSERT INTO im_user_binding "
            "(channel_type, im_open_id, platform_user_id, status) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (channel_type, im_open_id) DO UPDATE SET "
            "platform_user_id = EXCLUDED.platform_user_id, status = EXCLUDED.status "
            "RETURNING *",
            (channel, open_id, user_id, state),
        ).fetchone()
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()
    return serialize_binding(dict(row))


def delete_im_binding(
    *,
    binding_id: int | None = None,
    channel_type: str | None = None,
    im_open_id: str | None = None,
) -> dict[str, Any]:
    from app.db.database import get_meta_conn

    conn = get_meta_conn()
    try:
        if binding_id is not None:
            row = conn.execute(
                "DELETE FROM im_user_binding WHERE id = %s RETURNING id",
                (int(binding_id),),
            ).fetchone()
            deleted = 1 if row is not None else 0
            deleted_id = int(row["id"]) if row is not None else None
        else:
            if not channel_type or not im_open_id:
                raise ValueError("删除绑定时必须提供 binding_id 或 channel_type + im_open_id")
            row = conn.execute(
                "DELETE FROM im_user_binding WHERE channel_type = %s AND im_open_id = %s "
                "RETURNING id",
                (str(channel_type).strip().lower(), str(im_open_id).strip()),
            ).fetchone()
            deleted = 1 if row is not None else 0
            deleted_id = int(row["id"]) if row is not None else None
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()
    return {"success": True, "deleted": deleted, "binding_id": deleted_id}
