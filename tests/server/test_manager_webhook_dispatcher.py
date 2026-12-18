"""Backoff math and the structured delivery log."""

from __future__ import annotations

import logging
import socket
import uuid
from unittest.mock import Mock

import httpx
import pytest

from omnigent.entities import LifecycleOutboxEvent
from omnigent.server.manager_webhook_dispatcher import (
    _BACKOFF_BASE_SECONDS,
    _BACKOFF_CAP_SECONDS,
    _CLAIM_BATCH_SIZE,
    _batch_limits,
    _deliver_one,
    _log_attempt,
    _run_once,
    backoff_seconds,
)
from omnigent.server.server_config import reset_manager_webhook_config_cache


def test_backoff_is_full_jitter_and_capped() -> None:
    for attempt in range(12):
        cap = min(_BACKOFF_CAP_SECONDS, _BACKOFF_BASE_SECONDS * (2**attempt))
        samples = [backoff_seconds(attempt) for _ in range(30)]
        assert min(samples) >= cap * 0.5
        assert max(samples) <= cap
        assert min(samples) < max(samples)


def test_batch_lease_covers_sequential_request_deadlines() -> None:
    assert _batch_limits(0.2) == (_CLAIM_BATCH_SIZE, 60)
    assert _batch_limits(10) == (4, 60)
    assert _batch_limits(120) == (1, 151)


async def test_delivery_refuses_non_public_dns_before_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.2", 443))],
    )
    monkeypatch.setenv("OMNIGENT_MANAGER_WEBHOOK_SECRET", "test-key")
    event = LifecycleOutboxEvent(
        id=uuid.uuid4().hex,
        session_id="ab" * 16,
        event_type="session.failed",
        transition_key="turn:1:failed",
        sequence=1,
        event_version=1,
        payload="{}",
        status="leased",
        attempt_count=1,
        next_attempt_at=1,
        created_at=1,
        workspace_id=0,
    )
    store = Mock()
    transport = Mock(side_effect=AssertionError("unexpected HTTP delivery"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        await _deliver_one(
            client,
            store,
            event,
            endpoint="https://receiver.example.com/hook",
            key_id=None,
            timeout_seconds=2,
            max_attempts=3,
            extra_headers={},
        )
    transport.assert_not_called()
    assert store.mark_delivery_failed.call_args.kwargs["error_code"] == "callback_rejected"


def test_delivery_log_has_no_body_or_signature(caplog: object) -> None:
    event = LifecycleOutboxEvent(
        id=uuid.uuid4().hex,
        session_id="ab" * 16,
        event_type="session.failed",
        transition_key="turn:1:failed",
        sequence=3,
        event_version=1,
        payload='{"summary":"secret=hunter2"}',
        status="leased",
        attempt_count=2,
        next_attempt_at=1,
        created_at=1,
        workspace_id=0,
    )
    caplog.set_level(logging.INFO, logger="omnigent.server.manager_webhook_dispatcher")  # type: ignore[attr-defined]
    _log_attempt(
        event,
        outcome="rejected",
        latency_ms=12.4,
        http_status=500,
        error_code="http_error",
        endpoint_host="bot.example.com",
    )
    _log_attempt(
        event,
        outcome="error",
        latency_ms=0,
        http_status=None,
        error_code="contains_secret_value",
        endpoint_host="bot.example.com",
    )
    records = caplog.records  # type: ignore[attr-defined]
    assert len(records) == 2
    rendered = " ".join(record.getMessage() for record in records)
    assert "hunter2" not in rendered
    assert "v1=" not in rendered
    assert records[0].outcome == "rejected"
    assert records[0].endpoint_host == "bot.example.com"
    assert records[0].event_id == event.id
    assert records[1].error_code == "[redacted]"


async def test_disabled_dispatcher_does_not_touch_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Store:
        def reclaim_expired_leases(self, *, now: int) -> int:
            del now
            raise AssertionError("disabled dispatcher touched the store")

        def claim_batch(self, **_kwargs: object) -> list[object]:
            raise AssertionError("disabled dispatcher touched the store")

    monkeypatch.delenv("OMNIGENT_CONFIG", raising=False)
    reset_manager_webhook_config_cache()
    claimed = await _run_once(None, _Store(), lease_owner="host:1")  # type: ignore[arg-type]
    assert claimed == -1
