"""cokesandbox 内部 HTTP 客户端：仅发送已脱敏、已过 RLS 的数据快照执行归因代码。"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


class SandboxError(RuntimeError):
    """调用沙箱服务失败。"""


class SandboxExecutionError(SandboxError):
    """沙箱返回非 OK 状态（SECURITY_REJECTED / TIMEOUT / RUNTIME_ERROR）。"""

    def __init__(
        self,
        message: str,
        *,
        status: str = "RUNTIME_ERROR",
        result: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.result = result or {}


def _sandbox_url(path: str) -> str:
    base = str(getattr(get_settings(), "SANDBOX_URL", "http://cokesandbox:8002") or "").rstrip("/")
    return f"{base}{path}"


async def execute_code(
    code: str,
    columns: list[Any] | None = None,
    rows: list[Any] | None = None,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """POST /execute：在隔离沙箱中执行归因脚本并返回契约化结果。"""
    settings = get_settings()
    timeout = max(float(getattr(settings, "SANDBOX_TIMEOUT", 10.0) or 10.0), float(timeout_sec) + 5.0)
    payload = {
        "code": code,
        "columns": list(columns or []),
        "rows": list(rows or []),
        "timeout_sec": float(timeout_sec),
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=3.0), trust_env=False) as client:
            response = await client.post(_sandbox_url("/execute"), json=payload)
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise SandboxError(f"调用 cokesandbox 超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise SandboxError(f"调用 cokesandbox 失败：{exc}") from exc
    except ValueError as exc:
        raise SandboxError("cokesandbox 响应不是合法 JSON") from exc
    if not isinstance(data, dict) or "status" not in data:
        raise SandboxError("cokesandbox 响应缺少 status 字段")
    return data


execute = execute_code
run_analysis = execute_code

__all__ = [
    "SandboxError",
    "SandboxExecutionError",
    "execute_code",
    "execute",
    "run_analysis",
]
