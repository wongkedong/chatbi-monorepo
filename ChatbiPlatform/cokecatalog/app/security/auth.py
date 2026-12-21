"""JWT / SSO 鉴权模块：内置演示身份、HS256 签发与 OIDC JWKS 验签。

- ``AUTH_MODE=mock_sso``：本地使用 ``JWT_SECRET_KEY`` 签发 HS256 JWT；
- ``AUTH_MODE=oidc``：使用 ``OIDC_JWKS_URL`` 拉取公钥验签；
- 所有 ``/api/v1/*`` 请求通过 ``get_current_user`` 依赖解析 Bearer Token；
- 写接口与审计接口通过 ``require_roles(["ADMIN"])`` 做角色校验。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import jwt
from fastapi import Depends, Header, HTTPException
from jwt import PyJWKClient
from pydantic import BaseModel, Field, model_validator

from app.config import get_settings


class AuthError(ValueError):
    """鉴权配置或令牌解析异常。"""


class UnknownUserError(AuthError, LookupError):
    """未知演示账号。"""


class TokenValidationError(AuthError):
    """JWT 校验失败（签名错误、过期或格式非法）。"""


class AuthUser(BaseModel):
    """鉴权后的当前用户上下文（供 RLS/Masking 使用 attributes 与 roles）。"""

    user_id: str
    username: str = ""
    display_name: str = ""
    roles: list[str] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)
    description: str = ""

    @model_validator(mode="after")
    def _fill_defaults(self) -> "AuthUser":
        if not self.username:
            self.username = self.user_id
        if not self.display_name:
            self.display_name = self.user_id
        return self

    def has_role(self, *roles: str) -> bool:
        owned = {str(role).strip().upper() for role in self.roles if str(role).strip()}
        wanted = {str(role).strip().upper() for role in roles if str(role).strip()}
        return bool(owned & wanted)

    def role_scope(self) -> str:
        return ",".join(sorted({str(role).strip().upper() for role in self.roles if str(role).strip()}))


def _build_demo_users() -> dict[str, AuthUser]:
    """内置 4 个企业演示账号（含 JWT attributes 多维度权限属性）。"""
    return {
        "admin": AuthUser(
            user_id="admin",
            username="admin",
            display_name="系统管理员(全量)",
            roles=["ADMIN"],
            attributes={},
            description="全量数据权限、明文可见、元数据后台与审计写权限",
        ),
        "mgr_a": AuthUser(
            user_id="mgr_a",
            username="mgr_a",
            display_name="基金经理A(仅4只产品)",
            roles=["FUND_MANAGER"],
            attributes={
                "manager": "MGR_A",
                "desk": "DESK_A",
                "dept": "DEPT_CREDIT",
                "allowed_manager_ids": ["MGR_A"],
                "allowed_desk_ids": ["DESK_A"],
                "allowed_dept_codes": ["DEPT_CREDIT"],
            },
            description="基金经理A：受 RLS 行级隔离与敏感列脱敏约束，无元数据写权限",
        ),
        "mgr_b": AuthUser(
            user_id="mgr_b",
            username="mgr_b",
            display_name="基金经理B(仅2只产品)",
            roles=["FUND_MANAGER"],
            attributes={
                "manager": "MGR_B",
                "desk": "DESK_B",
                "dept": "DEPT_MARKET",
                "allowed_manager_ids": ["MGR_B"],
                "allowed_desk_ids": ["DESK_B"],
                "allowed_dept_codes": ["DEPT_MARKET"],
            },
            description="基金经理B：受 RLS 行级隔离与敏感列脱敏约束，无元数据写权限",
        ),
        "compliance_01": AuthUser(
            user_id="compliance_01",
            username="compliance_01",
            display_name="合规官(跨部门明文)",
            roles=["COMPLIANCE_OFFICER"],
            attributes={
                "dept": ["DEPT_CREDIT", "DEPT_MARKET"],
                "allowed_dept_codes": ["DEPT_CREDIT", "DEPT_MARKET"],
            },
            description="合规官：受部门 RLS 约束，但具备敏感字段明文查看权限",
        ),
    }


DEMO_USERS: dict[str, AuthUser] = _build_demo_users()


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: AuthUser


def list_demo_users() -> list[AuthUser]:
    """返回全部演示账号副本（供登录页展示，不含任何密钥信息）。"""
    return [user.model_copy(deep=True) for user in DEMO_USERS.values()]


def get_demo_user(user_id: str) -> AuthUser | None:
    """按 user_id 获取演示账号副本。"""
    user = DEMO_USERS.get(str(user_id or "").strip())
    return user.model_copy(deep=True) if user is not None else None


def resolve_auth_user(user: AuthUser | dict[str, Any] | str) -> AuthUser:
    """将 AuthUser / 字典 / 演示账号字符串统一解析为 AuthUser。"""
    if isinstance(user, AuthUser):
        return user
    if isinstance(user, dict):
        return AuthUser.model_validate(user)
    user_id = str(user or "").strip()
    demo = DEMO_USERS.get(user_id)
    if demo is None:
        raise UnknownUserError(f"未知用户身份：{user_id!r}")
    return demo.model_copy(deep=True)


def _jwt_secret() -> str:
    secret = get_settings().JWT_SECRET_KEY
    if not secret:
        raise AuthError("JWT_SECRET_KEY 未配置")
    return secret


def create_access_token(
    user: AuthUser | str | dict[str, Any],
    *,
    expires_minutes: int | None = None,
) -> str:
    """签发 HS256 JWT（claims 含 sub / roles / attributes）。"""
    settings = get_settings()
    auth_user = resolve_auth_user(user)
    minutes = int(expires_minutes or settings.JWT_EXPIRE_MINUTES or 480)
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": auth_user.user_id,
        "username": auth_user.username,
        "name": auth_user.display_name,
        "roles": list(auth_user.roles),
        "attributes": dict(auth_user.attributes),
        "iat": now,
        "exp": now + timedelta(minutes=minutes),
        "iss": "chatbi-mock-sso",
    }
    return jwt.encode(payload, _jwt_secret(), algorithm="HS256")


def issue_token_for_user_id(
    user_id: str, *, expires_minutes: int | None = None
) -> str:
    """按演示账号 user_id 直接签发 JWT（登录接口/测试夹具使用）。"""
    user = get_demo_user(user_id)
    if user is None:
        raise UnknownUserError(f"未知用户身份：{user_id!r}")
    return create_access_token(user, expires_minutes=expires_minutes)


_JWKS_CLIENTS: dict[str, PyJWKClient] = {}


def _resolve_oidc_user(payload: dict[str, Any]) -> AuthUser:
    user_id = str(
        payload.get("sub")
        or payload.get("user_id")
        or payload.get("preferred_username")
        or payload.get("email")
        or ""
    ).strip()
    if not user_id:
        raise TokenValidationError("OIDC Token 缺少 sub 用户标识")

    roles_raw: Any = payload.get("roles")
    if roles_raw is None:
        roles_raw = payload.get("groups")
    if roles_raw is None and isinstance(payload.get("realm_access"), dict):
        roles_raw = payload["realm_access"].get("roles")
    if isinstance(roles_raw, str):
        roles = [roles_raw]
    elif isinstance(roles_raw, (list, tuple, set)):
        roles = [str(role) for role in roles_raw if str(role).strip()]
    else:
        roles = []

    attributes = payload.get("attributes")
    attributes_dict = dict(attributes) if isinstance(attributes, dict) else {}
    # 兼容 IdP 将权限属性平铺在顶层 claims 的场景
    for key, value in payload.items():
        if key.startswith("allowed_") and key not in attributes_dict:
            attributes_dict[key] = value
    return AuthUser(
        user_id=user_id,
        username=str(payload.get("preferred_username") or user_id),
        display_name=str(
            payload.get("name") or payload.get("preferred_username") or user_id
        ),
        roles=roles,
        attributes=attributes_dict,
        description="OIDC 登录用户",
    )


def decode_access_token(token: str) -> AuthUser:
    """校验 JWT 并还原 AuthUser（支持 mock_sso 与 oidc 双模式）。"""
    raw_token = str(token or "").strip()
    if not raw_token:
        raise TokenValidationError("JWT Token 不能为空")
    settings = get_settings()
    mode = str(settings.AUTH_MODE or "mock_sso").strip().lower()

    try:
        if mode == "mock_sso":
            payload = jwt.decode(
                raw_token,
                _jwt_secret(),
                algorithms=["HS256"],
                issuer="chatbi-mock-sso",
                options={"require": ["sub", "exp"]},
            )
            return AuthUser(
                user_id=str(payload.get("sub") or ""),
                username=str(payload.get("username") or payload.get("sub") or ""),
                display_name=str(payload.get("name") or payload.get("sub") or ""),
                roles=[str(role) for role in (payload.get("roles") or [])],
                attributes=dict(payload.get("attributes") or {}),
                description="Mock-SSO 登录用户",
            )

        if mode == "oidc":
            jwks_url = str(settings.OIDC_JWKS_URL or "").strip()
            if not jwks_url:
                raise AuthError("AUTH_MODE=oidc 时必须配置 OIDC_JWKS_URL")
            client = _JWKS_CLIENTS.get(jwks_url)
            if client is None:
                client = PyJWKClient(jwks_url, cache_keys=True)
                _JWKS_CLIENTS[jwks_url] = client
            signing_key = client.get_signing_key_from_jwt(raw_token)
            decode_kwargs: dict[str, Any] = {
                "algorithms": ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512"],
                "options": {"verify_aud": bool(settings.OIDC_AUDIENCE)},
            }
            if settings.OIDC_ISSUER:
                decode_kwargs["issuer"] = settings.OIDC_ISSUER
            if settings.OIDC_AUDIENCE:
                decode_kwargs["audience"] = settings.OIDC_AUDIENCE
            payload = jwt.decode(raw_token, signing_key.key, **decode_kwargs)
            return _resolve_oidc_user(payload)

        raise AuthError(f"不支持的 AUTH_MODE：{settings.AUTH_MODE!r}")
    except TokenValidationError:
        raise
    except AuthError:
        raise
    except jwt.ExpiredSignatureError as exc:
        raise TokenValidationError("JWT Token 已过期") from exc
    except jwt.InvalidTokenError as exc:
        raise TokenValidationError(f"JWT Token 无效：{exc}") from exc
    except Exception as exc:  # noqa: BLE001 - JWKS 拉取/解析异常统一转为鉴权失败
        raise TokenValidationError(f"OIDC Token 校验失败：{exc}") from exc


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> AuthUser:
    """FastAPI 依赖：解析 ``Authorization: Bearer <token>`` 并返回当前用户。"""
    if not authorization or not str(authorization).strip():
        raise _unauthorized("缺少 Authorization: Bearer <token> 请求头")
    scheme, _, token = str(authorization).strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("Authorization 请求头格式必须为 Bearer <token>")
    try:
        return decode_access_token(token.strip())
    except AuthError as exc:
        raise _unauthorized(str(exc)) from exc


def require_roles(required_roles: list[str] | tuple[str, ...]) -> Callable[..., AuthUser]:
    """生成 FastAPI 角色门禁依赖：缺少任意要求角色时返回 403。"""
    wanted = [str(role).strip().upper() for role in required_roles if str(role).strip()]
    if not wanted:
        raise ValueError("require_roles 至少需要指定一个角色")

    def _dependency(current_user: AuthUser = Depends(get_current_user)) -> AuthUser:
        if not current_user.has_role(*wanted):
            role_name = "、".join(wanted)
            raise HTTPException(
                status_code=403,
                detail=f"权限不足：需要角色 {role_name}，当前角色 {current_user.role_scope() or 'NONE'}",
            )
        return current_user

    return _dependency


require_admin = require_roles(["ADMIN"])


def build_auth_headers(
    user_id: str = "admin",
    *,
    roles: list[str] | None = None,
    attributes: dict[str, Any] | None = None,
    username: str | None = None,
    display_name: str | None = None,
) -> dict[str, str]:
    """构造 ``Authorization: Bearer <token>`` 请求头（测试夹具与本地调试使用）。"""
    base = get_demo_user(user_id)
    if base is None:
        base = AuthUser(
            user_id=user_id,
            username=username or user_id,
            display_name=display_name or user_id,
            roles=[],
            attributes={},
            description="自定义测试用户",
        )
    else:
        if username:
            base.username = username
        if display_name:
            base.display_name = display_name
    if roles is not None:
        base.roles = [str(role) for role in roles]
    if attributes is not None:
        base.attributes = dict(attributes)
    return {"Authorization": f"Bearer {create_access_token(base)}"}


__all__ = [
    "AuthUser",
    "AuthError",
    "UnknownUserError",
    "TokenValidationError",
    "DEMO_USERS",
    "TokenResponse",
    "list_demo_users",
    "get_demo_user",
    "resolve_auth_user",
    "create_access_token",
    "issue_token_for_user_id",
    "decode_access_token",
    "get_current_user",
    "require_roles",
    "require_admin",
    "build_auth_headers",
]
