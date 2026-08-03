"""Fernet wrapper for Jira token storage.

Tokens never touch the database in plaintext and are never logged.
"""

from __future__ import annotations

from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings

__all__ = ["InvalidToken", "decrypt", "encrypt", "generate_key"]


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    return Fernet(get_settings().encryption_key.get_secret_value().encode())


def encrypt(plaintext: str) -> bytes:
    """Encrypt a secret for storage in a BYTEA column."""
    return _fernet().encrypt(plaintext.encode())


def decrypt(ciphertext: bytes) -> str:
    """Decrypt a stored secret. Raises InvalidToken on a wrong/rotated key."""
    return _fernet().decrypt(ciphertext).decode()


def generate_key() -> str:
    """Generate a fresh ENCRYPTION_KEY value (base64, 32 bytes)."""
    return Fernet.generate_key().decode()
