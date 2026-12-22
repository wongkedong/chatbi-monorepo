"""确定性敏感列脱敏引擎（脱敏前置红线）。

支持规则：``NONE | PHONE | ID_CARD | NAME | EMAIL | HASH``。
- 严格在 ``cokecatalog`` 返回数据给前端与发送 ``rows_preview`` 给 ``cokeai`` 之前执行；
- 按语义字段 ``unmask_roles`` 与当前用户角色比对：命中明文角色返回明文，否则执行确定性脱敏；
- 相同输入始终得到相同脱敏结果（HASH 使用 SHA-256），无随机盐。
"""

from __future__ import annotations

import hashlib
from typing import Any

from app.security.auth import AuthUser, resolve_auth_user

MASKING_RULES = ("NONE", "PHONE", "ID_CARD", "NAME", "EMAIL", "HASH")


def _normalize_rule(rule: Any) -> str:
    text = str(rule or "NONE").strip().upper()
    return text if text in MASKING_RULES else "NONE"


def _mask_phone(text: str) -> str:
    if len(text) >= 7:
        return f"{text[:3]}{'*' * (len(text) - 7)}{text[-4:]}"
    return "*" * len(text)


def _mask_id_card(text: str) -> str:
    if len(text) >= 8:
        return f"{text[:4]}{'*' * (len(text) - 8)}{text[-4:]}"
    return "*" * len(text)


def _mask_name(text: str) -> str:
    if len(text) <= 1:
        return "*" * len(text)
    return f"{text[0]}{'*' * (len(text) - 1)}"


def _mask_email(text: str) -> str:
    if "@" in text:
        local, domain = text.split("@", 1)
        if not local:
            return f"***@{domain}"
        return f"{local[0]}***@{domain}"
    if len(text) <= 1:
        return "*" * len(text)
    return f"{text[0]}***"


def _mask_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_value(value: Any, rule: Any) -> Any:
    """对单个值执行确定性脱敏；None/空值原样返回，NONE 规则原样返回。"""
    normalized = _normalize_rule(rule)
    if normalized == "NONE" or value is None:
        return value
    text = str(value)
    if text == "":
        return value
    if normalized == "PHONE":
        return _mask_phone(text)
    if normalized == "ID_CARD":
        return _mask_id_card(text)
    if normalized == "NAME":
        return _mask_name(text)
    if normalized == "EMAIL":
        return _mask_email(text)
    if normalized == "HASH":
        return _mask_hash(text)
    return value


def _resolve_roles(user: AuthUser | dict[str, Any] | str) -> set[str]:
    if isinstance(user, AuthUser):
        roles = user.roles
    elif isinstance(user, dict):
        roles = user.get("roles") or []
    else:
        try:
            roles = resolve_auth_user(user).roles
        except Exception:  # noqa: BLE001 - 未知用户按无明文权限处理（Fail-Closed 脱敏）
            roles = []
    return {str(role).strip().upper() for role in roles if str(role).strip()}


def _normalize_role_list(value: Any) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        return {item.strip().upper() for item in value.split(",") if item.strip()}
    if isinstance(value, (list, tuple, set)):
        return {str(item).strip().upper() for item in value if str(item).strip()}
    return set()


def should_unmask(rule: Any, unmask_roles: Any, user: AuthUser | dict[str, Any] | str) -> bool:
    """判断当前用户角色是否命中明文允许角色（unmask_roles），ADMIN 默认明文可见。"""
    if _normalize_rule(rule) == "NONE":
        return True
    user_roles = _resolve_roles(user)
    if "ADMIN" in user_roles:
        return True
    allowed_roles = _normalize_role_list(unmask_roles)
    return bool(user_roles & allowed_roles)


def resolve_masked_columns(
    masking_specs: list[dict[str, Any]] | None,
    user: AuthUser | dict[str, Any] | str,
) -> list[str]:
    """返回当前用户本次查询实际需要脱敏的列名（保持 select 顺序）。"""
    masked: list[str] = []
    for spec in masking_specs or []:
        if not isinstance(spec, dict):
            continue
        column = str(spec.get("column") or "").strip()
        rule = _normalize_rule(spec.get("rule"))
        if not column or rule == "NONE":
            continue
        if should_unmask(rule, spec.get("unmask_roles"), user):
            continue
        if column not in masked:
            masked.append(column)
    return masked


def mask_rows(
    rows: list[dict[str, Any]],
    masking_specs: list[dict[str, Any]] | None,
    user: AuthUser | dict[str, Any] | str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """对结果行执行脱敏，返回 (脱敏后的行副本, 实际脱敏列名列表)。"""
    active_specs: list[tuple[str, str]] = []
    masked_columns: list[str] = []
    for spec in masking_specs or []:
        if not isinstance(spec, dict):
            continue
        column = str(spec.get("column") or "").strip()
        rule = _normalize_rule(spec.get("rule"))
        if not column or rule == "NONE":
            continue
        if should_unmask(rule, spec.get("unmask_roles"), user):
            continue
        active_specs.append((column, rule))
        if column not in masked_columns:
            masked_columns.append(column)

    if not active_specs:
        return [dict(row) for row in rows], []

    masked_rows: list[dict[str, Any]] = []
    for row in rows:
        new_row = dict(row)
        for column, rule in active_specs:
            if column in new_row:
                new_row[column] = mask_value(new_row[column], rule)
        masked_rows.append(new_row)
    return masked_rows, masked_columns


# 语义别名
apply_masking = mask_rows


__all__ = [
    "MASKING_RULES",
    "mask_value",
    "should_unmask",
    "resolve_masked_columns",
    "mask_rows",
    "apply_masking",
]
