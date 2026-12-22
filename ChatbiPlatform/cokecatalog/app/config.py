"""cokecatalog 配置：PostgreSQL 双库、内部鉴权与 cokeai 连接参数。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# 当前文件位于 ChatbiPlatform/cokecatalog/app/config.py（容器内位于 /app/app/config.py）
SERVICE_ROOT: Path = Path(__file__).resolve().parents[1]


def _discover_project_root(service_root: Path) -> Path:
    """优先定位包含 .env / docker-compose.yml 的仓库根目录；容器单目录部署回退到 service_root。"""
    for candidate in (service_root, *service_root.parents):
        if (candidate / ".env").is_file() or (candidate / "docker-compose.yml").is_file():
            return candidate
    return service_root


PROJECT_ROOT: Path = _discover_project_root(SERVICE_ROOT)


class Settings(BaseSettings):
    """PostgreSQL 双库与内部微服务配置。"""

    model_config = SettingsConfigDict(
        env_file=(str(PROJECT_ROOT / ".env"), str(SERVICE_ROOT / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # PostgreSQL 服务器与管理账号（容器初始化账号）
    POSTGRES_HOST: str = "127.0.0.1"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "postgres"
    POSTGRES_DB: str = "postgres"

    # chatbi_meta：meta_app 读写
    META_DB_NAME: str = "chatbi_meta"
    META_DB_USER: str = "meta_app"
    META_DB_PASSWORD: str = "meta_app_pwd"

    # chatbi_warehouse：wh_readonly 仅只读
    WH_DB_NAME: str = "chatbi_warehouse"
    WH_RO_USER: str = "wh_readonly"
    WH_RO_PASSWORD: str = "wh_readonly_pwd"

    # 数仓建表/灌数账号，留空时复用 POSTGRES_USER / POSTGRES_PASSWORD
    WH_ADMIN_USER: str = ""
    WH_ADMIN_PASSWORD: str = ""

    # 内部服务鉴权与 cokeai 地址
    INTERNAL_TOKEN: str = "chatbi-internal-token"
    AI_SERVICE_URL: str = "http://127.0.0.1:8001"
    AI_SERVICE_TIMEOUT: float = 60.0
    AI_STREAM_TIMEOUT: float = 120.0

    # Phase 6B：ES 8.x 语义向量索引与活跃别名
    ELASTICSEARCH_URL: str = "http://127.0.0.1:9200"
    RAG_ACTIVE_ALIAS: str = "coke_semantic_active"
    RAG_EMBEDDING_DIM: int = 512
    RAG_ENCODE_BATCH_SIZE: int = 64
    RAG_ENCODE_FALLBACK_ENABLED: bool = True

    # Phase 2B：Redis 会话/缓存、数据源凭证加密与 JWT/SSO 鉴权
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    MASTER_ENCRYPTION_KEY: str = "DEKbi3fpCz1JGG0Ck0FpjWCD0-lSZhb-0Fk7mKqCBmc="
    JWT_SECRET_KEY: str = "chatbi-dev-jwt-secret-change-me"
    AUTH_MODE: str = "mock_sso"
    JWT_EXPIRE_MINUTES: int = 480
    OIDC_JWKS_URL: str = ""
    OIDC_ISSUER: str = ""
    OIDC_AUDIENCE: str = ""

    # MySQL 信用风险模拟库只读账号（本地调试 / 影响测试连接参数）
    MYSQL_RISK_HOST: str = "127.0.0.1"
    MYSQL_RISK_PORT: int = 3306
    MYSQL_RISK_DB: str = "risk_db"
    MYSQL_RISK_RO_USER: str = "risk_ro"
    MYSQL_RISK_RO_PASSWORD: str = "risk_ro_pwd"

    # Phase 2.5：ClickHouse 高频交易流水模拟库只读账号（本地调试 / 测试连接参数）
    CLICKHOUSE_TRADE_HOST: str = "127.0.0.1"
    CLICKHOUSE_TRADE_HTTP_PORT: int = 8123
    CLICKHOUSE_TRADE_DB: str = "trade_ck"
    CLICKHOUSE_TRADE_RO_USER: str = "ck_ro"
    CLICKHOUSE_TRADE_RO_PASSWORD: str = "ck_ro_pass"

    # Phase 3A：隔离 Python 归因分析沙箱地址与超时
    SANDBOX_URL: str = "http://cokesandbox:8002"
    SANDBOX_TIMEOUT: float = 10.0

    # Phase 3A Task 4：IM 回调签名、Mock Sink 与快照公开深链接地址
    PUBLIC_WEB_URL: str = "http://localhost:8080"
    IM_MOCK_ENABLED: bool = True
    IM_CALLBACK_SECRET: str = "dev-im-secret"

    # Phase 3B-1：三方言元数据自动巡检每日调度 cron（UTC）
    INSPECTION_CRON: str = "0 7 * * *"

    # 数据库连接池与数仓查询超时
    DB_POOL_MAX_SIZE: int = 10
    STATEMENT_TIMEOUT_MS: int = 15000

    # Phase 9：截断伴随全局聚合短超时（秒）与单次展示上限默认值
    COMPANION_AGG_TIMEOUT_SEC: float = 3.5
    SUMMARY_PREVIEW_MAX_ROWS: int = 1000
    SUMMARY_SAMPLE_ROWS: int = 10

    @property
    def wh_admin_user(self) -> str:
        return self.WH_ADMIN_USER or self.POSTGRES_USER

    @property
    def wh_admin_password(self) -> str:
        return self.WH_ADMIN_PASSWORD or self.POSTGRES_PASSWORD


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """返回全局唯一配置实例。"""
    return Settings()
