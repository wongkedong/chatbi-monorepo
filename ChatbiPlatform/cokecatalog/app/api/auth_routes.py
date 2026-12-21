"""SSO 认证路由：Mock-SSO 演示账号列表、登录签发 JWT 与当前用户信息。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.config import get_settings
from app.security.auth import (
    AuthUser,
    TokenResponse,
    create_access_token,
    get_current_user,
    get_demo_user,
    list_demo_users,
)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class MockLoginRequest(BaseModel):
    user_id: str | None = None
    username: str | None = None


@router.get("/sso/users", response_model=list[AuthUser])
def get_sso_users() -> list[AuthUser]:
    """展示内置 4 个企业演示身份（公开接口，供登录页选择）。"""
    return list_demo_users()


@router.post("/sso/mock-login", response_model=TokenResponse)
def mock_login(payload: MockLoginRequest) -> TokenResponse:
    """Mock-SSO 登录：按演示账号 user_id 签发 HS256 JWT。"""
    settings = get_settings()
    if str(settings.AUTH_MODE or "mock_sso").strip().lower() != "mock_sso":
        raise HTTPException(status_code=400, detail="当前 AUTH_MODE 不支持 Mock-SSO 登录")
    user_id = str(payload.user_id or payload.username or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="必须提供 user_id 或 username")
    user = get_demo_user(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail=f"演示账号不存在：{user_id}")
    token = create_access_token(user)
    expires_in = int(settings.JWT_EXPIRE_MINUTES) * 60
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        expires_in=expires_in,
        user=user,
    )


@router.get("/me", response_model=AuthUser)
def get_me(current_user: AuthUser = Depends(get_current_user)) -> AuthUser:
    """返回当前 Bearer Token 对应的用户信息、角色与权限属性。"""
    return current_user
