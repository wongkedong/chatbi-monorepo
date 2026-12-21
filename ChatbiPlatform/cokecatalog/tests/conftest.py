"""cokecatalog 测试公共夹具：确保 PostgreSQL 已初始化、本地 cokeai(8001) 可用。"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

AI_SERVICE_ROOT = SERVICE_ROOT.parent / "cokeai"
AI_SERVICE_HEALTH_URL = "http://127.0.0.1:8001/health"

from app.config import get_settings
from app.db.database import close_pools
from app.db.init_seed import init_all
from app.security.auth import build_auth_headers
from app.services import ai_client, meta_service


def auth_headers(
    user_id: str = "admin",
    *,
    roles: list[str] | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Phase 2B JWT 鉴权夹具：构造 Authorization Bearer 请求头。"""
    return build_auth_headers(user_id, roles=roles, attributes=attributes)


def _ai_service_healthy() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8001), timeout=0.2):
            pass
    except OSError:
        return False
    try:
        response = httpx.get(AI_SERVICE_HEALTH_URL, timeout=0.5, trust_env=False)
        if response.status_code != 200:
            return False
        return response.json().get("service") == "cokeai"
    except Exception:  # noqa: BLE001
        return False


def _wait_for_ai_service(proc: subprocess.Popen[Any] | None, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _ai_service_healthy():
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.2)
    return False


@pytest.fixture(scope="session")
def ai_service() -> Iterator[str]:
    """本地 cokeai（8001）可用性保障：已运行则复用，否则自动拉起子进程。"""
    proc: subprocess.Popen[Any] | None = None
    if not _ai_service_healthy():
        env = os.environ.copy()
        env["LLM_MODE"] = "mock"
        env["INTERNAL_TOKEN"] = get_settings().INTERNAL_TOKEN
        env["PYTHONPATH"] = str(AI_SERVICE_ROOT)
        env.pop("CORE_SERVICE_URL", None)
        env["CORE_SERVICE_URL"] = ""
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8001",
                "--log-level",
                "warning",
            ],
            cwd=str(AI_SERVICE_ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if not _wait_for_ai_service(proc):
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise RuntimeError("本地 cokeai(8001) 启动失败")
    yield "http://127.0.0.1:8001"
    if proc is not None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def sync_ai_index() -> None:
    """将当前 chatbi_meta 中 ACTIVE 字段池快照推送至 cokeai 内存索引。"""
    asyncio.run(ai_client.reload_index(meta_service.get_full_snapshot()))


@pytest.fixture(scope="session", autouse=True)
def prepared_backend(ai_service: str) -> Iterator[None]:
    """会话级：重置 PostgreSQL 种子数据并同步 cokeai 索引，结束后释放连接池。"""
    init_all()
    sync_ai_index()
    yield
    close_pools()
