"""Agent-account bearer tokens.

Tokens are ``ogc_`` plus 256 bits of randomness. Only
``HMAC-SHA256(OMNIGENT_CHAT_AGENT_SECRET, token)`` is stored. The raw token
is returned once, at create or rotate. Without the env secret, account
creation is refused and an ``ogc_`` bearer cannot be verified.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import socket
from urllib.parse import urlsplit

_TOKEN_PREFIX = "ogc_"
_TOKEN_PREFIX_CHARS = 8
_SECRET_ENV = "OMNIGENT_CHAT_AGENT_SECRET"
_AGENT_PATH_PREFIXES = ("/mcp", "/v1/chat")


def agent_account_secret() -> str | None:
    """Return ``OMNIGENT_CHAT_AGENT_SECRET``, or ``None`` when it is unset."""
    raw = os.environ.get(_SECRET_ENV, "").strip()
    return raw or None


_LIMIT_ENV = "OMNIGENT_AGENT_ACCOUNT_LIMIT"
DEFAULT_AGENT_ACCOUNT_LIMIT = 5
_MAX_AGENT_ACCOUNT_LIMIT = 100


def agent_account_limit() -> int:
    """Return the active-agent-account limit per owner.

    Reads ``OMNIGENT_AGENT_ACCOUNT_LIMIT`` from the process environment on
    every call, so the server and the ``omnigent admin`` CLI each honor their
    own environment. Unset, non-integer, or non-positive values fall back to the default
    of 5; values above 100 are capped. A typo never makes the limit unbounded.
    """
    raw = os.environ.get(_LIMIT_ENV, "").strip()
    if not raw:
        return DEFAULT_AGENT_ACCOUNT_LIMIT
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_AGENT_ACCOUNT_LIMIT
    if value <= 0:
        return DEFAULT_AGENT_ACCOUNT_LIMIT
    return min(value, _MAX_AGENT_ACCOUNT_LIMIT)


def agent_token_path_allowed(path: str) -> bool:
    """Whether an ``ogc_`` token may authenticate *path*.

    Allowed paths are ``/mcp`` and ``/v1/chat`` plus their subpaths. Every
    other path fails closed, including ``/v1/sessions``.
    """
    return any(path == prefix or path.startswith(prefix + "/") for prefix in _AGENT_PATH_PREFIXES)


def is_agent_token(token: str) -> bool:
    """Whether *token* uses the agent-account prefix."""
    return token.startswith(_TOKEN_PREFIX)


def hash_agent_token(token: str) -> str | None:
    """Return the HMAC-SHA256 hex digest stored for *token*.

    :returns: ``None`` when ``OMNIGENT_CHAT_AGENT_SECRET`` is unset, so an
        ``ogc_`` bearer fails closed instead of matching a weaker digest.
    """
    secret = agent_account_secret()
    if secret is None:
        return None
    digest = hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256)
    return digest.hexdigest()


def derive_webhook_secret(account_id: str, secret_version: int) -> str:
    """Derive the webhook signing secret shown once at create or rotate.

    The value is not stored. It is ``HMAC-SHA256`` of
    ``chat-webhook:<account_id>:<secret_version>``.
    """
    secret = agent_account_secret()
    if secret is None:
        raise RuntimeError("OMNIGENT_CHAT_AGENT_SECRET is not set")
    material = f"chat-webhook:{account_id}:{secret_version}".encode()
    return hmac.new(secret.encode("utf-8"), material, hashlib.sha256).hexdigest()


def derive_push_secret(account_id: str, push_secret_version: int) -> str:
    """Derive the bot-push signing secret (ADR-0012). Only the version is stored.

    Separate from :func:`derive_webhook_secret` so a push-secret rotation does
    not touch the token, and a token rotation does not change the push secret.
    """
    secret = agent_account_secret()
    if secret is None:
        raise RuntimeError("OMNIGENT_CHAT_AGENT_SECRET is not set")
    material = f"bot-push:{account_id}:{push_secret_version}".encode()
    return hmac.new(secret.encode("utf-8"), material, hashlib.sha256).hexdigest()


_CALLBACK_AUTH_PREFIX = "v2:"
_CALLBACK_AUTH_PREFIX_V1 = "v1:"


def _callback_auth_key() -> bytes:
    secret = agent_account_secret()
    if secret is None:
        raise RuntimeError("OMNIGENT_CHAT_AGENT_SECRET is not set")
    return hmac.new(secret.encode("utf-8"), b"bot-push-callback-auth", hashlib.sha256).digest()


def _callback_auth_context(account_id: str, callback_url: str) -> bytes:
    return f"{account_id}\0{callback_url}".encode()


def encrypt_callback_auth(account_id: str, value: str, *, callback_url: str) -> str:
    """Encrypt a callback Bearer value bound to the account and destination URL.

    :raises RuntimeError: When the server secret or ``cryptography`` is missing.
    """
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError("cryptography is not installed") from exc

    nonce = secrets.token_bytes(12)
    sealed = AESGCM(_callback_auth_key()).encrypt(
        nonce, value.encode("utf-8"), _callback_auth_context(account_id, callback_url)
    )
    return _CALLBACK_AUTH_PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")


def decrypt_callback_auth(account_id: str, stored: str | None, *, callback_url: str) -> str | None:
    """Return the callback Bearer value, or ``None`` when absent or unreadable.

    Accepts both v2 records (AAD = account_id + NUL + callback_url) and legacy
    v1 records written before PR #251 (AAD = account_id only).  New writes are
    always v2.  A v1 record is scoped only to the account; callers enforce URL
    binding by passing ``account.webhook_url`` and by clearing ``callback_auth``
    whenever the webhook URL changes (see ``BotPushStore.set_callback``).
    """
    if not stored:
        return None
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        return None

    if stored.startswith(_CALLBACK_AUTH_PREFIX):
        aad = _callback_auth_context(account_id, callback_url)
        payload = stored[len(_CALLBACK_AUTH_PREFIX) :]
    elif stored.startswith(_CALLBACK_AUTH_PREFIX_V1):
        # Legacy records were encrypted with AAD = account_id only.
        aad = account_id.encode()
        payload = stored[len(_CALLBACK_AUTH_PREFIX_V1) :]
    else:
        return None

    try:
        raw = base64.urlsafe_b64decode(payload)
        plain = AESGCM(_callback_auth_key()).decrypt(raw[:12], raw[12:], aad)
    except (InvalidTag, ValueError, RuntimeError):
        return None
    return plain.decode("utf-8")


def mint_agent_token() -> tuple[str, str, str]:
    """Mint a raw token and the values stored beside it.

    :returns: ``(raw_token, token_hash, token_prefix)``.
    :raises RuntimeError: When the HMAC secret is unset.
    """
    if agent_account_secret() is None:
        raise RuntimeError("OMNIGENT_CHAT_AGENT_SECRET is not set")
    raw = _TOKEN_PREFIX + secrets.token_urlsafe(32)
    prefix = raw[len(_TOKEN_PREFIX) : len(_TOKEN_PREFIX) + _TOKEN_PREFIX_CHARS]
    digest = hash_agent_token(raw)
    if digest is None:
        raise RuntimeError("OMNIGENT_CHAT_AGENT_SECRET is not set")
    return raw, digest, prefix


def webhook_host(url: str, *, allow_http: bool = False) -> str | None:
    """Read the hostname of a syntactically valid callback URL."""
    if len(url) > 2048 or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    schemes = ("https", "http") if allow_http else ("https",)
    if (
        parsed.scheme not in schemes
        or parsed.username is not None
        or parsed.fragment
        or port == 0
        or "\\" in url
    ):
        return None
    return parsed.hostname


def webhook_url_rejected(url: str) -> bool:
    """Whether *url* fails the agent-account webhook rule.

    The scheme must be ``https``. A host that resolves to a loopback, private,
    link-local, or other non-public address is rejected. A hostname that does
    not resolve is not an internal address yet, so creation allows it.
    """
    host = webhook_host(url)
    if not host:
        return True
    from omnigent.util.ssrf import host_is_internal

    try:
        ipaddress.ip_address(host)
    except ValueError:
        literal = False
    else:
        literal = True
    if literal:
        return host_is_internal(host)
    try:
        socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return host_is_internal(host)


def consume_mcp_request(principal_id: str, *, now: float | None = None) -> int | None:
    """Consume one combined agent-account request. See :mod:`chat_rate_limit`."""
    from omnigent.server.chat_rate_limit import consume_agent_request

    return consume_agent_request(principal_id, now=now)


def consume_chat_post(principal_id: str, *, now: float | None = None) -> int | None:
    """Consume one post for *principal_id* on the shared post window.

    Prefer :func:`omnigent.server.chat_rate_limit.consume_channel_post`, which
    keys the window by channel. This helper remains for callers that do not
    have a channel id.
    """
    from omnigent.server.chat_rate_limit import consume_channel_post

    return consume_channel_post(principal_id, "*", now=now)


def reset_agent_rate_limits() -> None:
    """Forget recorded hits. Test-only."""
    from omnigent.server.chat_rate_limit import reset_chat_rate_limits

    reset_chat_rate_limits()
