"""PostgreSQL 双连接池管理。

- ``meta_pool``：``meta_app`` 读写 ``chatbi_meta``
- ``wh_ro_pool``：``wh_readonly`` 只读 ``chatbi_warehouse``

连接池采用惰性创建，调用方通过 ``get_*_conn`` 借出连接，使用后必须 ``conn.close()``
归还连接池；应用关闭时调用 ``close_pools()`` 释放全部连接。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_POOL_LOCK = threading.Lock()
_META_POOL: ConnectionPool[Any] | None = None
_WH_RO_POOL: ConnectionPool[Any] | None = None


def _build_conninfo(
    settings: Settings,
    *,
    dbname: str,
    user: str,
    password: str,
) -> str:
    return make_conninfo(
        host=settings.POSTGRES_HOST,
        port=settings.POSTGRES_PORT,
        dbname=dbname,
        user=user,
        password=password,
    )


def _meta_conninfo(settings: Settings) -> str:
    return _build_conninfo(
        settings,
        dbname=settings.META_DB_NAME,
        user=settings.META_DB_USER,
        password=settings.META_DB_PASSWORD,
    )


def _wh_ro_conninfo(settings: Settings) -> str:
    return _build_conninfo(
        settings,
        dbname=settings.WH_DB_NAME,
        user=settings.WH_RO_USER,
        password=settings.WH_RO_PASSWORD,
    )


def _new_pool(conninfo: str, name: str, settings: Settings) -> ConnectionPool[Any]:
    pool = ConnectionPool(
        conninfo=conninfo,
        min_size=0,
        max_size=max(1, settings.DB_POOL_MAX_SIZE),
        open=False,
        name=name,
        kwargs={"row_factory": dict_row},
    )
    pool.open(wait=False)
    return pool


def _get_meta_pool() -> ConnectionPool[Any]:
    global _META_POOL
    with _POOL_LOCK:
        if _META_POOL is None:
            _META_POOL = _new_pool(_meta_conninfo(get_settings()), "meta_pool", get_settings())
        return _META_POOL


def _get_wh_ro_pool() -> ConnectionPool[Any]:
    global _WH_RO_POOL
    with _POOL_LOCK:
        if _WH_RO_POOL is None:
            settings = get_settings()
            _WH_RO_POOL = _new_pool(_wh_ro_conninfo(settings), "wh_ro_pool", settings)
        return _WH_RO_POOL


class PooledConnection:
    """连接池连接代理：``close()`` 等价于归还连接池，兼容现有 ``try/finally: conn.close()`` 用法。"""

    def __init__(self, conn: psycopg.Connection[Any], pool: ConnectionPool[Any]) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_pool", pool)
        object.__setattr__(self, "_closed", False)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._conn, item)

    def __setattr__(self, key: str, value: Any) -> None:
        setattr(self._conn, key, value)

    def __enter__(self) -> "PooledConnection":
        self._conn.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        try:
            return self._conn.__exit__(exc_type, exc, tb)
        finally:
            self.close()

    def close(self) -> None:
        if not self._closed:
            object.__setattr__(self, "_closed", True)
            try:
                if not self._conn.closed:
                    # 归还前结束未提交事务，避免连接池 reset 长时间等待
                    self._conn.rollback()
            except Exception:  # noqa: BLE001 - 连接已损坏时由连接池丢弃
                logger.debug("归还连接前回滚失败", exc_info=True)
            finally:
                self._pool.putconn(self._conn)


def get_meta_conn(settings: Settings | None = None) -> Any:
    """从 ``meta_pool`` 借出 chatbi_meta 读写连接（meta_app）。

    返回的代理对象在调用 ``close()`` 时归还连接池。
    """
    if settings is not None:
        return psycopg.connect(_meta_conninfo(settings), row_factory=dict_row)
    pool = _get_meta_pool()
    return PooledConnection(pool.getconn(), pool)


def get_warehouse_ro_conn(settings: Settings | None = None) -> Any:
    """从 ``wh_ro_pool`` 借出 chatbi_warehouse 只读连接（wh_readonly）。

    权限隔离由 PostgreSQL 角色授权保证，任何写操作抛出
    ``psycopg.errors.InsufficientPrivilege``。
    """
    if settings is not None:
        return psycopg.connect(_wh_ro_conninfo(settings), row_factory=dict_row)
    pool = _get_wh_ro_pool()
    return PooledConnection(pool.getconn(), pool)


def get_warehouse_admin_conn(settings: Settings | None = None) -> psycopg.Connection[Any]:
    """获取 chatbi_warehouse 管理与灌数直连连接（默认复用 POSTGRES_USER）。"""
    settings = settings or get_settings()
    conninfo = _build_conninfo(
        settings,
        dbname=settings.WH_DB_NAME,
        user=settings.wh_admin_user,
        password=settings.wh_admin_password,
    )
    return psycopg.connect(conninfo, row_factory=dict_row)


def close_pools() -> None:
    """关闭并重置双连接池（应用 shutdown / 测试清理时调用）。"""
    global _META_POOL, _WH_RO_POOL
    with _POOL_LOCK:
        pools = [pool for pool in (_META_POOL, _WH_RO_POOL) if pool is not None]
        _META_POOL = None
        _WH_RO_POOL = None
    for pool in pools:
        try:
            pool.close()
        except Exception:  # noqa: BLE001 - 关闭阶段容错
            logger.warning("关闭 PostgreSQL 连接池失败", exc_info=True)
