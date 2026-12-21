"""多数据源动态只读连接池管理（PostgreSQL / MySQL / ClickHouse）。

核心能力：
- 按 ``ds_id`` 从 ``meta_datasource`` 读取数据源配置，并使用
  ``MASTER_ENCRYPTION_KEY``（Fernet）解密 ``encrypted_password``；
- 按数据源配置指纹缓存连接池，配置更新或删除时自动失效并重建旧池；
- ``test_connection(ds_config)`` 3 秒超时连通性探测与 ``SELECT 1`` 探活；
- ``execute_readonly_query(ds_id, sql, timeout_sec=15)`` 强制只读事务执行：
  * PostgreSQL：``BEGIN READ ONLY`` + ``SET LOCAL statement_timeout``；
  * MySQL：``SET SESSION TRANSACTION READ ONLY`` + ``START TRANSACTION READ ONLY``；
  * ClickHouse：clickhouse-connect 官方 HTTP 驱动 + 逐查询只读 settings 下发
    + ``NaN/Inf``/``Decimal``/``date``/``UUID`` 结果安全清洗。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import clickhouse_connect
import psycopg
import pymysql
from clickhouse_connect.driver.exceptions import OperationalError
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import Settings, get_settings
from app.db.database import get_meta_conn
from app.security.crypto import CryptoError, decrypt_secret

logger = logging.getLogger(__name__)

DEFAULT_DATASOURCE_ID = "ds_default_pg"
SUPPORTED_DIALECTS = ("postgres", "mysql", "clickhouse")
_DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306, "clickhouse": 8123}


class DatasourceError(RuntimeError):
    """数据源配置或连接池管理异常。"""


class DatasourceNotFoundError(DatasourceError, LookupError):
    """指定数据源不存在。"""


class UnsupportedDialectError(DatasourceError, ValueError):
    """不支持的数据源方言。"""


class SchemaInspectError(DatasourceError):
    """只读 schema 干跑探针异常（带统一错误码）。"""

    def __init__(self, message: str, *, error_code: str = "SQL_SYNTAX_ERROR") -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class DatasourceConfig:
    """已解密凭证的数据源配置（password 不参与 repr 输出）。"""

    ds_id: str
    ds_name: str
    dialect: str
    host: str
    port: int
    database_name: str
    username: str
    password: str = field(repr=False)
    extra_params: dict[str, Any] = field(default_factory=dict)
    encrypted_password: str = field(default="", repr=False)
    is_default: bool = False
    status: str = "ACTIVE"

    def fingerprint(self) -> str:
        payload = {
            "ds_id": self.ds_id,
            "dialect": self.dialect,
            "host": self.host,
            "port": self.port,
            "database_name": self.database_name,
            "username": self.username,
            "password": self.password,
            "extra_params": self.extra_params,
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ConnectionTestResult(dict):
    """连通性探测结果：兼具字典访问与布尔真值（成功即 True）。"""

    def __bool__(self) -> bool:
        return bool(self.get("success"))

    @property
    def success(self) -> bool:
        return bool(self.get("success"))

    @property
    def message(self) -> str:
        return str(self.get("message") or "")


def normalize_dialect(dialect: str | None) -> str:
    """规范方言名称为 postgres / mysql / clickhouse。"""
    raw = str(dialect or "postgres").strip().lower()
    if raw in ("postgresql", "pg", "postgres"):
        return "postgres"
    if raw in ("mysql", "mariadb"):
        return "mysql"
    if raw in ("clickhouse", "ch"):
        return "clickhouse"
    raise UnsupportedDialectError(f"不支持的数据源方言：{dialect!r}")


def _parse_extra_params(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _as_dict(payload: Any) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        return dict(payload.model_dump())
    if isinstance(payload, dict):
        return dict(payload)
    return {
        key: getattr(payload, key)
        for key in (
            "ds_id",
            "ds_name",
            "dialect",
            "host",
            "port",
            "database_name",
            "database",
            "username",
            "user",
            "password",
            "encrypted_password",
            "extra_params_json",
            "extra_params",
            "is_default",
            "status",
        )
        if hasattr(payload, key)
    }


def load_datasource_config(ds_id: str) -> DatasourceConfig:
    """从 meta_datasource 读取数据源并解密凭证。"""
    conn = get_meta_conn()
    try:
        row = conn.execute(
            "SELECT * FROM meta_datasource WHERE ds_id = %s", (ds_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise DatasourceNotFoundError(f"数据源不存在：{ds_id}")

    encrypted_password = str(row.get("encrypted_password") or "")
    try:
        plain_password = decrypt_secret(encrypted_password) if encrypted_password else ""
    except CryptoError as exc:
        raise DatasourceError(f"数据源 {ds_id} 凭证解密失败：{exc}") from exc

    return DatasourceConfig(
        ds_id=str(row["ds_id"]),
        ds_name=str(row.get("ds_name") or row["ds_id"]),
        dialect=normalize_dialect(row.get("dialect")),
        host=str(row.get("host") or ""),
        port=int(row.get("port") or _DEFAULT_PORTS.get(str(row.get("dialect") or "postgres"), 5432)),
        database_name=str(row.get("database_name") or ""),
        username=str(row.get("username") or ""),
        password=plain_password,
        extra_params=_parse_extra_params(row.get("extra_params_json")),
        encrypted_password=encrypted_password,
        is_default=bool(row.get("is_default")),
        status=str(row.get("status") or "ACTIVE"),
    )


def _resolve_config(ds_config: Any) -> DatasourceConfig:
    """将字典/模型/数据源 ID 统一规范为已解密凭证的 DatasourceConfig。"""
    if isinstance(ds_config, DatasourceConfig):
        return ds_config
    if isinstance(ds_config, str):
        return load_datasource_config(ds_config)

    data = _as_dict(ds_config)
    ds_id = str(data.get("ds_id") or "").strip()
    stored: DatasourceConfig | None = None
    if ds_id:
        try:
            stored = load_datasource_config(ds_id)
        except DatasourceNotFoundError:
            stored = None
        except DatasourceError:
            # 存储密文无法解密时，若外部显式提供了明文密码则继续使用外部配置
            stored = None

    dialect = normalize_dialect(data.get("dialect") or (stored.dialect if stored else "postgres"))
    host = str(data.get("host") or (stored.host if stored else "")).strip()
    port_raw = data.get("port")
    port = int(port_raw or (stored.port if stored else _DEFAULT_PORTS.get(dialect, 5432)))
    database_name = str(
        data.get("database_name")
        or data.get("database")
        or data.get("db_name")
        or (stored.database_name if stored else "")
    ).strip()
    username = str(
        data.get("username")
        or data.get("user")
        or (stored.username if stored else "")
    ).strip()
    extra_raw = data.get("extra_params_json")
    if extra_raw is None:
        extra_raw = data.get("extra_params")
    if extra_raw is None and stored is not None:
        extra_params = dict(stored.extra_params)
    else:
        extra_params = _parse_extra_params(extra_raw)

    plain = data.get("password")
    encrypted = data.get("encrypted_password")
    encrypted_password = str(encrypted or (stored.encrypted_password if stored else "") or "")
    if plain not in (None, ""):
        password = str(plain)
    elif encrypted_password:
        try:
            password = decrypt_secret(encrypted_password)
        except CryptoError as exc:
            raise DatasourceError(f"数据源凭证解密失败：{exc}") from exc
    elif stored is not None:
        password = stored.password
    else:
        password = ""

    ds_name = str(data.get("ds_name") or (stored.ds_name if stored else "") or ds_id or host)
    status = str(data.get("status") or (stored.status if stored else "ACTIVE") or "ACTIVE")
    is_default = bool(data.get("is_default", stored.is_default if stored else False))

    return DatasourceConfig(
        ds_id=ds_id or f"adhoc_{dialect}_{host}",
        ds_name=ds_name,
        dialect=dialect,
        host=host,
        port=port,
        database_name=database_name,
        username=username,
        password=password,
        extra_params=extra_params,
        encrypted_password=encrypted_password,
        is_default=is_default,
        status=status,
    )


# ---------------------------------------------------------------------------
# 结果值规范化
# ---------------------------------------------------------------------------


def _normalize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, float):
        # ClickHouse 浮点除零可能返回 NaN/Inf/-Inf，统一清洗为 None 防 JSON 崩溃
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return value


def _normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: _normalize_value(value) for key, value in row.items()}
        for row in rows
    ]


# ---------------------------------------------------------------------------
# 连接池实现
# ---------------------------------------------------------------------------


class _PGPool:
    """PostgreSQL 只读连接池封装。"""

    def __init__(self, cfg: DatasourceConfig, max_size: int) -> None:
        conninfo = make_conninfo(
            host=cfg.host,
            port=cfg.port,
            dbname=cfg.database_name,
            user=cfg.username,
            password=cfg.password,
        )
        self.cfg = cfg
        self._pool = ConnectionPool(
            conninfo=conninfo,
            min_size=0,
            max_size=max(1, max_size),
            open=False,
            name=f"ds_pool_{cfg.ds_id}",
            kwargs={"row_factory": dict_row, "connect_timeout": 3},
        )
        self._pool.open(wait=False)

    def execute(self, sql: str, timeout_sec: float) -> tuple[list[str], list[dict[str, Any]]]:
        conn = self._pool.getconn(timeout=3)
        try:
            conn.rollback()
            conn.execute("BEGIN READ ONLY")
            timeout_ms = max(1000, int(timeout_sec * 1000))
            conn.execute(f"SET LOCAL statement_timeout = '{timeout_ms}'")
            cursor = conn.execute(sql)
            columns = [
                str(getattr(desc, "name", None) or desc[0])
                for desc in (cursor.description or [])
            ]
            rows = [dict(row) for row in cursor.fetchall()]
            conn.rollback()
            return columns, _normalize_rows(rows)
        except Exception:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001 - 连接已损坏时由连接池回收
                logger.debug("PostgreSQL 只读查询回滚失败", exc_info=True)
            raise
        finally:
            self._pool.putconn(conn)

    def inspect_schema(self, sql: str, timeout_sec: float = 10) -> list[dict[str, str]]:
        """只读事务干跑：EXPLAIN + SELECT LIMIT 0 提取列名与归一化类型。"""
        timeout = min(max(float(timeout_sec or 10), 1.0), 10.0)
        try:
            conn = self._pool.getconn(timeout=3)
        except Exception as exc:  # noqa: BLE001 - 连接池获取失败视为数据源不可达
            raise SchemaInspectError(
                f"PostgreSQL 连接失败：{exc}", error_code="DS_UNREACHABLE"
            ) from exc
        try:
            conn.rollback()
            conn.execute("BEGIN READ ONLY")
            timeout_ms = max(1000, int(timeout * 1000))
            conn.execute(f"SET LOCAL statement_timeout = '{timeout_ms}'")
            conn.execute(f"EXPLAIN (FORMAT JSON) {sql}")
            cursor = conn.execute(
                f"SELECT * FROM ({sql}) AS _coke_inspect LIMIT 0"
            )
            descriptions = list(cursor.description or [])
            type_codes = sorted({int(desc.type_code) for desc in descriptions})
            type_names: dict[int, str] = {}
            if type_codes:
                placeholders = ", ".join(["%s"] * len(type_codes))
                rows = conn.execute(
                    f"SELECT oid, typname FROM pg_type WHERE oid IN ({placeholders})",
                    tuple(type_codes),
                ).fetchall()
                type_names = {
                    int(row["oid"]): str(row["typname"]) for row in rows
                }
            columns: list[dict[str, str]] = []
            for desc in descriptions:
                type_name = type_names.get(int(desc.type_code), "unknown")
                raw_type = type_name
                precision = getattr(desc, "precision", None)
                scale = getattr(desc, "scale", None)
                if type_name == "numeric" and precision is not None:
                    raw_type = f"{type_name}({precision},{scale or 0})"
                columns.append(
                    {
                        "name": str(desc.name),
                        "type": _normalize_pg_type(type_name),
                        "raw_type": raw_type,
                    }
                )
            conn.rollback()
            return columns
        except SchemaInspectError:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                logger.debug("PostgreSQL 探针回滚失败", exc_info=True)
            raise SchemaInspectError(
                str(exc), error_code=_classify_inspect_error(exc, dialect="postgres")
            ) from exc
        finally:
            self._pool.putconn(conn)

    def close(self) -> None:
        try:
            self._pool.close(timeout=5)
        except Exception:  # noqa: BLE001 - 关闭阶段容错
            logger.warning("关闭数据源 %s 的 PostgreSQL 连接池失败", self.cfg.ds_id, exc_info=True)


class _MySQLPool:
    """轻量 MySQL 只读连接池（线程安全空闲列表 + 复用探活）。"""

    def __init__(self, cfg: DatasourceConfig, max_size: int) -> None:
        self.cfg = cfg
        self.max_size = max(1, max_size)
        self._idle: list[tuple[pymysql.connections.Connection, int]] = []
        self._lock = threading.Lock()
        self._closed = False

    def _new_connection(self, timeout_sec: int) -> pymysql.connections.Connection:
        extra = self.cfg.extra_params or {}
        timeout = max(1, int(timeout_sec))
        return pymysql.connect(
            host=self.cfg.host,
            port=self.cfg.port,
            user=self.cfg.username,
            password=self.cfg.password,
            database=self.cfg.database_name or None,
            charset=str(extra.get("charset") or "utf8mb4"),
            connect_timeout=min(3, timeout),
            read_timeout=timeout,
            write_timeout=timeout,
            autocommit=False,
            cursorclass=pymysql.cursors.DictCursor,
        )

    def acquire(self, timeout_sec: int) -> tuple[pymysql.connections.Connection, int]:
        timeout = max(1, int(timeout_sec))
        while True:
            with self._lock:
                if self._closed:
                    raise DatasourceError(f"数据源 {self.cfg.ds_id} 的 MySQL 连接池已关闭")
                item = self._idle.pop() if self._idle else None
            if item is None:
                break
            conn, conn_timeout = item
            if conn_timeout != timeout or not getattr(conn, "open", False):
                self._safe_close_conn(conn)
                continue
            try:
                conn.ping(reconnect=False)
                return conn, timeout
            except Exception:  # noqa: BLE001 - 复用前探活失败则丢弃
                self._safe_close_conn(conn)
                continue
        return self._new_connection(timeout), timeout

    def release(self, conn: pymysql.connections.Connection, timeout_sec: int) -> None:
        try:
            if conn.open:
                conn.rollback()
        except Exception:  # noqa: BLE001
            self._safe_close_conn(conn)
            return
        with self._lock:
            if not self._closed and len(self._idle) < self.max_size:
                self._idle.append((conn, max(1, int(timeout_sec))))
                return
        self._safe_close_conn(conn)

    @staticmethod
    def _safe_close_conn(conn: Any) -> None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    def execute(self, sql: str, timeout_sec: float) -> tuple[list[str], list[dict[str, Any]]]:
        timeout_int = max(1, int(timeout_sec))
        conn, used_timeout = self.acquire(timeout_int)
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.execute("START TRANSACTION READ ONLY")
                cur.execute(sql)
                columns = [str(desc[0]) for desc in (cur.description or [])]
                rows = [dict(row) for row in cur.fetchall()]
            conn.rollback()
            return columns, _normalize_rows(rows)
        except Exception:
            try:
                if conn.open:
                    conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            self.release(conn, used_timeout)

    def inspect_schema(self, sql: str, timeout_sec: float = 10) -> list[dict[str, str]]:
        """只读事务干跑：EXPLAIN + SELECT LIMIT 0 提取列名与归一化类型。"""
        timeout = min(max(float(timeout_sec or 10), 1.0), 10.0)
        timeout_int = max(1, int(round(timeout)))
        try:
            conn, used_timeout = self.acquire(timeout_int)
        except Exception as exc:  # noqa: BLE001 - 建连失败视为数据源不可达
            raise SchemaInspectError(
                f"MySQL 连接失败：{exc}", error_code="DS_UNREACHABLE"
            ) from exc
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.execute("START TRANSACTION READ ONLY")
                try:
                    cur.execute(f"SET SESSION max_execution_time = {timeout_int * 1000}")
                except Exception:  # noqa: BLE001 - 低版本 MySQL 可能不支持该变量
                    pass
                cur.execute(f"EXPLAIN {sql}")
                cur.fetchall()
                cur.execute(
                    f"SELECT * FROM ({sql}) AS _coke_inspect LIMIT 0"
                )
                descriptions = list(cur.description or [])
                columns: list[dict[str, str]] = []
                for desc in descriptions:
                    name = str(desc[0])
                    type_code = int(desc[1])
                    precision = desc[4] if len(desc) > 4 else None
                    scale = desc[5] if len(desc) > 5 else None
                    raw_type = _mysql_raw_type(type_code, precision, scale)
                    columns.append(
                        {
                            "name": name,
                            "type": _normalize_mysql_type(type_code),
                            "raw_type": raw_type,
                        }
                    )
            conn.rollback()
            return columns
        except SchemaInspectError:
            try:
                if conn.open:
                    conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as exc:
            try:
                if conn.open:
                    conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise SchemaInspectError(
                str(exc), error_code=_classify_inspect_error(exc, dialect="mysql")
            ) from exc
        finally:
            self.release(conn, used_timeout)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            idle = self._idle
            self._idle = []
        for conn, _ in idle:
            self._safe_close_conn(conn)


class _CKPool:
    """ClickHouse 只读连接封装（clickhouse-connect 官方 HTTP 驱动，客户端复用）。

    资源双保险：
    - 逐查询下发可安全修改的服务端 settings（readonly / max_result_rows /
      result_overflow_mode）；
    - ``max_execution_time`` / ``max_bytes_to_read`` 在 readonly=1 profile 下被
      服务端锁定无法逐查询修改，由 users.d 只读账号 profile 固定强制执行
      （15 秒 / 500MB）；客户端侧另以 ``send_receive_timeout`` 兜底。
    """

    _QUERY_SETTINGS: dict[str, Any] = {
        "readonly": 1,
        "max_result_rows": 10000,
        "result_overflow_mode": "break",
        # Phase 3A：同比/环比 LEFT JOIN 缺失上期数据时返回 NULL 而非默认值 0，
        # 防止增长率被错误计算；只读 profile 同步固定 join_use_nulls=1。
        "join_use_nulls": 1,
    }

    def __init__(self, cfg: DatasourceConfig, max_size: int) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._client: Any = None
        self._client_timeout = 0.0

    @staticmethod
    def _safe_close_client(client: Any) -> None:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 关闭阶段容错
            pass

    def _new_client(self, timeout_sec: float) -> Any:
        extra = self.cfg.extra_params or {}
        return clickhouse_connect.get_client(
            host=self.cfg.host,
            port=self.cfg.port,
            username=self.cfg.username,
            password=self.cfg.password,
            database=self.cfg.database_name or "default",
            interface="https" if bool(extra.get("secure")) else "http",
            connect_timeout=3,
            send_receive_timeout=max(1, int(timeout_sec)),
            query_limit=0,
        )

    def _get_client(self, timeout_sec: float) -> Any:
        need = max(3.0, float(timeout_sec))
        with self._lock:
            if self._client is not None and self._client_timeout >= need:
                return self._client
            if self._client is not None:
                self._safe_close_client(self._client)
                self._client = None
            client = self._new_client(need)
            self._client = client
            self._client_timeout = need
            return client

    def _reset_client(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
            self._client_timeout = 0.0
        if client is not None:
            self._safe_close_client(client)

    def execute(self, sql: str, timeout_sec: float) -> tuple[list[str], list[dict[str, Any]]]:
        sql = sql.strip().rstrip(";").strip()
        timeout = max(1.0, float(timeout_sec))
        client = self._get_client(timeout)
        try:
            result = client.query(sql, settings=dict(self._QUERY_SETTINGS))
        except OperationalError:
            # 长连接可能已被服务端回收：重建客户端重试一次
            self._reset_client()
            client = self._get_client(timeout)
            result = client.query(sql, settings=dict(self._QUERY_SETTINGS))
        columns = [str(name) for name in result.column_names]
        rows = [dict(zip(columns, raw_row)) for raw_row in result.result_rows]
        return columns, _normalize_rows(rows)

    def inspect_schema(self, sql: str, timeout_sec: float = 10) -> list[dict[str, str]]:
        """只读干跑：EXPLAIN AST + SELECT LIMIT 0 提取 column_names / column_types。"""
        timeout = min(max(float(timeout_sec or 10), 1.0), 10.0)
        try:
            client = self._get_client(timeout)
        except Exception as exc:  # noqa: BLE001
            raise SchemaInspectError(
                f"ClickHouse 连接失败：{exc}", error_code="DS_UNREACHABLE"
            ) from exc
        settings: dict[str, Any] = {
            "readonly": 1,
            "max_execution_time": max(1, int(round(timeout))),
            "result_overflow_mode": "break",
        }

        def _call(fn: Any) -> Any:
            try:
                return fn(settings)
            except Exception as exc:  # noqa: BLE001
                text = str(exc).lower()
                if (
                    "max_execution_time" in settings
                    and "readonly" in text
                    and "setting" in text
                ):
                    # 只读账号 profile 锁定 max_execution_time 时退回客户端超时兜底
                    fallback = {
                        key: value
                        for key, value in settings.items()
                        if key != "max_execution_time"
                    }
                    return fn(fallback)
                raise

        try:
            _call(
                lambda current: client.command(
                    f"EXPLAIN AST {sql}", settings=current
                )
            )
            result = _call(
                lambda current: client.query(
                    f"SELECT * FROM ({sql}) LIMIT 0", settings=current
                )
            )
        except Exception as exc:
            code = _classify_inspect_error(exc, dialect="clickhouse")
            if code == "DS_UNREACHABLE":
                self._reset_client()
            raise SchemaInspectError(str(exc), error_code=code) from exc

        names = list(getattr(result, "column_names", None) or [])
        types = list(getattr(result, "column_types", None) or [])
        columns: list[dict[str, str]] = []
        for idx, name in enumerate(names):
            if idx < len(types):
                raw_type = str(getattr(types[idx], "name", None) or types[idx])
            else:
                raw_type = ""
            columns.append(
                {
                    "name": str(name),
                    "type": _normalize_clickhouse_type(raw_type),
                    "raw_type": raw_type,
                }
            )
        return columns

    def close(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
            self._client_timeout = 0.0
        if client is not None:
            self._safe_close_client(client)


@dataclass
class _PoolEntry:
    fingerprint: str
    dialect: str
    pool: Any


_POOL_LOCK = threading.Lock()
_POOLS: dict[str, _PoolEntry] = {}


def _create_pool(cfg: DatasourceConfig, settings: Settings) -> Any:
    if cfg.dialect == "postgres":
        return _PGPool(cfg, settings.DB_POOL_MAX_SIZE)
    if cfg.dialect == "mysql":
        return _MySQLPool(cfg, settings.DB_POOL_MAX_SIZE)
    if cfg.dialect == "clickhouse":
        return _CKPool(cfg, settings.DB_POOL_MAX_SIZE)
    raise UnsupportedDialectError(f"不支持的数据源方言：{cfg.dialect}")


def _close_pool_safely(pool: Any) -> None:
    if pool is None:
        return
    try:
        pool.close()
    except Exception:  # noqa: BLE001
        logger.warning("关闭旧数据源连接池失败", exc_info=True)


def _get_pool(cfg: DatasourceConfig, settings: Settings | None = None) -> Any:
    """获取或按配置指纹重建数据源连接池。"""
    fingerprint = cfg.fingerprint()
    settings = settings or get_settings()
    stale: _PoolEntry | None = None
    with _POOL_LOCK:
        entry = _POOLS.get(cfg.ds_id)
        if entry is not None and entry.fingerprint == fingerprint:
            return entry.pool
        if entry is not None:
            stale = _POOLS.pop(cfg.ds_id, None)
    if stale is not None:
        _close_pool_safely(stale.pool)

    new_pool = _create_pool(cfg, settings)
    with _POOL_LOCK:
        existing = _POOLS.get(cfg.ds_id)
        if existing is not None:
            if existing.fingerprint == fingerprint:
                _close_pool_safely(new_pool)
                return existing.pool
            _POOLS.pop(cfg.ds_id, None)
        _POOLS[cfg.ds_id] = _PoolEntry(
            fingerprint=fingerprint, dialect=cfg.dialect, pool=new_pool
        )
        return new_pool


def invalidate_ds_pool(ds_id: str) -> None:
    """显式失效并关闭指定数据源的缓存连接池。"""
    with _POOL_LOCK:
        entry = _POOLS.pop(ds_id, None)
    if entry is not None:
        _close_pool_safely(entry.pool)


# 兼容别名
invalidate_pool = invalidate_ds_pool


def close_all_pools() -> None:
    """关闭并清空全部动态数据源连接池（应用关闭/测试清理）。"""
    with _POOL_LOCK:
        entries = list(_POOLS.values())
        _POOLS.clear()
    for entry in entries:
        _close_pool_safely(entry.pool)


# 兼容别名
close_ds_pools = close_all_pools


def get_cached_ds_ids() -> list[str]:
    """返回当前已缓存连接池的数据源 ID 列表（调试/测试用）。"""
    with _POOL_LOCK:
        return sorted(_POOLS.keys())


# ---------------------------------------------------------------------------
# 连通性探测
# ---------------------------------------------------------------------------


def test_connection(ds_config: Any) -> ConnectionTestResult:
    """3 秒超时连通性探测并执行 ``SELECT 1`` 探活，返回结果字典。"""
    started = time.perf_counter()
    dialect = "unknown"
    ds_id = ""
    try:
        cfg = _resolve_config(ds_config)
        dialect = cfg.dialect
        ds_id = cfg.ds_id
        if not cfg.host:
            raise DatasourceError("数据源 host 不能为空")

        if cfg.dialect == "postgres":
            conn = psycopg.connect(
                make_conninfo(
                    host=cfg.host,
                    port=cfg.port,
                    dbname=cfg.database_name,
                    user=cfg.username,
                    password=cfg.password,
                ),
                connect_timeout=3,
                row_factory=dict_row,
            )
            try:
                conn.execute("SET statement_timeout = '3000'")
                row = conn.execute("SELECT 1 AS ok").fetchone()
                if row is None or int(list(row.values())[0]) != 1:
                    raise DatasourceError("PostgreSQL SELECT 1 探活返回异常")
            finally:
                conn.close()
        elif cfg.dialect == "mysql":
            conn = pymysql.connect(
                host=cfg.host,
                port=cfg.port,
                user=cfg.username,
                password=cfg.password,
                database=cfg.database_name or None,
                charset=str((cfg.extra_params or {}).get("charset") or "utf8mb4"),
                connect_timeout=3,
                read_timeout=3,
                write_timeout=3,
                cursorclass=pymysql.cursors.Cursor,
            )
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    row = cur.fetchone()
                    if row is None or int(row[0]) != 1:
                        raise DatasourceError("MySQL SELECT 1 探活返回异常")
            finally:
                conn.close()
        elif cfg.dialect == "clickhouse":
            extra = cfg.extra_params or {}
            client = clickhouse_connect.get_client(
                host=cfg.host,
                port=cfg.port,
                username=cfg.username,
                password=cfg.password,
                database=cfg.database_name or "default",
                interface="https" if bool(extra.get("secure")) else "http",
                connect_timeout=3,
                send_receive_timeout=3,
                query_limit=0,
            )
            try:
                result = client.query("SELECT 1")
                if not result.result_rows or int(result.result_rows[0][0]) != 1:
                    raise DatasourceError("ClickHouse SELECT 1 探活返回异常")
            finally:
                client.close()
        else:  # pragma: no cover - normalize_dialect 已兜底
            raise UnsupportedDialectError(f"不支持的数据源方言：{cfg.dialect}")

        latency_ms = int((time.perf_counter() - started) * 1000)
        return ConnectionTestResult(
            success=True,
            ok=True,
            message="连接成功，SELECT 1 探活通过",
            error=None,
            latency_ms=latency_ms,
            dialect=dialect,
            ds_id=ds_id,
        )
    except Exception as exc:  # noqa: BLE001 - 探活失败统一转换为结构化结果
        latency_ms = int((time.perf_counter() - started) * 1000)
        return ConnectionTestResult(
            success=False,
            ok=False,
            message=f"连接失败：{exc}",
            error=str(exc),
            latency_ms=latency_ms,
            dialect=dialect,
            ds_id=ds_id,
        )


# ---------------------------------------------------------------------------
# 只读查询执行
# ---------------------------------------------------------------------------


def execute_readonly_query(
    ds_id: str, sql: str, timeout_sec: float = 15
) -> tuple[list[str], list[dict[str, Any]]]:
    """在指定数据源上以强制只读事务执行查询，返回 (columns, rows)。

    ClickHouse 数据源逐查询下发 ``readonly=1`` / ``max_result_rows=10000`` /
    ``result_overflow_mode='break'``，``max_execution_time`` 与 ``max_bytes_to_read``
    由只读账号 profile 在服务端强制执行。
    """
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQL 不能为空")
    if not isinstance(ds_id, str) or not ds_id.strip():
        raise ValueError("ds_id 不能为空")

    cfg = load_datasource_config(ds_id.strip())
    if cfg.status.upper() != "ACTIVE":
        raise DatasourceError(f"数据源未启用：{cfg.ds_id}")

    pool = _get_pool(cfg)
    return pool.execute(sql.strip().rstrip(";").strip(), float(timeout_sec))


def execute_ck_command(ds_id: str, sql: str, timeout_sec: float = 5) -> Any:
    """在 ClickHouse 数据源上执行无结果集命令（如 ``EXPLAIN AST`` 语法预检）。

    ``EXPLAIN AST`` 的输出为 AST 文本树而非结构化结果集，走 ``client.command``
    原始通道执行，避免 clickhouse-connect 按列类型解析导致崩溃。
    """
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQL 不能为空")
    if not isinstance(ds_id, str) or not ds_id.strip():
        raise ValueError("ds_id 不能为空")

    cfg = load_datasource_config(ds_id.strip())
    if cfg.dialect != "clickhouse":
        raise UnsupportedDialectError(f"数据源 {cfg.ds_id} 不是 ClickHouse 方言")
    if cfg.status.upper() != "ACTIVE":
        raise DatasourceError(f"数据源未启用：{cfg.ds_id}")

    pool = _get_pool(cfg)
    if not isinstance(pool, _CKPool):
        raise DatasourceError(f"数据源 {cfg.ds_id} 的连接池类型异常")
    sql = sql.strip().rstrip(";").strip()
    timeout = max(1.0, float(timeout_sec))
    client = pool._get_client(timeout)
    try:
        return client.command(sql)
    except OperationalError:
        pool._reset_client()
        client = pool._get_client(timeout)
        return client.command(sql)


# ---------------------------------------------------------------------------
# Phase 3B-1：三方言只读 schema 干跑探针（类型归一化与统一错误码）
# ---------------------------------------------------------------------------

_PG_NUMERIC_TYPES = {
    "int2", "int4", "int8", "smallint", "integer", "bigint", "smallserial",
    "serial", "bigserial", "float4", "float8", "real", "double precision",
    "numeric", "decimal", "money", "oid",
}
_PG_DATE_TYPES = {
    "date", "timestamp", "timestamptz", "time", "timetz", "interval",
}
_PG_STRING_TYPES = {
    "text", "varchar", "character varying", "bpchar", "character", "char",
    "name", "uuid", "citext", "bytea", "json", "jsonb", "xml",
}

_MYSQL_TYPE_NAMES: dict[int, str] = {
    0: "DECIMAL",
    1: "TINY",
    2: "SHORT",
    3: "LONG",
    4: "FLOAT",
    5: "DOUBLE",
    6: "NULL",
    7: "TIMESTAMP",
    8: "LONGLONG",
    9: "INT24",
    10: "DATE",
    11: "TIME",
    12: "DATETIME",
    13: "YEAR",
    14: "NEWDATE",
    15: "VARCHAR",
    16: "BIT",
    245: "JSON",
    246: "NEWDECIMAL",
    247: "ENUM",
    248: "SET",
    249: "TINY_BLOB",
    250: "MEDIUM_BLOB",
    251: "LONG_BLOB",
    252: "BLOB",
    253: "VAR_STRING",
    254: "STRING",
    255: "GEOMETRY",
}
_MYSQL_NUMERIC_TYPES = {
    "DECIMAL", "NEWDECIMAL", "TINY", "SHORT", "LONG", "LONGLONG",
    "INT24", "FLOAT", "DOUBLE", "BIT", "YEAR",
}
_MYSQL_DATE_TYPES = {"DATE", "NEWDATE", "TIMESTAMP", "DATETIME", "TIME"}
_MYSQL_STRING_TYPES = {
    "VARCHAR", "VAR_STRING", "STRING", "CHAR", "JSON", "ENUM", "SET",
    "TINY_BLOB", "MEDIUM_BLOB", "LONG_BLOB", "BLOB", "GEOMETRY",
}


def _normalize_pg_type(type_name: str) -> str:
    raw = str(type_name or "").strip().lower()
    if raw.startswith("_") or raw.endswith("[]"):
        return "STRING"
    if raw in _PG_NUMERIC_TYPES:
        return "NUMERIC"
    if raw in _PG_DATE_TYPES:
        return "DATE"
    if raw == "bool" or raw == "boolean":
        return "BOOLEAN"
    if raw in _PG_STRING_TYPES:
        return "STRING"
    return "OTHER"


def _mysql_raw_type(type_code: int, precision: Any, scale: Any) -> str:
    name = _MYSQL_TYPE_NAMES.get(int(type_code), f"TYPE_{type_code}")
    if name in ("DECIMAL", "NEWDECIMAL", "VARCHAR", "VAR_STRING", "STRING"):
        if precision not in (None, 0):
            if name in ("DECIMAL", "NEWDECIMAL"):
                return f"{name}({precision},{scale or 0})"
            return f"{name}({precision})"
    return name


def _normalize_mysql_type(type_code: int) -> str:
    name = _MYSQL_TYPE_NAMES.get(int(type_code), "")
    if not name:
        return "OTHER"
    if name in _MYSQL_NUMERIC_TYPES:
        return "NUMERIC"
    if name in _MYSQL_DATE_TYPES:
        return "DATE"
    if name in _MYSQL_STRING_TYPES:
        return "STRING"
    return "OTHER"


def _normalize_clickhouse_type(raw_type: str) -> str:
    text = str(raw_type or "").strip()
    # 剥离 Nullable(...) / LowCardinality(...) 等包装
    for _ in range(3):
        if text.startswith("Nullable(") and text.endswith(")"):
            text = text[len("Nullable("):-1].strip()
        elif text.startswith("LowCardinality(") and text.endswith(")"):
            text = text[len("LowCardinality("):-1].strip()
        else:
            break
    lower = text.lower()
    if lower == "bool":
        return "BOOLEAN"
    if lower.startswith(("date", "datetime")):
        return "DATE"
    if lower.startswith(("uint", "int", "float", "decimal")):
        return "NUMERIC"
    if lower.startswith(("string", "fixedstring", "uuid", "enum", "json")):
        return "STRING"
    return "OTHER"


def _classify_inspect_error(exc: BaseException, *, dialect: str = "") -> str:
    """将三方言数据库异常映射为标准巡检错误码。"""
    cls_name = type(exc).__name__.lower()
    message = str(exc).lower()
    text = f"{cls_name}: {message}"

    # 连接类异常优先判定为数据源不可达
    if any(
        marker in text
        for marker in (
            "connection refused",
            "could not connect",
            "failed to connect",
            "connection timed out",
            "connection reset",
            "lost connection",
            "server closed the connection",
            "name or service not known",
            "no route to host",
            "is the server running",
            "network is unreachable",
            "econnrefused",
            "code: 209",
            "code: 210",
            "code: 279",
            "2003",
            "2002",
            "2013",
        )
    ):
        return "DS_UNREACHABLE"

    if any(
        marker in text
        for marker in (
            "statement timeout",
            "canceling statement due to statement timeout",
            "querycanceled",
            "maximum statement execution time",
            "query execution was interrupted",
            "execution time exceeded",
            "timeout exceeded",
            "timed out",
            "timeout",
            "readtimeout",
            "connecttimeout",
            "code: 159",
            "code: 160",
            "3024",
        )
    ) or "timeout" in cls_name:
        return "TIMEOUT"

    if any(
        marker in text
        for marker in (
            "unknown column",
            "unknown expression identifier",
            "unknown table",
            "unknown database",
            "unknown identifier",
            "doesn't exist",
            "does not exist",
            "missing columns",
            "undefinedcolumn",
            "undefinedtable",
            "undefinedfunction",
            "no such table",
            "no such column",
            "invalid identifier",
            "code: 47",
            "code: 60",
            "code: 81",
            "1054",
            "1146",
            "1049",
            "42p01",
            "42703",
        )
    ):
        return "TABLE_OR_COL_NOT_FOUND"

    if any(
        marker in text
        for marker in (
            "syntax error",
            "syntaxerror",
            "parse error",
            "code: 62",
            "1064",
            "42601",
            "unterminated",
        )
    ):
        return "SQL_SYNTAX_ERROR"

    if dialect == "clickhouse" and "db::exception" in text:
        return "SQL_SYNTAX_ERROR"
    return "SQL_SYNTAX_ERROR"


def inspect_object_schema(
    ds_id: str, sql_definition: str, timeout_sec: float = 10
) -> dict[str, Any]:
    """三方言统一只读 schema 干跑探针。

    通过 ``ds_manager`` 只读连接池在 ``timeout_sec <= 10`` 限制内执行：
    - PostgreSQL：只读事务 + ``SET LOCAL statement_timeout`` + EXPLAIN + LIMIT 0；
    - MySQL 8.0：``SET SESSION TRANSACTION READ ONLY`` + read_timeout + EXPLAIN + LIMIT 0；
    - ClickHouse：只读 settings + ``EXPLAIN AST`` + LIMIT 0，提取 column_names/types。

    返回结构含 ``success`` / ``columns`` / ``column_types`` / ``raw_column_types``
    与统一 ``error_code``（OK / DS_UNREACHABLE / SQL_SYNTAX_ERROR /
    TABLE_OR_COL_NOT_FOUND / TIMEOUT）。
    """
    started = time.perf_counter()
    timeout = min(max(float(timeout_sec or 10), 1.0), 10.0)
    result: dict[str, Any] = {
        "success": False,
        "ds_id": str(ds_id or ""),
        "dialect": "unknown",
        "columns": [],
        "column_names": [],
        "column_types": {},
        "raw_column_types": {},
        "error_code": "SQL_SYNTAX_ERROR",
        "error_message": None,
        "latency_ms": 0,
    }

    def _finish(
        *,
        success: bool,
        error_code: str,
        error_message: str | None,
        columns: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        cols = list(columns or [])
        result["success"] = success
        result["error_code"] = error_code
        result["error_message"] = error_message
        result["columns"] = cols
        result["column_names"] = [item["name"] for item in cols]
        result["column_types"] = {item["name"]: item["type"] for item in cols}
        result["raw_column_types"] = {item["name"]: item["raw_type"] for item in cols}
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
        return result

    sql = str(sql_definition or "").strip().rstrip(";").strip()
    if not sql:
        return _finish(
            success=False, error_code="SQL_SYNTAX_ERROR", error_message="SQL 模板不能为空"
        )
    if not str(ds_id or "").strip():
        return _finish(
            success=False, error_code="DS_UNREACHABLE", error_message="ds_id 不能为空"
        )

    try:
        cfg = load_datasource_config(str(ds_id).strip())
    except (DatasourceNotFoundError, DatasourceError, CryptoError) as exc:
        return _finish(
            success=False, error_code="DS_UNREACHABLE", error_message=str(exc)
        )
    result["dialect"] = cfg.dialect
    if str(cfg.status or "ACTIVE").upper() != "ACTIVE":
        return _finish(
            success=False,
            error_code="DS_UNREACHABLE",
            error_message=f"数据源未启用：{cfg.ds_id}",
        )

    try:
        pool = _get_pool(cfg)
        columns = pool.inspect_schema(sql, timeout)
    except SchemaInspectError as exc:
        return _finish(
            success=False, error_code=exc.error_code, error_message=str(exc)
        )
    except Exception as exc:  # noqa: BLE001 - 探针失败统一转换为结构化错误
        return _finish(
            success=False,
            error_code=_classify_inspect_error(exc, dialect=cfg.dialect),
            error_message=str(exc),
        )
    return _finish(
        success=True, error_code="OK", error_message=None, columns=columns
    )


def _table_name_literals(names: list[str], *, lower: bool = False) -> str:
    values = [name.lower() if lower else name for name in names]
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


def get_table_column_comments(
    ds_id: str, table_names: list[str]
) -> dict[str, dict[str, str]]:
    """提取三方言底层数据表的原生列注释（走只读连接池）。

    返回结构：``{table_name: {column_name: comment}}``；无注释的列返回空字符串。
    """
    cfg = load_datasource_config(str(ds_id or "").strip())
    if str(cfg.status or "ACTIVE").upper() != "ACTIVE":
        raise DatasourceError(f"数据源未启用：{cfg.ds_id}")

    requested: list[str] = []
    alias_map: dict[str, str] = {}
    for raw in table_names or []:
        raw_text = str(raw or "").strip().strip('`"[]')
        if not raw_text:
            continue
        base_name = raw_text.split(".")[-1].strip().strip('`"[]')
        if not base_name:
            continue
        if base_name not in requested:
            requested.append(base_name)
        alias_map[raw_text] = base_name
    if not requested:
        return {}

    exact_literals = _table_name_literals(requested)
    lower_literals = _table_name_literals(requested, lower=True)
    db_name = str(cfg.database_name or "").strip()
    db_literal = db_name.replace("'", "''")

    if cfg.dialect == "postgres":
        sql = (
            "SELECT c.table_name AS table_name, c.column_name AS column_name, "
            "COALESCE(d.description, '') AS comment "
            "FROM information_schema.columns c "
            "JOIN pg_namespace n ON n.nspname = c.table_schema "
            "JOIN pg_class cls ON cls.relname = c.table_name "
            "  AND cls.relnamespace = n.oid "
            "LEFT JOIN pg_attribute a ON a.attrelid = cls.oid "
            "  AND a.attname = c.column_name AND a.attnum > 0 AND NOT a.attisdropped "
            "LEFT JOIN pg_description d ON d.objoid = cls.oid AND d.objsubid = a.attnum "
            "WHERE c.table_schema NOT IN ('pg_catalog', 'information_schema') "
            f"AND LOWER(c.table_name) IN ({lower_literals}) "
            "ORDER BY c.table_name, c.ordinal_position"
        )
    elif cfg.dialect == "mysql":
        sql = (
            "SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name, "
            "COALESCE(COLUMN_COMMENT, '') AS comment "
            "FROM information_schema.COLUMNS "
            f"WHERE TABLE_SCHEMA = '{db_literal}' "
            f"AND LOWER(TABLE_NAME) IN ({lower_literals}) "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION"
        )
    elif cfg.dialect == "clickhouse":
        sql = (
            "SELECT table AS table_name, name AS column_name, "
            "COALESCE(comment, '') AS comment "
            "FROM system.columns "
            f"WHERE database = '{db_literal}' "
            f"AND lower(table) IN ({lower_literals}) "
            "ORDER BY table, position"
        )
    else:  # pragma: no cover - normalize_dialect 已兜底
        raise UnsupportedDialectError(f"不支持的数据源方言：{cfg.dialect}")

    pool = _get_pool(cfg)
    _, rows = pool.execute(sql, 10)
    result: dict[str, dict[str, str]] = {}
    for row in rows:
        table_name = str(row.get("table_name") or "").strip()
        column_name = str(row.get("column_name") or "").strip()
        if not table_name or not column_name:
            continue
        result.setdefault(table_name, {})[column_name] = str(
            row.get("comment") or ""
        ).strip()
    for base_name in requested:
        result.setdefault(base_name, {})
    for raw_text, base_name in alias_map.items():
        if raw_text not in result and base_name in result:
            result[raw_text] = result[base_name]
    _ = exact_literals
    return result


__all__ = [
    "DEFAULT_DATASOURCE_ID",
    "DatasourceConfig",
    "DatasourceError",
    "DatasourceNotFoundError",
    "UnsupportedDialectError",
    "SchemaInspectError",
    "ConnectionTestResult",
    "normalize_dialect",
    "load_datasource_config",
    "test_connection",
    "execute_readonly_query",
    "execute_ck_command",
    "inspect_object_schema",
    "get_table_column_comments",
    "invalidate_ds_pool",
    "invalidate_pool",
    "close_all_pools",
    "close_ds_pools",
    "get_cached_ds_ids",
]
