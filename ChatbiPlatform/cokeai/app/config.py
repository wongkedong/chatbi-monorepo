"""cokeai 配置：环境变量优先，本地启动时可自动加载仓库根目录 .env（不依赖数据库驱动）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

SERVICE_ROOT: Path = Path(__file__).resolve().parents[1]


def _discover_project_root(service_root: Path) -> Path:
    """优先定位包含 .env / docker-compose.yml 的仓库根目录；容器单目录部署回退到 service_root。"""
    for candidate in (service_root, *service_root.parents):
        if (candidate / ".env").is_file() or (candidate / "docker-compose.yml").is_file():
            return candidate
    return service_root


PROJECT_ROOT: Path = _discover_project_root(SERVICE_ROOT)

_ENV_LOADED = False


def _load_env_file(path: Path) -> None:
    """极简 .env 解析：不覆盖已存在的环境变量，支持引号与 export 前缀。"""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _load_env_files() -> None:
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    for env_path in (PROJECT_ROOT / ".env", SERVICE_ROOT / ".env"):
        _load_env_file(env_path)


@dataclass(frozen=True)
class Settings:
    """AI 服务运行时配置。"""

    LLM_MODE: str
    LLM_BASE_URL: str
    LLM_API_KEY: str
    LLM_MODEL: str
    REWRITE_MODEL_NAME: str
    INTERNAL_TOKEN: str
    CORE_SERVICE_URL: str
    CORE_SERVICE_TIMEOUT: float
    ELASTICSEARCH_URL: str

    # Phase 6B：Embedding / Reranker 三轨配置
    EMBEDDING_MODE: str
    EMBEDDING_MODEL_NAME: str
    EMBEDDING_DIM: int
    EMBEDDING_API_BASE: str
    EMBEDDING_API_KEY: str
    RERANKER_MODE: str
    RERANKER_MODEL_NAME: str
    RERANKER_API_BASE: str
    RERANKER_API_KEY: str


def get_settings() -> Settings:
    """读取环境变量（首次调用时加载仓库根目录 .env），便于测试通过 monkeypatch 切换配置。"""
    _load_env_files()
    return Settings(
        LLM_MODE=(os.getenv("LLM_MODE") or "mock").strip().lower(),
        LLM_BASE_URL=(os.getenv("LLM_BASE_URL") or "http://127.0.0.1:8000/v1").strip(),
        LLM_API_KEY=(os.getenv("LLM_API_KEY") or "EMPTY").strip(),
        LLM_MODEL=(os.getenv("LLM_MODEL") or "qwen4-35b-a3b").strip(),
        REWRITE_MODEL_NAME=(os.getenv("REWRITE_MODEL_NAME") or "").strip(),
        INTERNAL_TOKEN=(os.getenv("INTERNAL_TOKEN") or "chatbi-internal-token").strip(),
        CORE_SERVICE_URL=(os.getenv("CORE_SERVICE_URL") or "").strip().rstrip("/"),
        CORE_SERVICE_TIMEOUT=float(os.getenv("CORE_SERVICE_TIMEOUT") or "3"),
        ELASTICSEARCH_URL=(os.getenv("ELASTICSEARCH_URL") or "http://127.0.0.1:9200").strip().rstrip("/"),
        EMBEDDING_MODE=(os.getenv("EMBEDDING_MODE") or "mock").strip().lower(),
        EMBEDDING_MODEL_NAME=(
            os.getenv("EMBEDDING_MODEL_NAME") or "BAAI/bge-small-zh-v1.5"
        ).strip(),
        EMBEDDING_DIM=int(os.getenv("EMBEDDING_DIM") or "512"),
        EMBEDDING_API_BASE=(os.getenv("EMBEDDING_API_BASE") or "").strip().rstrip("/"),
        EMBEDDING_API_KEY=(os.getenv("EMBEDDING_API_KEY") or "").strip(),
        RERANKER_MODE=(os.getenv("RERANKER_MODE") or "mock").strip().lower(),
        RERANKER_MODEL_NAME=(
            os.getenv("RERANKER_MODEL_NAME") or "BAAI/bge-reranker-base"
        ).strip(),
        RERANKER_API_BASE=(os.getenv("RERANKER_API_BASE") or "").strip().rstrip("/"),
        RERANKER_API_KEY=(os.getenv("RERANKER_API_KEY") or "").strip(),
    )
