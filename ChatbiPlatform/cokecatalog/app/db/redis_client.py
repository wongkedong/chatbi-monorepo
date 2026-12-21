"""Redis 会话状态与热点查询结果缓存底层封装。

- 会话：24 小时滑动 TTL，``chatbi:session:{session_id}`` 存完整 JSON，
  ``chatbi:user:sessions:{user_id}`` 有序集合维护用户会话列表；
- 缓存：按 ``sha256(user_id + role_scope + normalized_dsl_json)`` 缓存确定性结果，
  TTL 60 秒；元数据变更时通过 ``clear_result_cache`` 清空。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any

import redis

from app.config import get_settings

SESSION_TTL_SECONDS = 24 * 60 * 60
RESULT_CACHE_TTL_SECONDS = 60
_SESSION_KEY_PREFIX = "chatbi:session:"
_USER_SESSIONS_PREFIX = "chatbi:user:sessions:"
_RESULT_CACHE_PREFIX = "chatbi:cache:result:"

_CLIENT_LOCK = threading.Lock()
_REDIS_CLIENT: redis.Redis | None = None


class RedisClientError(RuntimeError):
    """Redis 访问异常。"""


def get_redis() -> redis.Redis:
    """返回全局惰性初始化的 Redis 客户端。"""
    global _REDIS_CLIENT
    with _CLIENT_LOCK:
        if _REDIS_CLIENT is None:
            settings = get_settings()
            _REDIS_CLIENT = redis.Redis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=3,
                socket_timeout=5,
            )
        return _REDIS_CLIENT


def reset_redis_client() -> None:
    """关闭并重置 Redis 客户端（测试/应用关闭使用）。"""
    global _REDIS_CLIENT
    with _CLIENT_LOCK:
        client = _REDIS_CLIENT
        _REDIS_CLIENT = None
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def ping() -> bool:
    try:
        return bool(get_redis().ping())
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"Redis 连接失败：{exc}") from exc


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _session_key(session_id: str) -> str:
    return f"{_SESSION_KEY_PREFIX}{session_id}"


def _user_sessions_key(user_id: str) -> str:
    return f"{_USER_SESSIONS_PREFIX}{user_id}"


def save_session(session: dict[str, Any], ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
    """保存会话 JSON 并刷新 24h 滑动 TTL 与用户会话索引。"""
    session_id = str(session.get("session_id") or "")
    user_id = str(session.get("user_id") or "")
    if not session_id or not user_id:
        raise RedisClientError("session 缺少 session_id 或 user_id")
    ttl = max(1, int(ttl_seconds))
    now_score = time.time()
    try:
        pipe = get_redis().pipeline()
        pipe.set(_session_key(session_id), _json_dumps(session), ex=ttl)
        pipe.zadd(_user_sessions_key(user_id), {session_id: now_score})
        pipe.expire(_user_sessions_key(user_id), ttl)
        pipe.execute()
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"保存会话失败：{exc}") from exc


def load_session(
    session_id: str, *, touch: bool = True, ttl_seconds: int = SESSION_TTL_SECONDS
) -> dict[str, Any] | None:
    """读取会话并滑动刷新 TTL。"""
    if not session_id:
        return None
    try:
        client = get_redis()
        raw = client.get(_session_key(session_id))
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        if touch:
            ttl = max(1, int(ttl_seconds))
            pipe = client.pipeline()
            pipe.expire(_session_key(session_id), ttl)
            user_id = str(data.get("user_id") or "")
            if user_id:
                pipe.expire(_user_sessions_key(user_id), ttl)
            pipe.execute()
        return data
    except RedisClientError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"读取会话失败：{exc}") from exc


def delete_session(session_id: str, user_id: str | None = None) -> None:
    try:
        client = get_redis()
        client.delete(_session_key(session_id))
        if user_id:
            client.zrem(_user_sessions_key(user_id), session_id)
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"删除会话失败：{exc}") from exc


def list_user_session_ids(user_id: str) -> list[str]:
    """返回用户会话 ID 列表（最近更新优先）。"""
    try:
        client = get_redis()
        ids = client.zrevrange(_user_sessions_key(user_id), 0, -1)
        if ids:
            client.expire(_user_sessions_key(user_id), SESSION_TTL_SECONDS)
        return [str(item) for item in ids]
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"读取用户会话列表失败：{exc}") from exc


# ---------------------------------------------------------------------------
# 热点查询结果缓存（TTL 60s）
# ---------------------------------------------------------------------------


def build_result_cache_key(
    user_id: str, role_scope: str, dsl_json: dict[str, Any] | str | None
) -> str:
    """按 ``hash(user_id + role_scope + normalized_dsl_json)`` 生成缓存键。"""
    if isinstance(dsl_json, str):
        try:
            normalized_obj = json.loads(dsl_json)
            normalized = _json_dumps(normalized_obj)
        except json.JSONDecodeError:
            normalized = dsl_json
    else:
        normalized = _json_dumps(dsl_json or {})
    raw = f"{user_id}|{role_scope}|{normalized}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"{_RESULT_CACHE_PREFIX}{digest}"


def get_cached_result(cache_key: str) -> dict[str, Any] | None:
    try:
        raw = get_redis().get(cache_key)
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"读取查询缓存失败：{exc}") from exc
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def set_cached_result(
    cache_key: str,
    payload: dict[str, Any],
    ttl_seconds: int = RESULT_CACHE_TTL_SECONDS,
) -> None:
    try:
        get_redis().set(
            cache_key, _json_dumps(payload), ex=max(1, int(ttl_seconds))
        )
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"写入查询缓存失败：{exc}") from exc


def delete_cached_result(cache_key: str) -> None:
    try:
        get_redis().delete(cache_key)
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"删除查询缓存失败：{exc}") from exc


def clear_result_cache() -> int:
    """清除全部热点查询结果缓存（元数据变更时调用），返回删除键数量。"""
    try:
        client = get_redis()
        keys = list(client.scan_iter(match=f"{_RESULT_CACHE_PREFIX}*", count=500))
        if not keys:
            return 0
        return int(client.delete(*keys))
    except Exception as exc:  # noqa: BLE001
        raise RedisClientError(f"清空查询缓存失败：{exc}") from exc


__all__ = [
    "SESSION_TTL_SECONDS",
    "RESULT_CACHE_TTL_SECONDS",
    "RedisClientError",
    "get_redis",
    "reset_redis_client",
    "ping",
    "save_session",
    "load_session",
    "delete_session",
    "list_user_session_ids",
    "build_result_cache_key",
    "get_cached_result",
    "set_cached_result",
    "delete_cached_result",
    "clear_result_cache",
]
