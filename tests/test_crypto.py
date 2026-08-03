from __future__ import annotations

import pytest
from cryptography.fernet import Fernet, InvalidToken

from app import crypto


@pytest.fixture(autouse=True)
def _clear_fernet_cache() -> None:
    crypto._fernet.cache_clear()


def test_roundtrip() -> None:
    ciphertext = crypto.encrypt("super-secret-refresh-token")
    assert isinstance(ciphertext, bytes)
    assert b"super-secret" not in ciphertext
    assert crypto.decrypt(ciphertext) == "super-secret-refresh-token"


def test_ciphertext_is_not_deterministic() -> None:
    assert crypto.encrypt("same") != crypto.encrypt("same")


def test_wrong_key_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    ciphertext = crypto.encrypt("token")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    crypto._fernet.cache_clear()
    from app.config import get_settings

    get_settings.cache_clear()
    with pytest.raises(InvalidToken):
        crypto.decrypt(ciphertext)


def test_generate_key_is_usable() -> None:
    assert len(Fernet(crypto.generate_key().encode())._signing_key) == 16
