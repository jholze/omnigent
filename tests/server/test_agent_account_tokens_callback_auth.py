"""Regression tests for decrypt_callback_auth v1/v2 compatibility.

Covers:
- v1 record (prefix "v1:", AAD = account_id) accepted by new decrypt_callback_auth
- v1 record for a different account_id fails (wrong AAD)
- v2 record bound to URL A fails for URL B (URL binding enforced by v2 AAD)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

import pytest

_SECRET_ENV = "OMNIGENT_CHAT_AGENT_SECRET"
_TEST_SECRET = "test-callback-auth-secret"


def _make_key(secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), b"bot-push-callback-auth", hashlib.sha256).digest()


def _encrypt_v1(account_id: str, value: str, *, secret: str) -> str:
    """Reproduce the pre-PR-#251 encryption: prefix 'v1:', AAD = account_id only."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(12)
    sealed = AESGCM(_make_key(secret)).encrypt(nonce, value.encode("utf-8"), account_id.encode())
    return "v1:" + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")


@pytest.fixture(autouse=True)
def _set_agent_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_SECRET_ENV, _TEST_SECRET)


def test_v1_record_decrypts_successfully() -> None:
    """A v1-encrypted record is accepted and returns the original plaintext."""
    from omnigent.server.agent_account_tokens import decrypt_callback_auth

    account_id = "acct-simon-001"
    bearer = "Bearer legacy-secret-token"
    stored = _encrypt_v1(account_id, bearer, secret=_TEST_SECRET)
    assert stored.startswith("v1:")

    result = decrypt_callback_auth(
        account_id, stored, callback_url="https://hook.example.com/push"
    )
    assert result == bearer


def test_v1_record_wrong_account_id_fails() -> None:
    """A v1 record for account A cannot be used for account B."""
    from omnigent.server.agent_account_tokens import decrypt_callback_auth

    stored = _encrypt_v1("acct-simon-001", "Bearer token", secret=_TEST_SECRET)

    result = decrypt_callback_auth(
        "acct-other-999", stored, callback_url="https://hook.example.com/push"
    )
    assert result is None


def test_v2_record_wrong_url_fails() -> None:
    """A v2 record bound to URL A cannot be used for URL B."""
    from omnigent.server.agent_account_tokens import decrypt_callback_auth, encrypt_callback_auth

    account_id = "acct-simon-001"
    url_a = "https://hook-a.example.com/push"
    url_b = "https://hook-b.example.com/push"
    bearer = "Bearer new-secret-token"

    stored = encrypt_callback_auth(account_id, bearer, callback_url=url_a)
    assert stored.startswith("v2:")

    assert decrypt_callback_auth(account_id, stored, callback_url=url_a) == bearer
    assert decrypt_callback_auth(account_id, stored, callback_url=url_b) is None


def test_decrypt_none_returns_none() -> None:
    from omnigent.server.agent_account_tokens import decrypt_callback_auth

    assert decrypt_callback_auth("acct-x", None, callback_url="https://example.com") is None


def test_decrypt_empty_string_returns_none() -> None:
    from omnigent.server.agent_account_tokens import decrypt_callback_auth

    assert decrypt_callback_auth("acct-x", "", callback_url="https://example.com") is None


def test_decrypt_unknown_prefix_returns_none() -> None:
    from omnigent.server.agent_account_tokens import decrypt_callback_auth

    result = decrypt_callback_auth("acct-x", "v3:garbage", callback_url="https://example.com")
    assert result is None


def test_encrypt_produces_v2_prefix() -> None:
    """encrypt_callback_auth always writes v2."""
    from omnigent.server.agent_account_tokens import encrypt_callback_auth

    result = encrypt_callback_auth("acct-x", "Bearer tok", callback_url="https://example.com/h")
    assert result.startswith("v2:")
