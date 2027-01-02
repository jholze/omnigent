"""Server-side session -> bot push (ADR-0012 3.7).

:func:`publish` writes one ``chat_agent_outbox`` row per event x project member
bot with a callback, per unscoped bot of the project owner with a usable
callback, and per matching server-level target. The dispatcher
task leases due rows and POSTs them; temporary failures back off exponentially
with jitter and dead-letter after the last attempt, permanent ones at once.
Pull (``approvals_pending``, ``pending_elicitations``) stays the fallback.

Target types:

* ``omnigent_signed`` (default): JSON envelope with ``X-Omnigent-Event-Id``,
  ``X-Omnigent-Timestamp`` and ``X-Omnigent-Signature: v1=<hex>`` where the
  hex is ``HMAC_SHA256(secret, f"{timestamp}.{body}")``. During a rotation
  overlap the header carries a second ``v1=`` value for the previous secret.
* ``grokbot_routine``: ``{session, ticket, message, event_id, event_type,
  project_id, link}`` with ``Authorization: Bearer <callback_auth>``.

Payloads carry ids, classes, tool names and structured argument summaries;
never model text, tokens, or secrets.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import random
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import now_epoch_us
from omnigent.server import event_catalog
from omnigent.server.event_catalog import OPT_IN_EVENTS
from omnigent.stores.bot_push_store import (
    DEAD_LETTER,
    DELIVERED,
    BotPushStore,
    NewOutboxRow,
    OutboxRow,
    PushAccount,
)

_logger = logging.getLogger(__name__)

APPROVAL_REQUESTED = event_catalog.APPROVAL_REQUESTED
APPROVAL_RESOLVED = event_catalog.APPROVAL_RESOLVED
AWAITING_DECISION = event_catalog.AWAITING_DECISION
SESSION_COMPLETED = event_catalog.SESSION_COMPLETED
SESSION_FAILED = event_catalog.SESSION_FAILED
RESULT_READY = event_catalog.RESULT_READY
CI_RUN_FINISHED = event_catalog.CI_RUN_FINISHED
CHAT_MENTION = event_catalog.CHAT_MENTION
CI_PR_CHECKS_SETTLED = event_catalog.CI_PR_CHECKS_SETTLED
TEST_EVENT = "bot_push.test"
EVENT_TYPES = event_catalog.DEFAULT_PUSH_EVENTS
OMNIGENT_SIGNED = "omnigent_signed"
GROKBOT_ROUTINE = "grokbot_routine"
CALLBACK_TYPES = (OMNIGENT_SIGNED, GROKBOT_ROUTINE)

#: Receivers reject timestamps further than this from their clock.
REPLAY_WINDOW_SECONDS = 300
#: Test-only: lets a callback use ``http://localhost`` or ``127.0.0.1``.
ALLOW_LOCALHOST_ENV = "OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST"

#: Callback setup shown with the onboarding guide (``onboarding_get_guide``).
CALLBACK_GUIDE: dict[str, Any] = {
    "doc": "docs/APPROVAL_POLICY.md#bot-push",
    "steps": [
        "Pass callback_url (https, public host) to onboarding_submit_answers. "
        "Optional: callback_type (omnigent_signed or grokbot_routine), "
        "events (default: all).",
        "For grokbot_routine: the account owner stores the Bearer token separately "
        "via PATCH /v1/agent-accounts/{id}/callback-auth with callback_url and callback_auth. "
        "Only human owners or admins can set it. A changed URL needs a new authorization.",
        "The first omnigent_signed callback returns signing_secret once. Store it; "
        "rotate it with bot_push_rotate_secret.",
        "Verify every delivery: X-Omnigent-Signature is v1=HMAC_SHA256(secret, "
        "X-Omnigent-Timestamp + '.' + raw body); reject timestamps more than 300 s "
        "from your clock; drop a repeated X-Omnigent-Event-Id.",
        "When the owner approves onboarding, one bot_push.test ping is sent to your "
        "callback; the approve response and bot_push_deliveries show the result.",
        "Answer approvals with answer_elicitation; approvals_pending is the pull fallback.",
    ],
    "events": list(EVENT_TYPES),
}

_EVENT_ID_NAMESPACE = uuid.UUID("0b6c2f61-6a43-4f6e-9a55-1d3a4c2f7e10")
_SETTINGS_TTL_SECONDS = 5.0
_IDLE_POLL_SECONDS = 2.0
_CLAIM_BATCH_SIZE = 25
_LEASE_US = 60 * 1_000_000
# A POST must finish well inside its lease, or another replica may re-deliver it.
MAX_TIMEOUT_SECONDS = _LEASE_US / 1_000_000 / 2
_RESULT_BLOCK_RE = re.compile(r"(?m)^\s*(?:[#>*_`\s]*)RESULT\b")
_TICKETS = {
    APPROVAL_REQUESTED: "approval",
    APPROVAL_RESOLVED: "approval_resolved",
    AWAITING_DECISION: "awaiting_decision",
    SESSION_COMPLETED: "completed",
    SESSION_FAILED: "failed",
    RESULT_READY: "result_ready",
    TEST_EVENT: "test",
}


def _names_event(events: Iterable[str] | None, event_type: str) -> bool:
    """Whether a callback for *events* gets *event_type*; ``None`` is the default set."""
    return event_type in (EVENT_TYPES if events is None else events)


def available_events() -> tuple[str, ...]:
    """Event names a callback may list now; the opt-in ones come with MCP Events."""
    from omnigent.server import mcp_events

    return EVENT_TYPES + (OPT_IN_EVENTS if mcp_events.enabled() else ())


@dataclass(frozen=True)
class ServerTarget:
    """A server-level ``grokbot_routine`` target from ``bot_push.targets``.

    Inert unless both env vars are set. ``project_ids=None`` matches every project.
    """

    name: str
    url_env: str
    key_env: str
    project_ids: frozenset[str] | None = None
    events: frozenset[str] | None = None

    @property
    def account_id(self) -> str:
        """Synthetic outbox account id; never a real agent account."""
        return uuid.uuid5(_EVENT_ID_NAMESPACE, f"server-target:{self.name}").hex

    def endpoint(self) -> tuple[str, str] | None:
        url = os.environ.get(self.url_env, "").strip()
        key = os.environ.get(self.key_env, "").strip()
        return (url, key) if url and key else None

    def wants(self, event_type: str, project_id: str | None) -> bool:
        if not _names_event(self.events, event_type):
            return False
        if self.project_ids is None:
            return True
        return project_id is not None and project_id in self.project_ids


@dataclass(frozen=True)
class BotPushSettings:
    """The ``bot_push`` block of the server config."""

    enabled: bool = True
    max_attempts: int = 10
    backoff_base_seconds: float = 10.0
    backoff_cap_seconds: float = 3600.0
    timeout_seconds: float = 10.0
    rotation_overlap_seconds: int = 600
    targets: tuple[ServerTarget, ...] = field(default_factory=tuple)


_settings_cache: tuple[float, BotPushSettings] | None = None
# custom-lint: disable-next=workspace-scoped-cache -- keyed by DB URI; queries scope by workspace
_stores: dict[str, BotPushStore] = {}
_stores_lock = threading.Lock()
_location: str | None = None
_transport: httpx.AsyncBaseTransport | None = None
_wake_event: asyncio.Event | None = None
_wake_loop: asyncio.AbstractEventLoop | None = None


# ── Settings and wiring ──────────────────────────────────────────────


def settings() -> BotPushSettings:
    """Read ``bot_push`` from the server config, cached for a few seconds."""
    global _settings_cache
    now = time.monotonic()
    if _settings_cache is not None and now - _settings_cache[0] < _SETTINGS_TTL_SECONDS:
        return _settings_cache[1]
    from omnigent.server.server_config import load_server_config

    raw = load_server_config().get("bot_push")
    parsed = parse_settings(raw if isinstance(raw, Mapping) else {})
    _settings_cache = (now, parsed)
    return parsed


def _positive_number(raw: Mapping[str, Any], key: str, default: float) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        _logger.error("bot_push.%s must be a positive number; using %s", key, default)
        return default
    return float(value)


def _string_set(value: object) -> frozenset[str] | None:
    if value is None:
        return None
    if isinstance(value, list):
        return frozenset(item for item in value if isinstance(item, str) and item)
    return None


def parse_settings(raw: Mapping[str, Any]) -> BotPushSettings:
    """Parse a ``bot_push`` mapping. Invalid fields fall back with an error log."""
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        _logger.error("bot_push.enabled must be a boolean; keeping push on")
        enabled = True
    targets: list[ServerTarget] = []
    raw_targets = raw.get("targets") or []
    for index, item in enumerate(raw_targets if isinstance(raw_targets, list) else []):
        if not isinstance(item, Mapping) or item.get("type", GROKBOT_ROUTINE) != GROKBOT_ROUTINE:
            _logger.error("bot_push.targets[%d] must be a grokbot_routine mapping", index)
            continue
        url_env, key_env = item.get("url_env"), item.get("key_env")
        if not isinstance(url_env, str) or not isinstance(key_env, str):
            _logger.error("bot_push.targets[%d] needs url_env and key_env", index)
            continue
        projects = item.get("project_ids", item.get("projects"))
        targets.append(
            ServerTarget(
                name=str(item.get("name") or f"target-{index}"),
                url_env=url_env,
                key_env=key_env,
                project_ids=_string_set(projects),
                events=_string_set(item.get("events")),
            )
        )
    return BotPushSettings(
        enabled=enabled,
        max_attempts=int(_positive_number(raw, "max_attempts", 10)),
        backoff_base_seconds=_positive_number(raw, "backoff_base_seconds", 10.0),
        backoff_cap_seconds=_positive_number(raw, "backoff_cap_seconds", 3600.0),
        timeout_seconds=min(_positive_number(raw, "timeout_seconds", 10.0), MAX_TIMEOUT_SECONDS),
        rotation_overlap_seconds=int(_positive_number(raw, "rotation_overlap_seconds", 600)),
        targets=tuple(targets),
    )


def configure(location: str | None) -> None:
    """Set the database the outbox lives in (server start), or clear it."""
    global _location
    _location = location


def reset_for_tests() -> None:
    """Drop caches, the configured location, the transport, and the wake handle."""
    global _settings_cache, _location, _transport, _wake_event, _wake_loop
    _settings_cache = None
    _stores.clear()
    _location = None
    _transport = None
    _wake_event = None
    _wake_loop = None


def set_transport_for_tests(transport: httpx.AsyncBaseTransport | None) -> None:
    """Route every delivery through *transport* (a mock receiver)."""
    global _transport
    _transport = transport


def store_for(location: str | None = None) -> BotPushStore | None:
    """Return the outbox store for *location*, the configured one, or the runtime DB."""
    target = location or _location
    if target is None:
        try:
            from omnigent.runtime import get_conversation_store

            target = getattr(get_conversation_store(), "storage_location", None)
        except RuntimeError:
            return None
    if not isinstance(target, str) or "://" not in target:
        return None
    with _stores_lock:
        found = _stores.get(target)
        if found is None:
            found = BotPushStore(target)
            _stores[target] = found
        return found


# ── Signing and the reference verifier ──────────────────────────────


def sign_v1(secret: str, timestamp: int, body: str) -> str:
    """Return ``v1=<hex>`` for ``HMAC_SHA256(secret, f"{timestamp}.{body}")``."""
    message = f"{timestamp}.{body}".encode()
    return "v1=" + hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_signature(
    *,
    secrets: Iterable[str],
    timestamp: str | int,
    signature_header: str,
    body: str | bytes,
    now: float | None = None,
    tolerance_seconds: int = REPLAY_WINDOW_SECONDS,
) -> bool:
    """Reference receiver check: replay window first, then any ``v1=`` match.

    :param secrets: Every secret the receiver accepts (current and, during a
        rotation overlap, the previous one).
    """
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError):
        return False
    current = time.time() if now is None else now
    if abs(current - stamp) > tolerance_seconds:
        return False
    try:
        text = body.decode("utf-8") if isinstance(body, bytes) else body
    except UnicodeDecodeError:
        return False
    offered = {
        candidate
        for part in signature_header.split(",")
        if len(candidate := part.strip()) == 67 and candidate.isascii()
    }
    for secret in secrets:
        expected = sign_v1(secret, stamp, text)
        if any(hmac.compare_digest(expected, candidate) for candidate in offered):
            return True
    return False


def account_secrets(account: PushAccount, *, now_us: int, overlap_seconds: int) -> list[str]:
    """Secrets to sign with: current, plus the previous one inside the overlap."""
    from omnigent.server.agent_account_tokens import derive_push_secret

    if account.push_secret_version is None:
        return []
    found = [derive_push_secret(account.account_id, account.push_secret_version)]
    previous = account.push_secret_previous_version
    rotated = account.push_secret_rotated_at
    if (
        previous is not None
        and rotated is not None
        and now_us - rotated <= overlap_seconds * 1_000_000
    ):
        found.append(derive_push_secret(account.account_id, previous))
    return found


# ── Publish ──────────────────────────────────────────────────────────


def event_id_for(dedupe_key: str, event_type: str, recipient_id: str) -> str:
    """Stable id per event x recipient, so a redelivery keeps its id."""
    name = f"{current_workspace_id()}:{event_type}:{dedupe_key}:{recipient_id}"
    return uuid.uuid5(_EVENT_ID_NAMESPACE, name).hex


def _session_link(session_id: str | None, elicitation_id: object = None) -> str | None:
    """Web link: the approve page for an elicitation, else the session."""
    from omnigent.util.public_base_url import configured_public_base_url

    base = configured_public_base_url()
    if not base or not session_id:
        return None
    if isinstance(elicitation_id, str) and elicitation_id:
        return f"{base.rstrip('/')}/approve/{session_id}/{elicitation_id}"
    return f"{base.rstrip('/')}/c/{session_id}"


def _payload(
    *,
    target: str,
    event_type: str,
    project_id: str | None,
    session_id: str | None,
    message: str,
    data: Mapping[str, Any],
    callback: str | None = None,
) -> str:
    """Encode an outbox row. ``target`` and ``callback`` stay here; they are not sent."""
    return json.dumps(
        {
            **({"callback": callback} if callback else {}),
            "target": target,
            "event_type": event_type,
            "project_id": project_id,
            "session_id": session_id,
            "message": message[:200],
            "occurred_at": int(time.time()),
            "data": dict(data),
        },
        separators=(",", ":"),
        default=str,
    )


def publish(
    *,
    event_type: str,
    project_id: str | None,
    session_id: str | None,
    data: Mapping[str, Any],
    dedupe_key: str,
    message: str = "",
    location: str | None = None,
    principal_id: str | None = None,
) -> list[str]:
    """Write one outbox row per member bot with a callback and per server target.

    Sync; run it off the event loop. Scoped bots outside *project_id* get
    nothing. Unscoped accounts with a usable callback are included when their
    owner owns the project.

    :param message: Short status for ``grokbot_routine`` (an id, never model text).
    :param principal_id: The only principal the event is for (a chat mention).
    :returns: The inserted event ids.
    """
    from omnigent.server import mcp_events
    from omnigent.stores.approval_store import ApprovalStore, push_callback_usable

    mcp_events.record(
        event_type=event_type,
        project_id=project_id,
        session_id=session_id,
        data=data,
        dedupe_key=dedupe_key,
        principal_id=principal_id,
        location=location,
    )
    active = settings()
    if not active.enabled or event_type not in available_events():
        return []
    store = store_for(location)
    if store is None:
        return []
    now_us = now_epoch_us()
    rows: list[NewOutboxRow] = []

    members: list[Any] = []
    if principal_id is not None:
        if principal_id.startswith("agent:"):
            account = store.get_account(principal_id.removeprefix("agent:"))
            if (
                account is not None
                and not account.revoked
                and push_callback_usable(account.account_id, account)
            ):
                members = [account]
    elif project_id:
        location_uri = store.storage_location
        project_members = ApprovalStore(location_uri).project_members(
            project_id, include_unscoped=True
        )
        members = [member for member in project_members if member.callback_usable]
    for member in members:
        if not _names_event(member.push_events, event_type):
            continue
        rows.append(
            NewOutboxRow(
                event_id=event_id_for(dedupe_key, event_type, member.account_id),
                account_id=member.account_id,
                event_type=event_type,
                payload=_payload(
                    target="account",
                    event_type=event_type,
                    project_id=project_id,
                    session_id=session_id,
                    message=message,
                    data=data,
                ),
                next_attempt_at=now_us,
            )
        )
    # A mention is for one principal, never for a server-wide target.
    for target in active.targets if principal_id is None else ():
        if not target.wants(event_type, project_id) or target.endpoint() is None:
            continue
        rows.append(
            NewOutboxRow(
                event_id=event_id_for(dedupe_key, event_type, target.account_id),
                account_id=target.account_id,
                event_type=event_type,
                payload=_payload(
                    target=f"server:{target.name}",
                    event_type=event_type,
                    project_id=project_id,
                    session_id=session_id,
                    message=message,
                    data=data,
                ),
                next_attempt_at=now_us,
            )
        )
    inserted = store.enqueue(rows, now_us=now_us)
    if inserted:
        request_delivery()
    return inserted


def session_project(session_id: str) -> tuple[str | None, bool]:
    """Return ``(root project id, is top-level)`` for *session_id*."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.agent_project_scope import _root_conversation

    try:
        conversations = get_conversation_store()
    except RuntimeError:
        return None, False
    conversation = conversations.get_conversation(session_id, label_keys=())
    if conversation is None:
        return None, False
    root = _root_conversation(conversations, conversation) or conversation
    top_level = getattr(root, "id", None) == getattr(conversation, "id", None)
    return getattr(root, "project_id", None) or None, top_level


def publish_session_event(
    *,
    session_id: str,
    event_type: str,
    data: Mapping[str, Any],
    dedupe_key: str,
    message: str = "",
    top_level_only: bool = False,
) -> list[str]:
    """:func:`publish` for a session lifecycle event, resolving the root project."""
    from omnigent.server import mcp_events

    events_on = mcp_events.enabled()
    if not events_on:
        mcp_events.note_skipped_event(event_type)
        active = settings()
        if not active.enabled or event_type in OPT_IN_EVENTS:
            return []
        if not any(target.endpoint() is not None for target in active.targets):
            store = store_for()
            if store is None or not _cached_has_callback_account(store):
                return []
    project_id, top_level = session_project(session_id)
    if top_level_only and not top_level:
        return []
    return publish(
        event_type=event_type,
        project_id=project_id,
        session_id=session_id,
        data=data,
        dedupe_key=f"{session_id}:{dedupe_key}",
        message=message,
    )


def has_result_block(text: str | None) -> bool:
    """Whether a final assistant message contains a ``RESULT`` block."""
    return bool(text) and _RESULT_BLOCK_RE.search(text or "") is not None


# ── Delivery ─────────────────────────────────────────────────────────


def backoff_seconds(attempt: int, active: BotPushSettings) -> float:
    """Full-jitter exponential delay for a 1-based attempt count."""
    capped = min(active.backoff_cap_seconds, active.backoff_base_seconds * (2 ** (attempt - 1)))
    return capped * random.uniform(0.5, 1.0)


_LOCALHOST_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})


def _localhost_allowed() -> bool:
    return os.environ.get(ALLOW_LOCALHOST_ENV, "").strip().lower() in {"1", "true", "yes"}


def callback_url_rejected(url: str) -> bool:
    """FR-065 check; ``http(s)://localhost`` passes only with the test flag."""
    from omnigent.server.agent_account_tokens import webhook_host, webhook_url_rejected

    if _localhost_allowed() and webhook_host(url, allow_http=True) in _LOCALHOST_NAMES:
        return False
    return webhook_url_rejected(url)


@dataclass(frozen=True)
class CallbackRequest:
    url: str
    body: str
    headers: dict[str, str]
    # Set when the URL host was replaced by its validated IP; TLS still uses the name.
    sni_hostname: str | None = None


Resolver = Callable[..., list[Any]]


def pin_request(
    request: CallbackRequest,
    *,
    resolve: Resolver | None = None,
    allow_localhost: bool | None = None,
) -> CallbackRequest | str:
    """Resolve the callback host once, check every address, and connect to that IP.

    Closes the DNS-rebinding gap between the FR-065 check and the connect: the
    request goes to the validated address, with the original ``Host`` header and
    TLS server name, so certificate checks still use the hostname. IP literals
    and the localhost test hosts are returned unchanged.

    :returns: The pinned request, or an error code (``callback_unresolvable``,
        ``callback_rejected``).
    """
    from omnigent.server.agent_account_tokens import webhook_host
    from omnigent.util.ssrf import host_is_internal

    if allow_localhost is None:
        allow_localhost = _localhost_allowed()
    host = webhook_host(request.url, allow_http=allow_localhost)
    if not host:
        return "callback_rejected"
    if allow_localhost and host in _LOCALHOST_NAMES:
        return request
    parsed = urlsplit(request.url)
    if parsed.scheme != "https":
        return "callback_rejected"
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return "callback_rejected" if host_is_internal(host) else request
    resolver = resolve or socket.getaddrinfo
    try:
        infos = resolver(host, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return "callback_unresolvable"
    addresses = [str(info[4][0]) for info in infos]
    if not addresses:
        return "callback_unresolvable"
    if any(host_is_internal(address) for address in addresses):
        return "callback_rejected"
    address = addresses[0]
    netloc = f"[{address}]" if ":" in address else address
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    host_header = parsed.netloc.rsplit("@", 1)[-1]
    return CallbackRequest(
        url=urlunsplit(parsed._replace(netloc=netloc)),
        body=request.body,
        headers={**request.headers, "Host": host_header},
        sni_hostname=host,
    )


def _signed_request(
    row: OutboxRow, envelope: Mapping[str, Any], url: str, secrets_list: list[str]
) -> CallbackRequest:
    body = json.dumps(
        {
            "event_id": row.event_id,
            "event_type": row.event_type,
            "event_version": 1,
            "project_id": envelope.get("project_id"),
            "session_id": envelope.get("session_id"),
            "occurred_at": envelope.get("occurred_at"),
            "data": envelope.get("data") or {},
        },
        separators=(",", ":"),
        default=str,
    )
    timestamp = int(time.time())
    signature = ", ".join(sign_v1(secret, timestamp, body) for secret in secrets_list)
    headers = {
        "Content-Type": "application/json",
        "X-Omnigent-Event-Id": row.event_id,
        "X-Omnigent-Event-Type": row.event_type,
        "X-Omnigent-Delivery-Attempt": str(row.attempts),
        "X-Omnigent-Timestamp": str(timestamp),
        "X-Omnigent-Signature": signature,
    }
    return CallbackRequest(url=url, body=body, headers=headers)


def _routine_request(
    row: OutboxRow, envelope: Mapping[str, Any], url: str, bearer: str
) -> CallbackRequest:
    data = envelope.get("data") or {}
    elicitation_id = data.get("elicitation_id") if isinstance(data, Mapping) else None
    message = envelope.get("message") or elicitation_id
    body = json.dumps(
        {
            "session": envelope.get("session_id"),
            "ticket": _TICKETS.get(row.event_type, row.event_type),
            "message": str(message or row.event_type)[:200],
            "event_id": row.event_id,
            "event_type": row.event_type,
            "project_id": envelope.get("project_id"),
            "link": _session_link(envelope.get("session_id"), elicitation_id),
        },
        separators=(",", ":"),
    )
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {bearer}",
        "X-Omnigent-Event-Id": row.event_id,
    }
    return CallbackRequest(url=url, body=body, headers=headers)


def _build_request(
    store: BotPushStore, row: OutboxRow, active: BotPushSettings
) -> CallbackRequest | str:
    """Build the HTTP request for *row*, or return an error code."""
    from omnigent.server.agent_account_tokens import agent_account_secret, decrypt_callback_auth

    try:
        envelope = json.loads(row.payload)
    except ValueError:
        return "bad_payload"
    target = envelope.get("target")
    if isinstance(target, str) and target.startswith("server:"):
        name = target.removeprefix("server:")
        found = next((item for item in active.targets if item.name == name), None)
        endpoint = None if found is None else found.endpoint()
        if endpoint is None:
            return "target_unconfigured"
        url, key = endpoint
        return _routine_request(row, envelope, url, key)
    account = store.get_account(row.account_id)
    if account is None or account.revoked:
        return "account_revoked"
    if not account.webhook_url:
        return "no_callback"
    # Queued before the account lost the project: its callback may be another's now.
    project_id = envelope.get("project_id")
    if project_id and account.project_ids is not None and project_id not in account.project_ids:
        return "out_of_scope"
    if (account.callback_type or OMNIGENT_SIGNED) == GROKBOT_ROUTINE:
        bearer = decrypt_callback_auth(
            account.account_id, account.callback_auth, callback_url=account.webhook_url
        )
        if not bearer:
            if account.callback_auth and agent_account_secret() is None:
                return "missing_signing_key"
            return "callback_auth_missing"
        return _routine_request(row, envelope, account.webhook_url, bearer)
    try:
        secrets_list = account_secrets(
            account, now_us=now_epoch_us(), overlap_seconds=active.rotation_overlap_seconds
        )
    except RuntimeError:
        return "missing_signing_key"
    if not secrets_list:
        return "no_signing_secret"
    return _signed_request(row, envelope, account.webhook_url, secrets_list)


#: Retrying cannot fix these. ``missing_signing_key`` is not one of them: it is the
#: server that lacks ``OMNIGENT_CHAT_AGENT_SECRET``, not the account.
_PERMANENT_ERRORS = frozenset(
    {
        "no_signing_secret",
        "callback_auth_missing",
        "account_revoked",
        "no_callback",
        "out_of_scope",
        "callback_rejected",
        "bad_payload",
        "target_unconfigured",
    }
)
#: The receiver rejects the credentials or is gone. Other 4xx answers can be temporary.
_PERMANENT_HTTP_CODES = frozenset({401, 403, 404, 410})


async def deliver_row(
    client: httpx.AsyncClient,
    store: BotPushStore,
    row: OutboxRow,
    *,
    max_attempts: int | None = None,
) -> tuple[str, int | None]:
    """POST one leased row and record the outcome.

    :returns: ``(status, http_code)`` after the write.
    """
    active = settings()
    limit = max_attempts if max_attempts is not None else active.max_attempts
    timeout = min(active.timeout_seconds, MAX_TIMEOUT_SECONDS)
    http_code: int | None = None
    try:
        async with asyncio.timeout(timeout):
            built = await asyncio.to_thread(_build_request, store, row, active)
            if isinstance(built, CallbackRequest):
                # Validate and pin in one lookup so DNS failures stay retryable.
                built = await asyncio.to_thread(pin_request, built)
            if isinstance(built, str):
                error_code = built
            else:
                async with client.stream(
                    "POST",
                    built.url,
                    content=built.body,
                    headers=built.headers,
                    timeout=timeout,
                    extensions={"sni_hostname": built.sni_hostname}
                    if built.sni_hostname
                    else None,
                ) as response:
                    http_code = response.status_code
                error_code = f"http_{http_code}"
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL) as exc:
        error_code = type(exc).__name__
        http_code = None
    if http_code is not None and 200 <= http_code < 300:
        updated = await asyncio.to_thread(
            store.mark_delivered, row, http_code=http_code, now_us=now_epoch_us()
        )
        status = DELIVERED if updated else "lease_lost"
        _log_attempt(row, status, http_code, None)
        return status, http_code
    dead = (
        row.attempts >= limit
        or error_code in _PERMANENT_ERRORS
        or http_code in _PERMANENT_HTTP_CODES
    )
    next_at = row.next_attempt_at
    if not dead:
        next_at = now_epoch_us() + int(backoff_seconds(row.attempts, active) * 1_000_000)
    updated = await asyncio.to_thread(
        store.mark_failed,
        row,
        http_code=http_code,
        error_code=error_code,
        next_attempt_at=next_at,
        dead_letter=dead,
    )
    if not updated:
        _log_attempt(row, "lease_lost", http_code, error_code)
        return "lease_lost", http_code
    _log_attempt(row, "dead_letter" if dead else "retry", http_code, error_code)
    return (DEAD_LETTER if dead else "pending"), http_code


def _log_attempt(row: OutboxRow, outcome: str, http_code: int | None, error: str | None) -> None:
    """One line per attempt; never the URL, body, signature, or Bearer value."""
    _logger.info(
        "bot_push delivery event_id=%s type=%s account=%s attempt=%d outcome=%s http=%s error=%s",
        row.event_id,
        row.event_type,
        row.account_id,
        row.attempts,
        outcome,
        http_code,
        error,
    )


def callback_client() -> httpx.AsyncClient:
    """A client for callbacks: no redirects, no proxy from the environment."""
    return httpx.AsyncClient(follow_redirects=False, transport=_transport, trust_env=False)


def callback_fingerprint(callback_type: str | None, url: str) -> str:
    """Identify a callback target without storing its URL again."""
    target = f"{callback_type or OMNIGENT_SIGNED}\0{url}"
    return hashlib.sha256(target.encode()).hexdigest()[:16]


def last_test_ping(store: BotPushStore, account: PushAccount) -> OutboxRow | None:
    """The newest ``bot_push.test`` that went to the account's current callback."""
    rows = store.list_deliveries(account_ids=[account.account_id], limit=1, event_type=TEST_EVENT)
    if not rows:
        return None
    try:
        tested = json.loads(rows[0].payload).get("callback")
    except ValueError:
        return None
    current = callback_fingerprint(account.callback_type, account.webhook_url)
    return rows[0] if tested == current else None


async def send_test_ping(account_id: str, *, location: str | None = None) -> dict[str, Any]:
    """Send one signed ``bot_push.test`` to *account_id* only, without retries.

    The row lands in that account's delivery log.
    """
    store = store_for(location)
    if store is None:
        return {"status": "skipped", "reason": "no_database"}
    account = await asyncio.to_thread(store.get_account, account_id)
    if account is None or not account.webhook_url:
        return {"status": "skipped", "reason": "no_callback"}
    now_us = now_epoch_us()
    event_id = uuid.uuid4().hex
    payload = _payload(
        target="account",
        event_type=TEST_EVENT,
        project_id=None,
        session_id=None,
        message="test",
        data={"account_id": account_id, "handle": account.handle},
        callback=callback_fingerprint(account.callback_type, account.webhook_url),
    )
    await asyncio.to_thread(
        store.enqueue,
        [
            NewOutboxRow(
                event_id=event_id,
                account_id=account_id,
                event_type=TEST_EVENT,
                payload=payload,
                next_attempt_at=now_us,
            )
        ],
        now_us=now_us,
    )
    row = await asyncio.to_thread(store.lease_one, event_id, now_us=now_us, lease_us=_LEASE_US)
    if row is None:
        return {"status": "skipped", "reason": "not_leased", "event_id": event_id}
    async with callback_client() as client:
        status, http_code = await deliver_row(client, store, row, max_attempts=1)
    stored = await asyncio.to_thread(store.get_row, event_id)
    return {
        "status": "delivered" if status == DELIVERED else "failed",
        "http_code": http_code,
        "event_id": event_id,
        "error_code": None if stored is None else stored.last_error_code,
    }


# ── Dispatcher ───────────────────────────────────────────────────────


def request_delivery() -> None:
    """Wake the dispatcher if it runs. Safe from any thread."""
    event, loop = _wake_event, _wake_loop
    if event is None or loop is None:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        event.set()
        return
    with suppress(RuntimeError):
        loop.call_soon_threadsafe(event.set)


def batch_size(timeout_seconds: float) -> int:
    """Rows per claim so sequential POSTs at *timeout_seconds* end inside 80% of the lease."""
    budget = _LEASE_US / 1_000_000 * 0.8
    timeout = min(max(timeout_seconds, 0.001), MAX_TIMEOUT_SECONDS)
    return max(1, min(_CLAIM_BATCH_SIZE, int(budget // timeout)))


async def run_once(client: httpx.AsyncClient, store: BotPushStore) -> int:
    """Lease and deliver one batch. Returns the number of rows claimed.

    Without the server secret no account row can be signed or decrypted. Those rows
    stay unclaimed, so they keep their attempts; server targets do not need it.
    """
    from omnigent.server.agent_account_tokens import agent_account_secret

    active = settings()
    if not active.enabled:
        return 0
    only_accounts: list[str] | None = None
    if agent_account_secret() is None:
        only_accounts = [target.account_id for target in active.targets]
        if not only_accounts:
            return 0
    claimed = await asyncio.to_thread(
        store.claim_batch,
        limit=batch_size(active.timeout_seconds),
        now_us=now_epoch_us(),
        lease_us=_LEASE_US,
        account_ids=only_accounts,
    )
    for row in claimed:
        await deliver_row(client, store, row)
    return len(claimed)


async def run_dispatcher(store: BotPushStore) -> None:
    """Deliver until cancelled. Pending rows from before a restart go out first."""
    global _wake_event, _wake_loop
    from omnigent.server import mcp_event_webhooks

    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    _wake_loop = loop
    _wake_event = wake
    try:
        async with callback_client() as client:
            while True:
                try:
                    mcp_event_webhooks.supervise()
                    claimed = await run_once(client, store)
                except Exception:  # one bad cycle must not stop delivery
                    _logger.exception("bot_push dispatcher cycle failed")
                    claimed = 0
                if claimed > 0:
                    continue
                try:
                    await asyncio.wait_for(wake.wait(), timeout=_IDLE_POLL_SECONDS)
                except TimeoutError:
                    pass
                else:
                    wake.clear()
    finally:
        await mcp_event_webhooks.stop()
        if _wake_event is wake:
            _wake_event = None
            _wake_loop = None


# custom-lint: disable-next=workspace-scoped-cache -- key includes workspace id
_callback_account_cache: dict[tuple[str, str], int] = {}
_callback_account_cache_lock = threading.Lock()


def _cached_has_callback_account(store: BotPushStore) -> bool:
    """Cache only hits. Another process can register a callback without notifying us."""
    from omnigent.db.db_models import current_workspace_id
    from omnigent.stores.bot_push_store import callback_account_generation

    key = (store.storage_location, str(current_workspace_id()))
    generation = callback_account_generation()
    with _callback_account_cache_lock:
        if _callback_account_cache.get(key) == generation:
            return True
    if not store.has_callback_account():
        return False
    with _callback_account_cache_lock:
        _callback_account_cache[key] = generation
    return True


def prime_callback_account_cache(store: BotPushStore) -> bool:
    """Load the callback-account flag before request handling starts, and return it."""
    return _cached_has_callback_account(store)


def start_dispatcher(location: str) -> asyncio.Task[None] | None:
    """Configure *location* and start the process-local dispatcher task."""
    from omnigent.server.agent_account_tokens import agent_account_secret

    configure(location)
    store = store_for(location)
    if store is None:
        return None
    if prime_callback_account_cache(store) and agent_account_secret() is None:
        _logger.warning(
            "bot_push holds deliveries to agent accounts until OMNIGENT_CHAT_AGENT_SECRET is set"
        )
    return asyncio.create_task(run_dispatcher(store), name="bot-push-dispatcher")


async def cancel_dispatcher(task: asyncio.Task[None]) -> None:
    """Cancel the dispatcher and wait for it."""
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
