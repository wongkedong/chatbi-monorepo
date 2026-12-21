"""数据源凭证加解密工具：基于 Fernet（MASTER_ENCRYPTION_KEY）。"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings


class CryptoError(ValueError):
    """凭证加解密异常（密钥非法、密文损坏或密钥不匹配）。"""


def _build_fernet(key: str | bytes | None = None) -> Fernet:
    """根据显式密钥或全局 MASTER_ENCRYPTION_KEY 构造 Fernet 实例。"""
    raw_key = key if key is not None else get_settings().MASTER_ENCRYPTION_KEY
    if isinstance(raw_key, str):
        raw_key = raw_key.encode("utf-8")
    if not raw_key:
        raise CryptoError("MASTER_ENCRYPTION_KEY 未配置，无法加解密数据源凭证")
    try:
        return Fernet(raw_key)
    except (ValueError, TypeError) as exc:
        raise CryptoError("MASTER_ENCRYPTION_KEY 不是合法的 Fernet 密钥") from exc


def encrypt_secret(plaintext: str, key: str | bytes | None = None) -> str:
    """将明文凭证加密为 Fernet 密文字符串。"""
    if not isinstance(plaintext, str):
        raise CryptoError("待加密凭证必须为字符串")
    token = _build_fernet(key).encrypt(plaintext.encode("utf-8"))
    return token.decode("ascii")


def decrypt_secret(ciphertext: str, key: str | bytes | None = None) -> str:
    """解密 Fernet 密文字符串为明文凭证。"""
    if not isinstance(ciphertext, str) or not ciphertext:
        raise CryptoError("密文不能为空")
    try:
        plain = _build_fernet(key).decrypt(ciphertext.encode("utf-8"))
    except InvalidToken as exc:
        raise CryptoError("凭证密文解密失败：密钥不匹配或密文已损坏") from exc
    except ValueError as exc:
        raise CryptoError("凭证密文格式非法") from exc
    return plain.decode("utf-8")


__all__ = ["CryptoError", "encrypt_secret", "decrypt_secret"]
