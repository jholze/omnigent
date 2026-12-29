"""``ci_run`` session events: live SSE, snapshot replay, validation, bot push."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from omnigent.server import ci_runs
from tests.server.helpers import create_test_agent


def _run(**overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "run_id": "ci_0001",
        "name": "Fork-CI · unit",
        "status": "running",
        "percent": 42,
        "passed": 120,
        "failed": 1,
        "skipped": 3,
        "errors": 0,
        "total": 300,
        "started_at": 1_000.0,
        "updated_at": 1_060.0,
        "first_failure": "tests/a.py::test_b",
        "log_path": "/tmp/omnigent-ci/ci_0001.log",
    }
    run.update(overrides)
    return run


async def _session(client: httpx.AsyncClient) -> str:
    agent = await create_test_agent(client)
    resp = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


async def _post(client: httpx.AsyncClient, session_id: str, data: object) -> httpx.Response:
    return await client.post(
        f"/v1/sessions/{session_id}/events", json={"type": "ci_run", "data": data}
    )


async def test_ci_run_publishes_live_and_replays_in_snapshot(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.session_stream.publish",
        lambda sid, event: published.append((sid, event)),
    )
    pushed: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ci_runs, "push_finished_to_bots", lambda sid, run: pushed.append((sid, run.status))
    )
    session_id = await _session(client)
    try:
        resp = await _post(client, session_id, _run())
        assert resp.status_code == 202, resp.text
        assert resp.json() == {"queued": False}
        events = [event for _, event in published if event["type"] == "session.ci_run"]
        assert len(events) == 1
        assert events[0]["conversation_id"] == session_id
        assert events[0]["run"]["percent"] == 42
        assert events[0]["run"]["first_failure"] == "tests/a.py::test_b"

        snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
        assert [run["run_id"] for run in snapshot["ci_runs"]] == ["ci_0001"]
        assert snapshot["ci_runs"][0]["status"] == "stalled"
        assert pushed == []

        final = _run(status="failed", percent=100, updated_at=1_200.0, finished_at=1_200.0)
        assert (await _post(client, session_id, final)).status_code == 202
        assert pushed == [(session_id, "failed")]

        # A late progress report cannot reopen a finished run or push twice.
        assert (await _post(client, session_id, _run(updated_at=1_300.0))).status_code == 202
        snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
        assert snapshot["ci_runs"][0]["status"] == "failed"
        assert pushed == [(session_id, "failed")]
    finally:
        ci_runs.forget_session(session_id)


async def test_ci_run_rejects_malformed_payloads(client: httpx.AsyncClient) -> None:
    session_id = await _session(client)
    for data, field in (
        (_run(status="exploded"), "status"),
        (_run(run_id="../etc"), "run_id"),
        (_run(percent=140), "percent"),
        (_run(updated_at="Infinity"), "updated_at"),
        (_run(run_id="ci_0001\n"), "run_id"),
    ):
        resp = await _post(client, session_id, data)
        assert resp.status_code == 400, resp.text
        assert "ci_run" in resp.text and field in resp.text
    assert (await client.get(f"/v1/sessions/{session_id}")).json()["ci_runs"] == []


async def test_deleting_a_session_forgets_its_runs(client: httpx.AsyncClient) -> None:
    session_id = await _session(client)
    assert (await _post(client, session_id, _run())).status_code == 202
    assert ci_runs.ci_runs_for(session_id)
    assert (await client.delete(f"/v1/sessions/{session_id}")).status_code in (200, 204)
    assert ci_runs.ci_runs_for(session_id) == []


def test_bot_push_carries_ids_and_counts_but_no_agent_text() -> None:
    from omnigent.server import bot_push

    run = ci_runs.parse_ci_run(_run(status="failed", finished_at=1_200.0))
    assert bot_push.CI_RUN_FINISHED in bot_push.EVENT_TYPES
    data = ci_runs.bot_push_data(run)
    assert data["status"] == "failed" and data["failed"] == 1
    assert "Fork-CI" not in repr(data) and "test_b" not in repr(data)


def test_ci_cache_evicts_old_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_runs, "time", lambda: 1060)
    run = ci_runs.parse_ci_run(_run())
    session_ids = [f"ci-session-{index}" for index in range(ci_runs.MAX_CACHED_SESSIONS + 1)]
    try:
        for session_id in session_ids:
            ci_runs.store_ci_run(session_id, run)
        assert ci_runs.ci_runs_for(session_ids[0]) == []
        assert ci_runs.ci_runs_for(session_ids[-1]) == [run]
    finally:
        for session_id in session_ids:
            ci_runs.forget_session(session_id)
