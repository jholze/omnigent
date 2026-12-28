"""Webhook subscriptions of MCP Events: ``events/subscribe`` and their delivery.

A delivery carries the Standard Webhooks headers and, for receivers of
``omnigent_signed`` callbacks, the same ``X-Omnigent-*`` headers; both are
signed with the secret the subscriber chose. Requests go through bot push's
address check and pinning, never follow a redirect, and are checked against the
subscriber's current rights just before they are sent.

:func:`supervise` runs in the bot-push dispatcher's idle cycle. The delivery
task exists only while MCP Events is on.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import random
import re
import secrets
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

import httpx

from omnigent.db.utils import now_epoch_us
from omnigent.server import bot_push, mcp_events
from omnigent.server.mcp_events import (
    CALLBACK_ENDPOINT_ERROR,
    FORBIDDEN,
    INVALID_PARAMS,
    NOT_FOUND,
    RESOURCE_EXHAUSTED,
    EventsCaller,
    EventsError,
    occurrence,
)
from omnigent.stores.bot_push_store import OutboxRow
from omnigent.stores.mcp_event_store import McpEventStore, Subscription, queued_event

_logger = logging.getLogger(__name__)

DEFAULT_TTL_MS = 3_600_000
MIN_TTL_MS = 60_000
MAX_TTL_MS = 86_400_000
MAX_SUBSCRIPTIONS = 50
MAX_ATTEMPTS = 5
#: How long the replaced secret still signs next to the new one.
ROTATION_OVERLAP_US = 600 * 1_000_000
_TIMEOUT_SECONDS = 5.0
_LEASE_US = 60 * 1_000_000
#: Deliveries one server has under way.
_CONCURRENCY = 16
#: Deliveries one principal has under way, on all servers together.
_PER_PRINCIPAL = 4
_IDLE_SECONDS = 2.0
_MAX_URL = 2048
_MAX_HANDSHAKE_BYTES = 4096
#: Answers that no retry changes: the endpoint is gone, or the body too large.
_PERMANENT = frozenset({410, 413})
_SECRET_RE = re.compile(r"whsec_[A-Za-z0-9+/]{32,86}={0,2}")

_app: Any = None
_task: asyncio.Task[None] | None = None
_wake: asyncio.Event | None = None
_loop: asyncio.AbstractEventLoop | None = None


# ── Subscribe and unsubscribe ────────────────────────────────────────


def offered_to(caller: EventsCaller) -> bool:
    """Whether *caller* may subscribe: it has an identity, may write, and secrets can be stored."""
    from omnigent.server.agent_account_tokens import agent_account_secret

    return (
        caller.principal_id is not None
        and not caller.read_only
        and agent_account_secret() is not None
    )


async def subscribe(caller: EventsCaller, params: Mapping[str, Any]) -> dict[str, Any]:
    """Create or refresh one subscription after checking its endpoint."""
    wanted = mcp_events.parse_filter(params)
    url, secret = _parse_delivery(params)
    cursor, max_age_us = mcp_events.parse_cursor(params), mcp_events.parse_max_age_us(params)
    ttl_ms = _parse_ttl(params)
    principal_id = _require_principal(caller)
    access = await asyncio.to_thread(mcp_events.authorize, caller, wanted)
    if await asyncio.to_thread(bot_push.callback_url_rejected, url):
        raise EventsError(INVALID_PARAMS, "delivery.url must be https with a public host")
    store = mcp_events.store_for()
    if store is None:
        raise EventsError(-32603, "The event log is not available")
    subscription_id = _subscription_id(principal_id, url, wanted)
    if not await asyncio.to_thread(store.url_verified, principal_id, url, now_us=now_epoch_us()):
        await _verify_endpoint(url, secret, subscription_id)

    now_us = now_epoch_us()
    refresh_before = now_us + ttl_ms * 1000

    def _save() -> Any:
        stored = store.get_subscription(subscription_id)
        return store.upsert_subscription(
            Subscription(
                id=subscription_id,
                principal_id=principal_id,
                account_generation=access.account_generation,
                event_name=wanted.name,
                url=url,
                project_id=wanted.project_id,
                session_id=wanted.session_id,
                secret=_seal(subscription_id, secret, url),
                previous_secret=None,
                secret_rotated_at=None,
                refresh_before=refresh_before,
            ),
            rotated=stored is not None and _open(stored, stored.secret) != secret,
            cursor=cursor,
            max_age_us=max_age_us,
            limit=MAX_SUBSCRIPTIONS,
            now_us=now_us,
        )

    outcome = await asyncio.to_thread(_save)
    if outcome is None:
        raise EventsError(
            RESOURCE_EXHAUSTED,
            "Too many subscriptions",
            data={"limit": "subscriptions", "max": MAX_SUBSCRIPTIONS},
        )
    request_delivery()
    return {
        "id": subscription_id,
        "refreshBefore": _iso(refresh_before),
        "cursor": str(outcome.cursor),
        "truncated": outcome.truncated,
    }


def unsubscribe(caller: EventsCaller, params: Mapping[str, Any]) -> dict[str, Any]:
    """Remove one of the caller's subscriptions, also one for a project it lost."""
    wanted = mcp_events.parse_filter(params)
    delivery = params.get("delivery")
    url = delivery.get("url") if isinstance(delivery, Mapping) else None
    if not isinstance(url, str):
        raise EventsError(INVALID_PARAMS, "delivery.url is required")
    principal_id = _require_principal(caller)
    store = mcp_events.store_for()
    if store is None or not store.delete_subscription(_subscription_id(principal_id, url, wanted)):
        raise EventsError(NOT_FOUND, "No such subscription", data={"kind": "subscription"})
    return {}


def _require_principal(caller: EventsCaller) -> str:
    if caller.principal_id is None or caller.read_only:
        raise EventsError(FORBIDDEN, "Subscriptions need an identity that may write")
    return caller.principal_id


def _parse_delivery(params: Mapping[str, Any]) -> tuple[str, str]:
    from omnigent.server.agent_account_tokens import agent_account_secret

    delivery = params.get("delivery")
    if not isinstance(delivery, Mapping):
        raise EventsError(INVALID_PARAMS, "delivery is required")
    mode = delivery.get("mode")
    if mode != "webhook" or agent_account_secret() is None:
        raise mcp_events.unsupported_delivery(str(mode)[:32])
    url, secret = delivery.get("url"), delivery.get("secret")
    if not isinstance(url, str) or not url or len(url) > _MAX_URL:
        raise EventsError(INVALID_PARAMS, "delivery.url must be https with a public host")
    if not isinstance(secret, str) or _secret_key(secret) is None:
        raise EventsError(
            INVALID_PARAMS, "delivery.secret must be whsec_ and 24 to 64 bytes in base64"
        )
    return url, secret


def _parse_ttl(params: Mapping[str, Any]) -> int:
    """The granted lifetime. A subscription without expiry is not offered."""
    if "ttlMs" in params and params["ttlMs"] is None:
        return MAX_TTL_MS
    asked = mcp_events.optional_int(params, "ttlMs", minimum=1)
    return DEFAULT_TTL_MS if asked is None else max(MIN_TTL_MS, min(asked, MAX_TTL_MS))


def _secret_key(secret: str) -> bytes | None:
    """The signing key inside a ``whsec_`` secret, ``None`` when malformed."""
    if not _SECRET_RE.fullmatch(secret):
        return None
    try:
        key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except binascii.Error:
        return None
    return key if 24 <= len(key) <= 64 else None


def _subscription_id(principal_id: str, url: str, wanted: mcp_events.EventFilter) -> str:
    """The same id for the same subscription, across refreshes and restarts."""
    canonical = json.dumps(
        [principal_id, url, wanted.name, wanted.project_id, wanted.session_id],
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def _seal(subscription_id: str, secret: str, url: str) -> str:
    from omnigent.server.agent_account_tokens import encrypt_callback_auth

    return encrypt_callback_auth(subscription_id, secret, callback_url=url)


def _open(subscription: Subscription, sealed: str | None) -> str | None:
    from omnigent.server.agent_account_tokens import decrypt_callback_auth

    return decrypt_callback_auth(subscription.id, sealed, callback_url=subscription.url)


def _iso(stamp_us: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp_us // 1_000_000))


async def _verify_endpoint(url: str, secret: str, subscription_id: str) -> None:
    """Make the endpoint repeat a challenge before anything else is sent to it.

    :raises EventsError: ``CallbackEndpointError`` with a reason.
    """
    challenge = secrets.token_urlsafe(32)
    body = json.dumps({"type": "verification", "challenge": challenge}, separators=(",", ":"))
    message_id = f"msg_verification_{secrets.token_hex(16)}"
    request = _signed(url, body, message_id, subscription_id, [secret])
    code, answer = await _post(request, read=True)
    if isinstance(code, str):
        raise _endpoint_error(code)
    if not 200 <= code < 300:
        raise _endpoint_error("http_5xx" if code >= 500 else "http_4xx")
    try:
        given = json.loads(answer).get("challenge")
    except (ValueError, AttributeError, RecursionError):
        given = None
    if not isinstance(given, str) or not hmac.compare_digest(given.encode(), challenge.encode()):
        raise _endpoint_error("challenge_failed")


def _endpoint_error(reason: str) -> EventsError:
    return EventsError(
        CALLBACK_ENDPOINT_ERROR,
        "The callback endpoint could not be verified",
        data={"reason": reason},
    )


# ── Requests to the endpoint ─────────────────────────────────────────


def _signed(
    url: str,
    body: str,
    message_id: str,
    subscription_id: str,
    keys: list[str],
    extra: Mapping[str, str] | None = None,
) -> bot_push.CallbackRequest:
    """Sign *body* in both formats with every secret in *keys*."""
    timestamp = int(time.time())
    content = f"{message_id}.{timestamp}.{body}".encode()
    standard = [
        base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode()
        for secret in keys
        if (key := _secret_key(secret)) is not None
    ]
    headers = {
        "Content-Type": "application/json",
        "webhook-id": message_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": " ".join(f"v1,{value}" for value in standard),
        "X-Omnigent-Timestamp": str(timestamp),
        "X-Omnigent-Signature": ", ".join(
            bot_push.sign_v1(secret, timestamp, body) for secret in keys
        ),
        "X-MCP-Subscription-Id": subscription_id,
        **(extra or {}),
    }
    return bot_push.CallbackRequest(url=url, body=body, headers=headers)


async def _post(
    request: bot_push.CallbackRequest, *, read: bool = False
) -> tuple[int | str, bytes]:
    """Send *request* to its checked address. Returns ``(status or reason, body)``."""
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            pinned = await asyncio.to_thread(bot_push.pin_request, request)
            if isinstance(pinned, str):
                return "connection_refused", b""
            async with (
                bot_push.callback_client() as client,
                client.stream(
                    "POST",
                    pinned.url,
                    content=pinned.body,
                    headers=pinned.headers,
                    timeout=_TIMEOUT_SECONDS,
                    extensions={"sni_hostname": pinned.sni_hostname}
                    if pinned.sni_hostname
                    else None,
                ) as response,
            ):
                answer = b""
                if read:
                    async for chunk in response.aiter_bytes():
                        answer += chunk
                        if len(answer) > _MAX_HANDSHAKE_BYTES:
                            return "challenge_failed", b""
                return response.status_code, answer
    except (TimeoutError, httpx.TimeoutException):
        return "timeout", b""
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return "tls_error" if "SSL" in str(exc) else "connection_refused", b""


# ── Delivery ─────────────────────────────────────────────────────────


async def deliver(store: McpEventStore, row: OutboxRow) -> None:
    """Send one leased delivery, or drop it when it may no longer be sent."""
    built = await asyncio.to_thread(_build, store, row)
    if built is None:
        await asyncio.to_thread(store.settle, row)
        return
    if isinstance(built, Subscription):
        await _terminate(store, built)
        return
    code, _body = await _post(built)
    delivered = isinstance(code, int) and 200 <= code < 300
    unreachable = isinstance(code, str)
    given_up = code in _PERMANENT or row.attempts >= MAX_ATTEMPTS
    _logger.info(
        "mcp_events delivery subscription=%s type=%s attempt=%d outcome=%s result=%s",
        row.account_id,
        row.event_type,
        row.attempts,
        "delivered" if delivered else "given_up" if given_up else "retry",
        code,
    )
    # Kept over later answers: the endpoint did not see every try of this event.
    missed = str(code) if unreachable else _missed_try(row)
    # A lost event may be dropped, but not the notice that events were lost.
    keep_notice = missed is not None or queued_event(row) is None
    if given_up and keep_notice and code not in _PERMANENT:
        await asyncio.to_thread(store.give_up_endpoint, row, now_us=now_epoch_us())
        return
    if delivered or given_up:
        await asyncio.to_thread(store.settle, row)
        return
    await asyncio.to_thread(
        store.mark_failed,
        row,
        http_code=code if isinstance(code, int) else None,
        error_code=missed or str(code),
        next_attempt_at=now_epoch_us() + _backoff_us(row.attempts),
        dead_letter=False,
    )


def _missed_try(row: OutboxRow) -> str | None:
    """Why an earlier try did not reach the endpoint, ``None`` when all did."""
    earlier = row.last_error_code
    return None if earlier is None or earlier.isdigit() else earlier


def _backoff_us(attempt: int) -> int:
    """About 10 s, 40 s, 160 s, 600 s: five attempts end within 15 minutes."""
    return int(min(10.0 * 4 ** (attempt - 1), 600.0) * random.uniform(0.5, 1.0) * 1_000_000)


def _build(store: McpEventStore, row: OutboxRow) -> bot_push.CallbackRequest | Subscription | None:
    """The request for *row*, ``None`` to drop it, or a subscription to terminate."""
    now_us = now_epoch_us()
    subscription = store.get_subscription(row.account_id)
    if subscription is None or subscription.refresh_before <= now_us:
        return None
    viewer = mcp_events.viewer_for(_app, subscription.principal_id)
    if (
        viewer is None
        or viewer.read_only
        or viewer.account_generation != subscription.account_generation
    ):
        return subscription
    keys = _keys(subscription, now_us)
    if not keys or bot_push.callback_url_rejected(subscription.url):
        return None
    cursor = str(store.watermark(row.account_id, row.sequence))
    event = queued_event(row)
    body: dict[str, Any]
    headers: dict[str, str] = {}
    if event is None:
        body = {"type": "gap", "cursor": cursor}
    else:
        if not mcp_events.Access(_app, viewer).allows(event):
            return None
        body = {**occurrence(event), "cursor": cursor}
        headers = {
            "X-Omnigent-Event-Id": event.event_id,
            "X-Omnigent-Event-Type": event.name,
            "X-Omnigent-Delivery-Attempt": str(row.attempts),
        }
    return _signed(
        subscription.url,
        json.dumps(body, separators=(",", ":")),
        json.loads(row.payload)["message_id"],
        subscription.id,
        keys,
        headers,
    )


def _keys(subscription: Subscription, now_us: int) -> list[str]:
    """The current secret, plus the replaced one during the overlap."""
    sealed = [subscription.secret]
    rotated = subscription.secret_rotated_at
    if rotated is not None and now_us - rotated <= ROTATION_OVERLAP_US:
        sealed.append(subscription.previous_secret or "")
    return [secret for item in sealed if (secret := _open(subscription, item)) is not None]


async def _terminate(store: McpEventStore, subscription: Subscription) -> None:
    """Remove the subscription of a principal that lost its access, and say so once."""
    await asyncio.to_thread(store.delete_subscription, subscription.id)
    keys = _keys(subscription, now_epoch_us())
    if not keys:
        return
    error = {"code": FORBIDDEN, "message": "The subscriber no longer has access"}
    await _post(
        _signed(
            subscription.url,
            json.dumps({"type": "terminated", "error": error}, separators=(",", ":")),
            f"msg_terminated_{secrets.token_hex(16)}",
            subscription.id,
            keys,
        )
    )


async def run_once(store: McpEventStore) -> int:
    """Deliver what is due now, one event per subscription. Returns their number."""
    rows = await _claim(store, _CONCURRENCY)
    await asyncio.gather(*(_deliver_logged(store, row) for row in rows))
    return len(rows)


async def _claim(store: McpEventStore, limit: int) -> list[OutboxRow]:
    if _app is None or not mcp_events.enabled():
        return []
    return await asyncio.to_thread(
        store.claim_due,
        limit=limit,
        per_principal=_PER_PRINCIPAL,
        now_us=now_epoch_us(),
        lease_us=_LEASE_US,
    )


async def _deliver_logged(store: McpEventStore, row: OutboxRow) -> None:
    try:
        await deliver(store, row)
    except Exception:  # the lease expires and the row is tried again
        _logger.exception("MCP event delivery failed for %s", row.account_id)


async def _run(store: McpEventStore) -> None:
    """Deliver until MCP Events is turned off. A slow endpoint holds up only itself."""
    global _wake, _loop
    wake = _wake = asyncio.Event()
    _loop = asyncio.get_running_loop()
    async with asyncio.TaskGroup() as group:
        under_way: set[asyncio.Task[None]] = set()

        def _finished(task: asyncio.Task[None]) -> None:
            under_way.discard(task)
            wake.set()

        while mcp_events.enabled():
            wake.clear()
            try:
                free = _CONCURRENCY - len(under_way)
                rows = await _claim(store, free) if free else []
            except Exception:  # one bad cycle must not stop delivery
                _logger.exception("MCP event delivery cycle failed")
                rows = []
            for row in rows:
                task = group.create_task(_deliver_logged(store, row))
                under_way.add(task)
                task.add_done_callback(_finished)
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=_IDLE_SECONDS)


def bind_app(app: Any) -> None:
    """Remember whose stores decide what a subscriber may see."""
    global _app
    _app = app


def supervise() -> None:
    """Start the delivery task when MCP Events is on and none runs. It ends by itself."""
    global _task
    if not mcp_events.enabled() or (_task is not None and not _task.done()):
        return
    store = mcp_events.store_for()
    if _app is not None and store is not None:
        _task = asyncio.create_task(_run(store), name="mcp-events-delivery")


async def stop() -> None:
    """Cancel the delivery task on shutdown."""
    global _task
    task, _task = _task, None
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def request_delivery() -> None:
    """Wake the delivery task if it runs. Safe from any thread."""
    wake, loop = _wake, _loop
    if wake is not None and loop is not None:
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(wake.set)
