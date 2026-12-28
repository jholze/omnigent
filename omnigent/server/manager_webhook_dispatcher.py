"""Background delivery of the session-lifecycle outbox.

One task per server process. Inserts wake it through an ``asyncio.Event``
so ``session.awaiting_decision`` leaves the process well under a second.
The idle poll remains as the fallback for retries and for rows that were
pending when the process started. While the feature is disabled the loop
does not touch the store; it only re-checks the config on a slow timer.

HTTP delivery never runs on the request or agent path. A slow receiver
only occupies this task.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import socket
import time
from contextlib import suppress

import httpx

from omnigent.entities import LifecycleOutboxEvent
from omnigent.runtime.telemetry import _REDACT_KEY_SUBSTRINGS
from omnigent.server import manager_webhook_signing as signing
from omnigent.server.agent_account_tokens import webhook_host
from omnigent.server.bot_push import CallbackRequest, pin_request
from omnigent.server.server_config import ManagerWebhookConfigError, manager_webhook_config
from omnigent.stores.session_lifecycle_store import SessionLifecycleStore

_logger = logging.getLogger(__name__)

_IDLE_POLL_SECONDS = 2.0
_DISABLED_POLL_SECONDS = 30.0
_CLAIM_BATCH_SIZE = 25
_LEASE_SECONDS = 60
_BACKOFF_BASE_SECONDS = 5.0
_BACKOFF_CAP_SECONDS = 15 * 60.0

_wake_event: asyncio.Event | None = None
_wake_loop: asyncio.AbstractEventLoop | None = None


def backoff_seconds(attempt: int) -> float:
    """Full-jitter exponential delay for a 1-based attempt count.

    The cap is 15 minutes. Dead-lettered rows keep using this schedule.
    """
    capped = min(_BACKOFF_CAP_SECONDS, _BACKOFF_BASE_SECONDS * (2**attempt))
    return capped * random.uniform(0.5, 1.0)


def request_delivery() -> None:
    """Wake the dispatcher if it is running. Safe to call from any thread."""
    event = _wake_event
    loop = _wake_loop
    if event is None or loop is None:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        event.set()
        return
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        # Loop already closed. The next process start drains pending rows.
        return


def reset_dispatcher_for_tests() -> None:
    """Drop the wake handle so a finished test cannot signal a dead loop."""
    global _wake_event, _wake_loop
    _wake_event = None
    _wake_loop = None


def render_delivery_body(event: LifecycleOutboxEvent) -> str:
    """JSON body actually signed and transmitted for one outbox row."""
    return json.dumps(
        {
            "event_id": event.id,
            "event_version": event.event_version,
            "event_type": event.event_type,
            "workspace_id": event.workspace_id,
            "session_id": event.session_id,
            "sequence": event.sequence,
            "occurred_at": event.created_at,
            "data": json.loads(event.payload),
        },
        separators=(",", ":"),
    )


def _redact_for_log(value: str) -> str:
    lowered = value.lower()
    if any(token in lowered for token in _REDACT_KEY_SUBSTRINGS):
        return "[redacted]"
    return value


def _batch_limits(timeout_seconds: float) -> tuple[int, int]:
    budget = _LEASE_SECONDS * 0.8
    limit = max(1, min(_CLAIM_BATCH_SIZE, int(budget // timeout_seconds)))
    lease = max(_LEASE_SECONDS, int(timeout_seconds * 1.25) + 1)
    return limit, lease


def _log_attempt(
    event: LifecycleOutboxEvent,
    *,
    outcome: str,
    latency_ms: float,
    http_status: int | None,
    error_code: str | None,
    endpoint_host: str | None,
) -> None:
    """One structured line per attempt. Never includes the body, signature, or URL."""
    _logger.info(
        "manager_webhook delivery attempt",
        extra={
            "event_id": event.id,
            "workspace_id": event.workspace_id,
            "session_id": event.session_id,
            "sequence": event.sequence,
            "attempt_count": event.attempt_count,
            "event_type": event.event_type,
            "outcome": outcome,
            "latency_ms": round(latency_ms, 1),
            "http_status": http_status,
            "error_code": _redact_for_log(error_code) if error_code else None,
            "endpoint_host": endpoint_host,
        },
    )


async def _fail(
    store: SessionLifecycleStore,
    event: LifecycleOutboxEvent,
    *,
    max_attempts: int,
    error_code: str,
    error_message: str,
    http_status: int | None = None,
) -> None:
    await asyncio.to_thread(
        store.mark_delivery_failed,
        event.id,
        workspace_id=event.workspace_id,
        next_attempt_at=int(time.time()) + int(backoff_seconds(event.attempt_count)),
        dead_letter_after_attempts=max_attempts,
        http_status=http_status,
        error_code=error_code,
        error_message=error_message[:256],
        lease_owner=event.lease_owner,
    )


async def _deliver_one(
    client: httpx.AsyncClient,
    store: SessionLifecycleStore,
    event: LifecycleOutboxEvent,
    *,
    endpoint: str,
    key_id: str | None,
    timeout_seconds: float,
    max_attempts: int,
    extra_headers: dict[str, str],
) -> None:
    raw_json_body = render_delivery_body(event)
    secret = signing.current_signing_key()
    started = time.monotonic()
    host = webhook_host(endpoint, allow_http=True)
    if secret is None:
        await _fail(
            store,
            event,
            max_attempts=max_attempts,
            error_code="missing_signing_key",
            error_message=f"{signing.SECRET_ENV_VAR} is not set",
        )
        _log_attempt(
            event,
            outcome="error",
            latency_ms=0.0,
            http_status=None,
            error_code="missing_signing_key",
            endpoint_host=host,
        )
        return
    timestamp = int(time.time())
    signature = signing.sign(
        secret=secret,
        timestamp=timestamp,
        event_id=event.id,
        raw_json_body=raw_json_body,
    )
    headers = signing.build_headers(
        event_id=event.id,
        event_type=event.event_type,
        attempt=event.attempt_count,
        timestamp=timestamp,
        key_id=key_id,
        signature=signature,
    )
    for name, value in extra_headers.items():
        headers.setdefault(name, value)
    error_code = None
    http_status = None
    try:
        async with asyncio.timeout(timeout_seconds):
            request = await asyncio.to_thread(
                pin_request,
                CallbackRequest(endpoint, raw_json_body, headers),
                allow_localhost=True,
            )
            if isinstance(request, str):
                error_code = request
            else:
                async with client.stream(
                    "POST",
                    request.url,
                    content=request.body,
                    headers=request.headers,
                    timeout=timeout_seconds,
                    extensions={"sni_hostname": request.sni_hostname}
                    if request.sni_hostname
                    else None,
                ) as response:
                    http_status = response.status_code
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
        error_code = type(exc).__name__
    if error_code is not None:
        latency_ms = (time.monotonic() - started) * 1000
        await _fail(
            store,
            event,
            max_attempts=max_attempts,
            error_code=error_code,
            error_message="Manager webhook request failed",
        )
        _log_attempt(
            event,
            outcome="transport_error",
            latency_ms=latency_ms,
            http_status=None,
            error_code=error_code,
            endpoint_host=host,
        )
        return
    latency_ms = (time.monotonic() - started) * 1000
    assert http_status is not None
    if 200 <= http_status < 300:
        await asyncio.to_thread(
            store.mark_delivered,
            event.id,
            workspace_id=event.workspace_id,
            delivered_at=int(time.time()),
            http_status=http_status,
            lease_owner=event.lease_owner,
        )
        _log_attempt(
            event,
            outcome="delivered",
            latency_ms=latency_ms,
            http_status=http_status,
            error_code=None,
            endpoint_host=host,
        )
        return
    await _fail(
        store,
        event,
        max_attempts=max_attempts,
        http_status=http_status,
        error_code="http_error",
        error_message=f"manager returned {http_status}",
    )
    _log_attempt(
        event,
        outcome="rejected",
        latency_ms=latency_ms,
        http_status=http_status,
        error_code="http_error",
        endpoint_host=host,
    )


async def _run_once(
    client: httpx.AsyncClient,
    store: SessionLifecycleStore,
    *,
    lease_owner: str,
) -> int:
    """Claim and deliver.

    Returns the number of rows claimed, or ``-1`` when the feature is
    disabled or the config is invalid. That path does not touch the store.
    """
    try:
        config = manager_webhook_config()
    except (ManagerWebhookConfigError, ValueError):
        _logger.warning("manager_webhook config invalid; dispatcher idling")
        return -1
    if not config.enabled or config.endpoint is None:
        return -1
    now = int(time.time())
    reclaimed = await asyncio.to_thread(store.reclaim_expired_leases, now=now)
    if reclaimed:
        _logger.info("manager_webhook reclaimed %d expired lease(s)", reclaimed)
    limit, lease = _batch_limits(config.timeout_seconds)
    claimed = await asyncio.to_thread(
        store.claim_batch,
        limit=limit,
        now=now,
        lease_owner=lease_owner,
        lease_seconds=lease,
    )
    extra = dict(config.extra_headers)
    for event in claimed:
        await _deliver_one(
            client,
            store,
            event,
            endpoint=config.endpoint,
            key_id=config.key_id,
            timeout_seconds=config.timeout_seconds,
            max_attempts=config.max_attempts,
            extra_headers=extra,
        )
    return len(claimed)


async def run_dispatcher(store: SessionLifecycleStore, *, lease_owner: str) -> None:
    """Run until cancelled. Binds the wake event to this task's loop."""
    global _wake_event, _wake_loop
    loop = asyncio.get_running_loop()
    _wake_loop = loop
    # Wait on this task's own event: another server in the same process may
    # replace the module global from a different loop.
    own_event = asyncio.Event()
    _wake_event = own_event
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            while True:
                try:
                    claimed_count = await _run_once(client, store, lease_owner=lease_owner)
                except Exception:  # one bad cycle must not kill the dispatcher
                    _logger.exception("manager_webhook dispatcher cycle failed")
                    claimed_count = 0
                if claimed_count > 0:
                    continue
                event = own_event
                # Disabled (or invalid) config must not poll SQLite. A slow
                # wait still notices a later enable without a process restart.
                timeout = _DISABLED_POLL_SECONDS if claimed_count < 0 else _IDLE_POLL_SECONDS
                try:
                    await asyncio.wait_for(event.wait(), timeout=timeout)
                except TimeoutError:
                    pass
                else:
                    event.clear()
    finally:
        if _wake_loop is loop:
            reset_dispatcher_for_tests()


def start_dispatcher(store: SessionLifecycleStore) -> asyncio.Task[None]:
    """Start the process-local dispatcher task."""
    lease_owner = f"{socket.gethostname()}:{os.getpid()}"
    return asyncio.create_task(
        run_dispatcher(store, lease_owner=lease_owner),
        name="manager-webhook-dispatcher",
    )


async def cancel_dispatcher(task: asyncio.Task[None]) -> None:
    """Cancel the dispatcher and wait for it to finish."""
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
