"""Lazy-on-read reconciliation of orphaned "running" sessions.

Targeted, fast coverage for the two route-layer fixes that keep a
runner-less session from being stuck as "running" forever:

* ``GET /v1/sessions`` (``routes_core.list_sessions``) settles a row that
  still reads running/waiting but whose runner is confirmed gone.
* ``POST /v1/sessions/{id}/events`` with ``stop_session``
  (``routes_events``) settles the same orphaned row instead of returning a
  false success over a still-"running" row.

Both route through :func:`reconcile_orphaned_running_status`, whose own
``failed``-sticky invariant is unit-tested directly.

The reconciliation only fires when the runner is confirmed gone from every
replica (no live tunnel here AND ``runner_last_seen`` stale past the TTL);
each facet is paired with a fresh-runner control that must be left running,
proving the grace-window guard.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine, Iterator
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversationMetadata, SqlHost, current_workspace_id
from omnigent.db.enum_codecs import encode_session_live_status
from omnigent.db.utils import generate_agent_id, get_or_create_engine, now_epoch
from omnigent.server import orphaned_turn_sweep, session_outbox, stall_watchdog
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.host_session_recovery import HostSessionRecoverer
from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import helpers, orchestration
from omnigent.server.routes._sessions.helpers import (
    SessionLiveness,
    _session_status_cache,
    reconcile_orphaned_running_status,
)
from omnigent.server.routes._sessions.orchestration import HOST_OFFLINE_HOLD_S
from omnigent.server.schemas import ErrorDetail
from omnigent.session_recovery import RECOVERY_LABEL_PREFIX, SessionRecovery
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import (
    RUN_INTERRUPTED_AT_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    UNDELIVERED_STOP_RUNNER_LABEL_KEY,
    runner_seen_is_fresh,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.host_store import HostStore
from tests._helpers.polling import poll_until_async
from tests.server.helpers import create_test_session


def _seed_running_session(db_uri: str, *, runner_fresh: bool) -> str:
    """Seed a session persisted as ``running`` with a bound runner.

    :param db_uri: SQLite database URI shared with the test app.
    :param runner_fresh: When ``True``, stamp ``runner_last_seen`` now so
        the runner reads reachable (alive on another replica within the
        grace window); when ``False``, stamp an expired heartbeat.
    :returns: The seeded session/conversation id.
    """
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(
        agent_id,
        name=f"orphan-agent-{agent_id}",
        bundle_location="test:///bundle",
    )
    conv = conv_store.create_conversation(agent_id=agent_id)
    runner_id = f"runner_{conv.id}"
    assert conv_store.set_runner_id(conv.id, runner_id)
    conv_store.set_session_live_status(conv.id, "running")
    age = 0 if runner_fresh else RUNNER_LIVENESS_TTL_S + 1
    conv_store.touch_runner_liveness([runner_id], now_epoch() - age)
    # Ensure no stale relay-cache entry: the reconciliation's suspect gate
    # is a cache MISS (the "running" came from the DB mirror, not a runner
    # this replica is actively relaying).
    _session_status_cache.pop(conv.id, None)
    return conv.id


@pytest.fixture(autouse=True)
def _isolate_status_cache() -> Iterator[None]:
    """Keep the module-level relay status cache from leaking across tests."""
    snapshot = dict(_session_status_cache)
    yield
    _session_status_cache.clear()
    _session_status_cache.update(snapshot)


def _record_failures(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Collect ``(session_id, error_code)`` of every ``session.failed`` recorded."""
    failures: list[tuple[str, str]] = []

    def record(*, session_id: str, error_code: str, **_: object) -> None:
        failures.append((session_id, error_code))

    monkeypatch.setattr(session_outbox, "record_session_failed", record)
    return failures


async def _drain_outbox_writes() -> None:
    """Wait for outbox writes already queued on the single writer thread."""
    written = asyncio.Event()
    loop = asyncio.get_running_loop()

    def mark_written() -> None:
        loop.call_soon_threadsafe(written.set)

    session_outbox.schedule_outbox_write(mark_written)
    await asyncio.wait_for(written.wait(), 5)


# ── reconcile_orphaned_running_status helper ─────────────────────────────


def test_reconcile_is_conditional_and_marks_scheduled_run_incomplete(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a stale running row settles, and a scheduled fire fails."""
    from omnigent.server import session_live_state

    sid = _seed_running_session(db_uri, runner_fresh=False)
    store = SqlAlchemyConversationStore(db_uri)
    completions: list[tuple[str, str, str | None]] = []

    def _record_completion(
        conversation_id: str,
        status: str,
        *,
        error_code: str | None = None,
        error: str | None = None,
    ) -> None:
        del error
        completions.append((conversation_id, status, error_code))

    monkeypatch.setattr(session_live_state, "persist_scheduled_run_completion", _record_completion)

    assert reconcile_orphaned_running_status(sid, store, int(time.time()) - 90)
    assert store.get_conversation(sid).live_status == "idle"  # type: ignore[union-attr]
    assert _session_status_cache[sid] == "idle"
    assert completions == [(sid, "failed", "incomplete")]
    assert not reconcile_orphaned_running_status(sid, store, int(time.time()) - 90)

    fresh_sid = _seed_running_session(db_uri, runner_fresh=True)
    assert not reconcile_orphaned_running_status(fresh_sid, store, int(time.time()) - 90)
    fresh = store.get_conversation(fresh_sid)
    assert fresh is not None
    assert fresh.live_status == "running"


@pytest.mark.parametrize(
    ("enabled", "phase"),
    [
        pytest.param(False, None, id="opt-out"),
        pytest.param(True, None, id="opt-in"),
        pytest.param(True, "stopped", id="stopped"),
        pytest.param(True, "failed", id="failed"),
    ],
)
@pytest.mark.parametrize("path", ["orphan", "offline"])
async def test_interruption_evidence_is_retained_independently_of_opt_in(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    phase: Literal["stopped", "failed"] | None,
    path: str,
) -> None:
    sid = _seed_running_session(db_uri, runner_fresh=False)
    store = SqlAlchemyConversationStore(db_uri)
    host_id = "a" * 32
    store.set_host_id(sid, host_id, workspace="/workspace")
    conv = store.get_conversation(sid)
    assert conv is not None and conv.runner_id is not None
    store.touch_runner_liveness([conv.runner_id], now_epoch() - RUNNER_LIVENESS_TTL_S - 1)
    conv = store.get_conversation(sid)
    assert conv is not None and conv.runner_id is not None
    previous = SessionRecovery(
        host_id, conv.runner_id, now_epoch(), phase=phase or "active", response_id="turn"
    )
    if previous is not None:
        assert store.replace_session_recovery(sid, None, previous)
    config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.test",
            launcher_factory=Mock(),
            token_ttl_s=3600,
            provider="test",
            host_config={"host": {"recover_interrupted_sessions": enabled}},
        )
    )
    service = HostSessionRecoverer(
        store,
        Mock(
            get=Mock(
                return_value=SimpleNamespace(
                    owner="local", hello=SimpleNamespace(recover_interrupted_sessions=enabled)
                )
            )
        ),
        Mock(
            get_host=Mock(
                return_value=SimpleNamespace(
                    deleted_at=None, sandbox_provider=None, user_id="local"
                )
            )
        ),
        Mock(),
        Mock(),
        sandbox_config=config,
        deployment_gate=True,
    )
    publish_status = Mock()
    monkeypatch.setattr(helpers, "_publish_status", publish_status)
    monkeypatch.setattr(orchestration, "_publish_status", publish_status)
    error = ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly.")
    if path == "orphan":
        assert reconcile_orphaned_running_status(
            sid, store, int(time.time()) - 90, host_session_recoverer=service
        )
    else:
        await orchestration._mark_runner_sessions_offline_impl(
            [conv], error, store, host_session_recoverer=service
        )
    recovery = store.get_session_recovery(sid)
    if phase is None:
        assert recovery is not None
        assert (recovery.host_id, recovery.runner_id, recovery.phase) == (
            host_id,
            conv.runner_id,
            "pending",
        )
        if enabled:
            publish_status.assert_not_called()
    else:
        assert recovery == previous
        current = store.get_conversation(sid)
        assert current is not None
        assert not any(key.startswith(RECOVERY_LABEL_PREFIX) for key in current.labels)
        if path == "orphan":
            publish_status.assert_called_once_with(
                sid, "idle", persist_live_status=False, scheduled_run_outcome="failed"
            )
        else:
            publish_status.assert_called_once_with(
                sid,
                "failed",
                error,
                failure_origin="runner_offline_sweep",
                disconnect_evidence=None,
            )


# ── Facet 1: GET /v1/sessions settles orphaned "running" rows ────────────


async def test_list_reconciles_orphaned_running_session(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A persisted-running session whose runner is confirmed gone reads
    "idle" in the list, not a phantom "running"."""
    session_id = _seed_running_session(db_uri, runner_fresh=False)

    resp = await client.get("/v1/sessions")
    assert resp.status_code == 200
    item = next(s for s in resp.json()["data"] if s["id"] == session_id)
    assert item["status"] == "idle"


async def test_list_leaves_running_session_with_fresh_runner(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A running session whose runner is fresh (alive on another replica
    within the grace window) is left running — the reconciliation must not
    fire while the runner could still be executing the turn."""
    session_id = _seed_running_session(db_uri, runner_fresh=True)

    resp = await client.get("/v1/sessions")
    assert resp.status_code == 200
    item = next(s for s in resp.json()["data"] if s["id"] == session_id)
    assert item["status"] == "running"


@pytest.mark.parametrize("binding", ["legacy-hostless", "hostless", "local-host"])
async def test_disconnect_grace_resets_on_reconnect_and_expires_once(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    binding: str,
) -> None:
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "orphaned_turn_sweep"})
    failures = _record_failures(monkeypatch)
    notify = Mock()
    monkeypatch.setattr(orchestration.session_triggers, "notify", notify)
    session_id = _seed_running_session(db_uri, runner_fresh=True)
    runner_id = f"runner_{session_id}"
    owner = SqlAlchemyConversationStore(db_uri)
    clock = Mock(wraps=time)
    monkeypatch.setattr(orchestration, "time", clock)
    start = now_epoch()
    if binding == "local-host":
        app.state.host_registry = _registry({_HOST_ID: start - 120})
        owner.set_host_id(session_id, _HOST_ID, workspace="/work/repo")

    # B misses the first reconnect entirely. The second saves the turn, then
    # the final drop is permanent. A late first read must not restart grace.
    legacy = binding == "legacy-hostless"
    for elapsed in (0, 80, 85, 91, 92, 100, 189, 190, 191):
        clock.time.return_value = start + elapsed
        clock.monotonic.return_value = start + elapsed
        if elapsed in (0, 85, 100):
            owner.clear_runner_liveness(
                runner_id, disconnected_at=None if legacy else start + elapsed
            )
            assert owner.get_runner_liveness(session_id) == (runner_id, None)
            assert (
                owner.get_session_connectivity([session_id])[session_id].runner_last_seen is None
            )
            if not legacy and elapsed != 0:
                continue
        if elapsed in (80, 92):
            owner.touch_runner_liveness([runner_id], start + elapsed)
            if not legacy and elapsed == 80:
                continue
        assert (await client.get("/v1/sessions")).is_success
        await _drain_outbox_writes()
        row = owner.get_conversation(session_id)
        expired = elapsed >= 190
        assert row and row.live_status == ("idle" if expired else "running")
        assert bool(row.labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)) is expired
        assert failures == ([(session_id, "runner_disconnected")] if expired else [])
        if expired:
            notify.assert_called_once_with("turn.failed", session_id)
        else:
            notify.assert_not_called()


@pytest.mark.parametrize("fail_once", [False, True])
async def test_list_reports_the_turn_an_orphaned_session_lost(
    app: FastAPI,
    fail_once: bool,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lost turn reaches subscribers once and is offered for resume."""
    failures = _record_failures(monkeypatch)
    session_id = _seed_running_session(db_uri, runner_fresh=False)

    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "orphaned_turn_sweep"})
    notify = Mock()
    monkeypatch.setattr(orchestration.session_triggers, "notify", notify)
    get_labels = SqlAlchemyConversationStore.get_labels
    set_labels = SqlAlchemyConversationStore.set_labels
    reads = writes = 0

    def read_labels(
        self: SqlAlchemyConversationStore, conversation_id: str, keys: tuple[str, ...]
    ) -> dict[str, str]:
        nonlocal reads
        if conversation_id == session_id and keys == (UNDELIVERED_STOP_RUNNER_LABEL_KEY,):
            reads += 1
            if fail_once and reads == 1:
                raise TimeoutError
        return get_labels(self, conversation_id, keys)

    def write_labels(
        self: SqlAlchemyConversationStore, conversation_id: str, updates: dict[str, str]
    ) -> None:
        nonlocal writes
        if conversation_id == session_id and RUN_INTERRUPTED_AT_LABEL_KEY in updates:
            writes += 1
            if fail_once and writes == 1:
                raise TimeoutError
        set_labels(self, conversation_id, updates)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_labels", read_labels)
    monkeypatch.setattr(SqlAlchemyConversationStore, "set_labels", write_labels)
    for _ in range(2):
        assert (await client.get("/v1/sessions")).status_code == 200
    assert reads == writes == 1 + int(fail_once)
    notify.assert_called_once_with("turn.failed", session_id)

    await _drain_outbox_writes()
    assert failures == [(session_id, "runner_disconnected")]
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert int(conv.labels[RUN_INTERRUPTED_AT_LABEL_KEY]) > 0


@pytest.mark.parametrize("child", [False, True])
async def test_disabled_read_settles_without_reporting_unmarked_legacy_stop(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    child: bool,
) -> None:
    app.state.feature_flags = resolve_feature_flags({})
    failures = _record_failures(monkeypatch)
    notify = Mock()
    monkeypatch.setattr(orchestration.session_triggers, "notify", notify)
    if child:
        parent_id, session_id = _seed_running_child(db_uri, runner_fresh=False)
        path = f"/v1/sessions/{parent_id}/child_sessions"
    else:
        session_id = _seed_running_session(db_uri, runner_fresh=False)
        path = "/v1/sessions"
        # Disabling the feature also ignores an outstanding dated disconnect.
        SqlAlchemyConversationStore(db_uri).clear_runner_liveness(
            f"runner_{session_id}", disconnected_at=now_epoch()
        )
    assert (await client.get(path)).status_code == 200
    await _drain_outbox_writes()
    row = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert row and row.live_status == "idle"
    assert not row.labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)
    assert failures == []
    notify.assert_not_called()


# ── Facet 2: stop_session settles instead of false-succeeding ────────────


async def test_stop_reconciles_orphaned_running_session(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping a runner-less session that still reads "running" settles it
    to idle so the 2xx success is honest, not a phantom stop over a
    still-"running" row."""
    failures = _record_failures(monkeypatch)
    session_id = _seed_running_session(db_uri, runner_fresh=False)

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "stop_session", "data": {}},
    )
    assert 200 <= resp.status_code < 300
    # The stop handler settles the status synchronously via the publish
    # chokepoint; assert the cache directly so this isolates the stop-path
    # fix from the list-path fix.
    assert _session_status_cache.get(session_id) == "idle"
    await _drain_outbox_writes()
    assert failures == [], "the user ended this turn, so nothing was lost"


async def test_stop_leaves_running_session_with_fresh_runner(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A stop that can't reach a still-fresh runner does NOT force the
    session idle — it might be executing on another replica within the
    grace window."""
    session_id = _seed_running_session(db_uri, runner_fresh=True)

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "stop_session", "data": {}},
    )
    assert 200 <= resp.status_code < 300
    # No reconciliation fired: the relay cache was never written to idle.
    assert _session_status_cache.get(session_id) != "idle"


# ── Facet 3: GET child_sessions settles orphaned "running" children ──────


def _seed_running_child(db_uri: str, *, runner_fresh: bool) -> tuple[str, str]:
    """Seed a parent session and a sub-agent child persisted as ``running``.

    :returns: ``(parent_id, child_id)``.
    """
    parent_id = _seed_running_session(db_uri, runner_fresh=True)
    conv_store = SqlAlchemyConversationStore(db_uri)
    parent = conv_store.get_conversation(parent_id)
    assert parent is not None
    child = conv_store.create_conversation(
        agent_id=parent.agent_id,
        kind="sub_agent",
        parent_conversation_id=parent_id,
        title="coder:auth",
    )
    runner_id = f"runner_{child.id}"
    assert conv_store.set_runner_id(child.id, runner_id)
    conv_store.set_session_live_status(child.id, "running")
    if runner_fresh:
        conv_store.touch_runner_liveness([runner_id], int(time.time()))
    _session_status_cache.pop(child.id, None)
    return parent_id, child.id


async def test_child_sessions_reconciles_orphaned_running_child(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Runners poll this list for in-flight sub-agents, so a child whose
    runner is confirmed gone must read settled there too, as in the list."""
    parent_id, child_id = _seed_running_child(db_uri, runner_fresh=False)

    resp = await client.get(f"/v1/sessions/{parent_id}/child_sessions")
    assert resp.status_code == 200
    row = next(c for c in resp.json()["data"] if c["id"] == child_id)
    assert row["busy"] is False
    assert row["current_task_status"] == "completed"


# ── Facet 4: hostless sub-agents inherit their parent's sleeping-host hold ──

_HOST_ID = "ab" * 16


def _seed_hostless_child_of_host_bound_parent(db_uri: str, *, host_age_s: int) -> tuple[str, str]:
    """Seed a host-bound parent with an expired heartbeat and a hostless child.

    The child copies the parent's runner but has no host binding of its own.
    The parent's host is offline, with its row last seen ``host_age_s`` ago.

    :returns: ``(parent_id, child_id)``.
    """
    parent_id = _seed_running_session(db_uri, runner_fresh=False)
    conv_store = SqlAlchemyConversationStore(db_uri)
    parent = conv_store.get_conversation(parent_id)
    assert parent is not None
    assert parent.runner_id is not None
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(_HOST_ID, "laptop", "alice@example.com")
    conv_store.set_host_id(parent_id, _HOST_ID, workspace="/work/repo")
    host_store.set_offline(_HOST_ID)
    with Session(get_or_create_engine(db_uri)) as session:
        session.execute(
            update(SqlHost)
            .where(SqlHost.workspace_id == current_workspace_id(), SqlHost.host_id == _HOST_ID)
            .values(updated_at=now_epoch() - host_age_s)
        )
        session.commit()
    child = conv_store.create_conversation(
        agent_id=parent.agent_id,
        kind="sub_agent",
        parent_conversation_id=parent_id,
        title="coder:auth",
    )
    assert conv_store.set_runner_id(child.id, parent.runner_id)
    conv_store.set_session_live_status(child.id, "running")
    _session_status_cache.pop(child.id, None)
    return parent_id, child.id


async def test_child_sessions_holds_hostless_child_within_parent_host_hold(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A hostless child whose parent's host is asleep inside the hold keeps running.

    Its runner's heartbeat is expired and no local status entry remains, so
    only the inherited host hold can keep the child from settling.
    """
    app.state.host_store = HostStore(db_uri)
    parent_id, child_id = _seed_hostless_child_of_host_bound_parent(db_uri, host_age_s=60)

    resp = await client.get(f"/v1/sessions/{parent_id}/child_sessions")
    assert resp.status_code == 200
    row = next(c for c in resp.json()["data"] if c["id"] == child_id)
    assert row["current_task_status"] != "completed"
    child = SqlAlchemyConversationStore(db_uri).get_conversation(child_id)
    assert child is not None
    assert child.live_status == "running"


async def test_child_sessions_settles_hostless_child_after_parent_host_hold_expires(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Once the parent's host has been offline past the hold, the child settles."""
    app.state.host_store = HostStore(db_uri)
    expired_age_s = int(HOST_OFFLINE_HOLD_S) + 2 * RUNNER_LIVENESS_TTL_S + 60
    parent_id, child_id = _seed_hostless_child_of_host_bound_parent(
        db_uri, host_age_s=expired_age_s
    )

    resp = await client.get(f"/v1/sessions/{parent_id}/child_sessions")
    assert resp.status_code == 200
    row = next(c for c in resp.json()["data"] if c["id"] == child_id)
    assert row["busy"] is False
    assert row["current_task_status"] == "completed"


async def test_child_sessions_leaves_child_with_fresh_runner(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A child whose runner is fresh reads in-flight from the persisted status
    even on a replica whose status cache has no entry for it."""
    parent_id, child_id = _seed_running_child(db_uri, runner_fresh=True)

    resp = await client.get(f"/v1/sessions/{parent_id}/child_sessions")
    assert resp.status_code == 200
    row = next(c for c in resp.json()["data"] if c["id"] == child_id)
    assert row["busy"] is True
    assert row["current_task_status"] == "in_progress"


# ── Facet 5: a starting server settles what died while it was down ───────


def _registry(connected: dict[str, float]) -> Mock:
    """A host registry over ``{host_id: connected_at}``, which the test may change."""

    def get(host_id: str) -> SimpleNamespace | None:
        if host_id not in connected:
            return None
        return SimpleNamespace(connected_at=connected[host_id])

    return Mock(get=Mock(side_effect=get))


def _sweep(db_uri: str, host_registry: Mock) -> Coroutine[None, None, None]:
    """Build the startup sweep over real stores with no runner connected."""
    store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)

    def liveness(session_ids: list[str]) -> dict[str, SessionLiveness]:
        rows = store.get_session_connectivity(session_ids)
        online = host_store.online_host_ids([row.host_id for row in rows.values() if row.host_id])
        return {
            session_id: SessionLiveness(
                runner_online=runner_seen_is_fresh(row.runner_last_seen),
                host_online=row.host_id in online if row.host_id else None,
            )
            for session_id, row in rows.items()
        }

    return orphaned_turn_sweep.sweep_orphaned_turns(
        is_enabled=lambda: True,
        stop=asyncio.Event(),
        conversation_store=store,
        liveness_lookup=liveness,
        host_store=host_store,
        host_registry=host_registry,
        host_session_recoverer=None,
    )


@pytest.mark.parametrize("dated", [False, True])
async def test_startup_sweep_reports_a_lost_turn_without_any_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, dated: bool
) -> None:
    """Only the top-level session whose runner is gone is settled and reported.

    A sub-agent stays ``running`` because its relaunched parent restores it.
    """
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    failures = _record_failures(monkeypatch)
    lost_id = _seed_running_session(db_uri, runner_fresh=False)
    SqlAlchemyConversationStore(db_uri).clear_runner_liveness(
        f"runner_{lost_id}", disconnected_at=now_epoch() + 1 if dated else None
    )
    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.05)
    live_id, child_id = _seed_running_child(db_uri, runner_fresh=False)

    await asyncio.wait_for(_sweep(db_uri, _registry({})), 10)

    await _drain_outbox_writes()
    assert failures == [(lost_id, "runner_disconnected")]
    rows = SqlAlchemyConversationStore(db_uri).get_conversations([lost_id, live_id, child_id])
    assert {row_id: row.live_status for row_id, row in rows.items()} == {
        lost_id: "idle",
        live_id: "running",
        child_id: "running",
    }


async def test_startup_sweep_includes_a_sub_agent_with_its_own_host(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relaunching the parent does not restore such a child, so its loss is reported."""
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    failures = _record_failures(monkeypatch)
    _parent_id, child_id = _seed_running_child(db_uri, runner_fresh=False)
    SqlAlchemyConversationStore(db_uri).set_host_id(child_id, _HOST_ID, workspace="/work/repo")
    long_connected: dict[str, float] = {_HOST_ID: time.time() - 2 * RUNNER_LIVENESS_TTL_S}

    await asyncio.wait_for(_sweep(db_uri, _registry(long_connected)), 10)

    await _drain_outbox_writes()
    assert failures == [(child_id, "runner_disconnected")]


async def test_startup_sweep_gives_a_returning_host_a_full_lease(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turn is held while its host is away and just back, then reported.

    The host's row still reads offline after it reconnects, as when a loaded
    machine writes heartbeats late, so only the live connection can end the hold.
    """
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    monkeypatch.setattr(orchestration, "HOST_OFFLINE_RECHECK_S", 0.01)
    failures = _record_failures(monkeypatch)
    session_id, _child_id = _seed_hostless_child_of_host_bound_parent(db_uri, host_age_s=60)
    connected: dict[str, float] = {}
    registry = _registry(connected)
    store = SqlAlchemyConversationStore(db_uri)

    async def next_polls(count: int) -> None:
        seen = registry.get.call_count
        while registry.get.call_count < seen + count:
            await asyncio.sleep(0.01)

    sweep = asyncio.create_task(_sweep(db_uri, registry))
    for connected_at in (None, time.time()):
        if connected_at is not None:
            connected[_HOST_ID] = connected_at
        await asyncio.wait_for(next_polls(4), 10)
        assert failures == []
        held = store.get_conversation(session_id)
        assert held is not None and held.live_status == "running"

    connected[_HOST_ID] = time.time() - 2 * RUNNER_LIVENESS_TTL_S
    await asyncio.wait_for(sweep, 10)

    await _drain_outbox_writes()
    assert failures == [(session_id, "runner_disconnected")]


@pytest.mark.parametrize("recovering", [False, True])
async def test_remote_reads_expire_grace_despite_continuous_host_heartbeats(
    recovering: bool,
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failures = _record_failures(monkeypatch)
    session_id = _seed_running_session(db_uri, runner_fresh=False)
    store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)
    app.state.host_store = host_store
    app.state.host_registry = _registry({})
    host_store.upsert_on_connect(_HOST_ID, "laptop", "alice@example.com")
    store.set_host_id(session_id, _HOST_ID, workspace="/work/repo")
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "orphaned_turn_sweep"})
    app.state.host_session_recoverer = Mock(enabled=Mock(return_value=False))
    if recovering:
        pending = SessionRecovery(
            _HOST_ID, f"runner_{session_id}", now_epoch(), phase="dispatching"
        )
        assert store.replace_session_recovery(session_id, None, pending)
    clock = Mock(wraps=time)
    monkeypatch.setattr(orchestration, "time", clock)
    start = time.monotonic()
    for elapsed in (0, 89, 90, 180, 3600, 300000):
        clock.monotonic.return_value = start + elapsed
        host_store.heartbeat(_HOST_ID)
        assert (await client.get("/v1/sessions")).status_code == 200
        await _drain_outbox_writes()
        row = store.get_conversation(session_id)
        expired = not recovering and elapsed >= orchestration.RUNNER_DISCONNECT_GRACE_S
        assert row and row.live_status == ("idle" if expired else "running")
        assert bool(row.labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)) is expired
        assert failures == ([(session_id, "runner_disconnected")] if expired else [])


async def test_sweep_rechecks_remote_host_when_grace_expires(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.05)
    failures = _record_failures(monkeypatch)
    session_id, _ = _seed_hostless_child_of_host_bound_parent(db_uri, host_age_s=60)
    HostStore(db_uri).upsert_on_connect(_HOST_ID, "laptop", "alice@example.com")
    await asyncio.wait_for(_sweep(db_uri, _registry({})), 5)
    await _drain_outbox_writes()
    assert failures == [(session_id, "runner_disconnected")]


async def test_remote_replica_defers_to_returning_host(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    failures = _record_failures(monkeypatch)
    session_id, _ = _seed_hostless_child_of_host_bound_parent(db_uri, host_age_s=60)
    owner = SqlAlchemyConversationStore(db_uri)
    HostStore(db_uri).upsert_on_connect(_HOST_ID, "laptop", "alice@example.com")
    returning = _registry({_HOST_ID: time.time()})
    remote = _registry({})
    waiting = asyncio.Barrier(3)
    resume = asyncio.Event()

    async def wait_for_runner(*args: object) -> None:
        await waiting.wait()
        await resume.wait()

    monkeypatch.setattr(orphaned_turn_sweep, "_wait_for_held_host", wait_for_runner)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(_sweep(db_uri, remote))
        tasks.create_task(_sweep(db_uri, returning))
        await waiting.wait()
        row = owner.get_conversation(session_id)
        assert row and row.runner_id and row.live_status == "running"
        owner.touch_runner_liveness([row.runner_id], now_epoch())
        resume.set()
    await _drain_outbox_writes()
    assert failures == []
    row = owner.get_conversation(session_id)
    assert row and row.live_status == "running"
    assert not row.labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)


@pytest.mark.parametrize("replacement", [True, False])
async def test_sweep_rechecks_binding_and_disconnect_in_conditional_update(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, replacement: bool
) -> None:
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    failures = _record_failures(monkeypatch)
    session_id = _seed_running_session(db_uri, runner_fresh=False)
    store = SqlAlchemyConversationStore(db_uri)
    settle = SqlAlchemyConversationStore.settle_orphaned_live_status

    def replace_before_update(
        self: SqlAlchemyConversationStore,
        conversation_id: str,
        stale_before: int,
        *,
        expected_runner_id: str | None = None,
        disconnected_before: int | None = None,
    ) -> bool:
        if replacement:
            assert store.replace_runner_id(session_id, "replacement")
            store.touch_runner_liveness(["replacement"], stale_before - 1)
        else:
            assert expected_runner_id is not None
            store.touch_runner_liveness([expected_runner_id], now_epoch())
            store.clear_runner_liveness(expected_runner_id, disconnected_at=now_epoch())
        return settle(
            self,
            conversation_id,
            stale_before,
            expected_runner_id=expected_runner_id,
            disconnected_before=disconnected_before,
        )

    monkeypatch.setattr(
        SqlAlchemyConversationStore, "settle_orphaned_live_status", replace_before_update
    )
    await asyncio.wait_for(_sweep(db_uri, _registry({})), 10)
    await _drain_outbox_writes()
    row = store.get_conversation(session_id)
    assert (
        row
        and row.runner_id == ("replacement" if replacement else f"runner_{session_id}")
        and row.live_status == "running"
    )
    assert not row.labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)
    assert failures == []


async def test_retry_excludes_new_sessions_and_replaced_runners(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    failures = _record_failures(monkeypatch)
    session_id, _ = _seed_hostless_child_of_host_bound_parent(db_uri, host_age_s=60)
    store = SqlAlchemyConversationStore(db_uri)
    connected: dict[str, float] = {}
    added: list[str] = []

    async def reconnect(*args: object) -> None:
        added.append(_seed_running_session(db_uri, runner_fresh=False))
        assert store.replace_runner_id(session_id, "replacement")
        connected[_HOST_ID] = time.time() - 2 * RUNNER_LIVENESS_TTL_S

    monkeypatch.setattr(orphaned_turn_sweep, "_wait_for_held_host", reconnect)
    await asyncio.wait_for(_sweep(db_uri, _registry(connected)), 10)
    await _drain_outbox_writes()
    assert len(added) == 1
    assert failures == []
    for key in [session_id, *added]:
        row = store.get_conversation(key)
        assert row and row.live_status == "running"


async def test_startup_sweep_survives_a_host_flap_during_its_pass(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host that drops during the pass and is back before the next poll still counts."""
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    monkeypatch.setattr(orchestration, "HOST_OFFLINE_RECHECK_S", 0.01)
    failures = _record_failures(monkeypatch)
    session_id, _child_id = _seed_hostless_child_of_host_bound_parent(db_uri, host_age_s=60)
    connected = SimpleNamespace(connected_at=time.time() - 2 * RUNNER_LIVENESS_TTL_S)
    lookups = iter([None])
    registry = Mock(
        get=Mock(side_effect=lambda _host_id: next(lookups, connected)),
        online_host_ids=Mock(return_value=[_HOST_ID]),
    )

    await asyncio.wait_for(_sweep(db_uri, registry), 10)

    await _drain_outbox_writes()
    assert failures == [(session_id, "runner_disconnected")]


async def test_cancelled_startup_sweep_releases_its_reconnect_lease(db_uri: str) -> None:
    """Shutdown inside the lease must not keep reads from settling afterwards."""
    sweep = asyncio.create_task(_sweep(db_uri, _registry({})))
    await asyncio.sleep(0)
    assert orchestration._startup_reconnect_leases == 1
    sweep.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sweep
    assert orchestration._startup_reconnect_leases == 0


@pytest.mark.parametrize("control", ["stop_session", "interrupt"])
@pytest.mark.parametrize("existing_marker", [False, True])
async def test_disabled_sweep_skips_stop_marker_write(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, control: str, existing_marker: bool
) -> None:
    app.state.feature_flags = resolve_feature_flags({})
    session_id = _seed_running_session(db_uri, runner_fresh=True)
    store = SqlAlchemyConversationStore(db_uri)
    if existing_marker:
        store.set_labels(session_id, {UNDELIVERED_STOP_RUNNER_LABEL_KEY: f"runner_{session_id}"})
    with patch.object(
        SqlAlchemyConversationStore,
        "set_labels",
        autospec=True,
        side_effect=SqlAlchemyConversationStore.set_labels,
    ) as writes:
        response = await client.post(
            f"/v1/sessions/{session_id}/events", json={"type": control, "data": {}}
        )
    assert response.is_success and response.json()["queued"] is False
    writes.assert_not_called()
    row = store.get_conversation(session_id)
    assert row is not None and row.live_status == "running"
    assert (UNDELIVERED_STOP_RUNNER_LABEL_KEY in row.labels) is existing_marker


@pytest.mark.parametrize("settle_by_stop", [False, True])
async def test_disabling_sweep_restores_recovery_despite_stop_marker(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, settle_by_stop: bool
) -> None:
    session_id = _seed_running_session(db_uri, runner_fresh=True)
    store = SqlAlchemyConversationStore(db_uri)
    recoverer = Mock(enabled=Mock(return_value=False))
    app.state.host_session_recoverer = recoverer
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "orphaned_turn_sweep"})
    events = f"/v1/sessions/{session_id}/events"
    assert (await client.post(events, json={"type": "interrupt", "data": {}})).is_success
    store.clear_runner_liveness(f"runner_{session_id}")
    app.state.feature_flags = resolve_feature_flags({})
    if settle_by_stop:
        assert (await client.post(events, json={"type": "stop_session", "data": {}})).is_success
    else:
        assert (await client.get("/v1/sessions")).is_success
    recoverer.record_interruption.assert_called_once()
    interrupted = recoverer.record_interruption.call_args.args[0]
    assert interrupted.labels[UNDELIVERED_STOP_RUNNER_LABEL_KEY] == interrupted.runner_id


async def test_send_clears_stop_marker_only_while_sweep_enabled(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = (await create_test_session(client))["id"]
    store = SqlAlchemyConversationStore(db_uri)
    runner_id = f"runner_{session_id}"
    assert store.set_runner_id(session_id, runner_id)
    store.set_labels(session_id, {UNDELIVERED_STOP_RUNNER_LABEL_KEY: runner_id})
    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(sessions, "_ensure_runner_relay_ready", AsyncMock(return_value=None))
    dispatch = AsyncMock(return_value=helpers._SessionEventDispatchResult(None, None))
    monkeypatch.setattr(sessions, "_dispatch_session_event_to_runner", dispatch)
    message = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    }
    with patch.object(
        SqlAlchemyConversationStore,
        "replace_label_if",
        autospec=True,
        side_effect=SqlAlchemyConversationStore.replace_label_if,
    ) as replacements:
        app.state.feature_flags = resolve_feature_flags({})
        response = await client.post(f"/v1/sessions/{session_id}/events", json=message)
        assert response.is_success and response.json()["queued"] is True, response.text
        replacements.assert_not_called()
        assert store.get_labels(session_id, (UNDELIVERED_STOP_RUNNER_LABEL_KEY,)) == {
            UNDELIVERED_STOP_RUNNER_LABEL_KEY: runner_id
        }

        app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "orphaned_turn_sweep"}
        )
        dispatch.return_value = helpers._SessionEventDispatchResult(None, None, accepted=False)
        response = await client.post(f"/v1/sessions/{session_id}/events", json=message)
        assert response.is_success, response.text
        replacements.assert_not_called()

        dispatch.return_value = helpers._SessionEventDispatchResult(None, None)
        response = await client.post(f"/v1/sessions/{session_id}/events", json=message)
        assert response.is_success and response.json()["queued"] is True, response.text
        replacements.assert_called_once()
        assert not store.get_labels(session_id, (UNDELIVERED_STOP_RUNNER_LABEL_KEY,))
    assert dispatch.await_count == 3


@pytest.mark.parametrize(
    ("control", "refused_send"),
    [("stop_session", False), ("interrupt", False), ("interrupt", True)],
)
async def test_turn_the_user_stopped_during_the_lease_is_not_reported(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    control: str,
    refused_send: bool,
) -> None:
    """An undelivered stop survives a refused retry until settlement."""
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "orphaned_turn_sweep"})
    failures = _record_failures(monkeypatch)
    store = SqlAlchemyConversationStore(db_uri)
    if refused_send:
        session = await create_test_session(
            client, executor={"type": "omnigent", "config": {"harness": "codex-native"}}
        )
        session_id = session["id"]
        assert store.set_runner_id(session_id, f"runner_{session_id}")
        store.set_session_live_status(session_id, "running")
        store.set_host_id(session_id, _HOST_ID, workspace="/work/repo")
        app.state.host_registry = _registry({})
        app.state.host_store = HostStore(db_uri)
        app.state.host_store.upsert_on_connect(_HOST_ID, "laptop", "alice@example.com")
        app.state.host_store.set_offline(_HOST_ID)
        monkeypatch.setattr(sessions, "_HOST_RECONNECT_GRACE_S", 0.0)
        monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=None))
    else:
        session_id = _seed_running_session(db_uri, runner_fresh=True)
    notify = Mock()
    monkeypatch.setattr(orchestration.session_triggers, "notify", notify)
    resp = await client.post(
        f"/v1/sessions/{session_id}/events", json={"type": control, "data": {}}
    )
    assert 200 <= resp.status_code < 300, resp.text
    stopped = store.get_conversation(session_id)
    assert stopped is not None and stopped.live_status == "running"
    assert stopped.labels[UNDELIVERED_STOP_RUNNER_LABEL_KEY] == stopped.runner_id
    store.clear_runner_liveness(f"runner_{session_id}")

    if refused_send:
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            headers={"x-omnigent-hold-when-host-offline": "on"},
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
            },
        )
        assert (
            response.status_code == 503 and response.json()["error"]["code"] == "host_offline"
        ), response.text
        assert store.get_labels(session_id, (UNDELIVERED_STOP_RUNNER_LABEL_KEY,)) == {
            UNDELIVERED_STOP_RUNNER_LABEL_KEY: stopped.runner_id
        }
    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.01)
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    await asyncio.wait_for(_sweep(db_uri, _registry({_HOST_ID: time.time() - 120})), 10)

    await _drain_outbox_writes()
    assert failures == []
    notify.assert_not_called()
    settled = store.get_conversation(session_id)
    assert settled is not None and settled.live_status == "idle"
    assert not settled.labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)


@pytest.mark.parametrize(
    ("owner", "reported"),
    [
        ("recovery", False),
        ("late-remote-recovery", False),
        ("parent-runtime", False),
        ("nobody", True),
    ],
)
async def test_only_a_turn_nobody_continues_is_reported(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, owner: str, reported: bool
) -> None:
    """Host recovery and a native parent each own a turn that is not lost."""
    failures = _record_failures(monkeypatch)
    store = SqlAlchemyConversationStore(db_uri)
    if owner == "parent-runtime":
        _parent_id, session_id = _seed_running_child(db_uri, runner_fresh=False)
        store.set_labels(session_id, {"omnigent.wrapper": "claude-code-native-ui-subagent"})
    else:
        session_id = _seed_running_session(db_uri, runner_fresh=False)
    store.set_host_id(session_id, _HOST_ID, workspace="/work/repo")
    conv = store.get_conversation(session_id)
    assert conv is not None and conv.runner_id is not None
    recoverer = Mock(enabled=Mock(return_value=owner != "late-remote-recovery"))
    pending = SessionRecovery(
        _HOST_ID, conv.runner_id, now_epoch(), phase="pending", response_id="turn"
    )
    if owner == "recovery":
        assert store.replace_session_recovery(session_id, None, pending)
    elif owner == "late-remote-recovery":
        # The host replica takes over between the conditional update and the report.
        recoverer.record_interruption.side_effect = lambda _: store.replace_session_recovery(
            session_id, None, pending
        )

    await orchestration._settle_orphaned_running_rows(
        [conv],
        is_enabled=lambda: True,
        conversation_store=store,
        liveness_lookup=lambda ids: {
            session_id: SessionLiveness(runner_online=False, host_online=True)
            for session_id in ids
        },
        host_store=None,
        may_settle=lambda _conv: True,
        host_session_recoverer=recoverer,
    )

    await _drain_outbox_writes()
    assert failures == ([(session_id, "runner_disconnected")] if reported else [])
    settled = store.get_conversation(session_id)
    assert settled is not None
    assert settled.live_status == ("running" if owner == "recovery" else "idle")
    assert bool(settled.labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)) is reported


async def test_startup_sweep_retries_after_a_failed_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One timed-out read on a loaded machine does not end the sweep."""
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    monkeypatch.setattr(orchestration, "HOST_OFFLINE_RECHECK_S", 0.01)
    failures = _record_failures(monkeypatch)
    session_id = _seed_running_session(db_uri, runner_fresh=False)
    list_orphans = SqlAlchemyConversationStore.list_orphaned_session_ids
    outcomes = iter([TimeoutError("database is locked")])

    def flaky(
        self: SqlAlchemyConversationStore, stale_before: int, *, after_id: str | None, limit: int
    ) -> list[str]:
        if (error := next(outcomes, None)) is not None:
            raise error
        return list_orphans(self, stale_before, after_id=after_id, limit=limit)

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_orphaned_session_ids", flaky)

    await asyncio.wait_for(_sweep(db_uri, _registry({})), 10)

    await _drain_outbox_writes()
    assert failures == [(session_id, "runner_disconnected")]


async def test_reads_do_not_settle_while_runners_may_still_reconnect(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a long outage every stamp is stale, but live runners are still returning."""
    failures = _record_failures(monkeypatch)
    session_id = _seed_running_session(db_uri, runner_fresh=False)

    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "orphaned_turn_sweep"})

    async def listed_status() -> str:
        resp = await client.get("/v1/sessions")
        assert resp.status_code == 200
        return next(s for s in resp.json()["data"] if s["id"] == session_id)["status"]

    with orchestration.hold_orphan_settlement():
        assert await listed_status() == "running"
    await _drain_outbox_writes()
    assert failures == []
    assert await listed_status() == "idle"


async def test_server_start_runs_the_sweep(
    app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starting the app is enough: no client reads the session."""
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "orphaned_turn_sweep"})
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    session_id = _seed_running_session(db_uri, runner_fresh=False)
    store = SqlAlchemyConversationStore(db_uri)

    async def settled() -> None:
        while RUN_INTERRUPTED_AT_LABEL_KEY not in store.get_conversation(session_id).labels:  # type: ignore[union-attr]
            await asyncio.sleep(0.05)

    async with app.router.lifespan_context(app):
        await asyncio.wait_for(settled(), 20)
    assert store.get_conversation(session_id).live_status == "idle"  # type: ignore[union-attr]


async def test_sweep_skips_a_full_page_of_unsettleable_rows(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Metadata without a conversation cannot settle and stays on the first page."""
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    failures = _record_failures(monkeypatch)
    lost_id = _seed_running_session(db_uri, runner_fresh=False)
    with Session(get_or_create_engine(db_uri)) as session:
        session.execute(
            insert(SqlConversationMetadata),
            [
                {
                    "id": f"{index:032x}",
                    "runner_id": "missing",
                    "live_status": encode_session_live_status("running"),
                }
                for index in range(1, 1001)
            ],
        )
        session.commit()
    await asyncio.wait_for(_sweep(db_uri, _registry({})), 10)
    await _drain_outbox_writes()
    assert failures == [(lost_id, "runner_disconnected")]


async def test_sweep_follows_live_flag_and_cancels_retries(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No startup work by default, then a live enable and disable during backoff."""
    monkeypatch.setattr(stall_watchdog, "_TICK_S", 0.01)
    monkeypatch.setattr(orphaned_turn_sweep, "SWEEP_GRACE_S", 0.0)
    tick = AsyncMock()
    monkeypatch.setattr(stall_watchdog, "tick", tick)
    candidates = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(SqlAlchemyConversationStore, "list_orphaned_session_ids", candidates)
    app.state.feature_flags = resolve_feature_flags({})
    async with app.router.lifespan_context(app):
        await poll_until_async(lambda: tick.await_count >= 2, timeout_s=5)
        assert not any(task.get_name() == "orphaned-turn-sweep" for task in asyncio.all_tasks())
        candidates.assert_not_called()
        app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "orphaned_turn_sweep"}
        )
        await poll_until_async(lambda: candidates.called, timeout_s=5)
        sweep = next(
            task for task in asyncio.all_tasks() if task.get_name() == "orphaned-turn-sweep"
        )
        app.state.feature_flags = resolve_feature_flags({})
        await asyncio.wait_for(sweep, 5)
        candidates.assert_called_once()


@pytest.mark.parametrize("same_runner", [True, False])
async def test_replica_observes_stop_after_loading_candidate(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, same_runner: bool
) -> None:
    """A different server records a stop while this replica holds a stale snapshot."""
    failures = _record_failures(monkeypatch)
    session_id = _seed_running_session(db_uri, runner_fresh=False)
    replica = SqlAlchemyConversationStore(db_uri)
    candidate = replica.get_conversation(session_id)
    assert candidate is not None and candidate.runner_id is not None
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id,
        {UNDELIVERED_STOP_RUNNER_LABEL_KEY: candidate.runner_id if same_runner else "old-runner"},
    )
    await orchestration._settle_orphaned_running_rows(
        [candidate],
        is_enabled=lambda: True,
        conversation_store=replica,
        host_store=None,
        may_settle=lambda _: True,
        liveness_lookup=lambda _: {
            session_id: SessionLiveness(runner_online=False, host_online=None)
        },
    )
    await _drain_outbox_writes()
    assert failures == ([] if same_runner else [(session_id, "runner_disconnected")])
    settled = replica.get_conversation(session_id)
    assert settled is not None and settled.live_status == "idle"
    assert bool(settled.labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)) != same_runner
