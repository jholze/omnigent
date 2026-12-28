"""The CI status routes: off by default, one shared read, and who may see what.

The runner is offline and the session's host connected, so each read reaches the recorded
host op; the reader's own behavior is covered where ``gh`` is faked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import set_runner_router
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.routes import _host_filesystem
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.routes import test_pull_request_owner_only as shared
from tests.server.routes.test_session_resources import _FakeRunnerRouter, _OfflineRunnerClient
from tests.server.routes.test_session_resources import (
    runner_globals_reset as runner_globals_reset,
)

_SESSION_CI = f"/v1/sessions/{shared._ROOT}/resources/github/ci"
_OVERVIEW = "/v1/ci/status"
_REPOSITORY = "example/one"


def _run(run_id: int, conclusion: str) -> dict[str, Any]:
    job = {"id": run_id * 10, "name": "Tests", "status": "completed", "conclusion": conclusion}
    return {
        "id": run_id,
        "name": "CI",
        "sha": "a" * 40,
        "status": "completed",
        "conclusion": conclusion,
        "pr_number": 42,
        "started_at": 1.0,
        "completed_at": 2.0,
        "jobs": [job],
    }


class _Host:
    """The connected host: answers the CI ops and records each one."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: dict[str, dict[str, Any]] = {
            "github_ci": {
                "host": "github.com",
                "repository": _REPOSITORY,
                "branch": "feature",
                "pr": {"number": 42, "url": shared._PR, "title": "Ship it", "state": "OPEN"},
                "commits": [{"sha": "a" * 40, "runs": [_run(1, "failure"), _run(2, "success")]}],
                "fetched_at": 1.0,
            },
            "github_ci_repository": {
                "repository": _REPOSITORY,
                "runs": [_run(1, "failure")],
                "pull_requests": [{"number": 42, "url": shared._PR, "title": "Ship it"}],
                "runners": None,
                "host_load": None,
            },
            "github_ci_job_log": {"step": "Run pytest", "lines": ["boom"], "url": None},
        }

    async def read(self, *, op: str, params: dict[str, Any], **_: Any) -> dict[str, Any]:
        self.calls.append((op, params))
        if op not in self.answers:
            raise _host_filesystem.HostFsError(400, "invalid", f"unknown fs op: {op}")
        return self.answers[op]

    @property
    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


@pytest.fixture
def host(runner_globals_reset: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Host]:
    del runner_globals_reset
    recording = _Host()
    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", recording.read)
    set_runner_router(_FakeRunnerRouter(_OfflineRunnerClient()))  # type: ignore[arg-type]
    yield recording


def _set_feature(application: FastAPI, value: str) -> None:
    application.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: value})


@pytest.fixture
def application(db_uri: str, host: _Host) -> FastAPI:
    del host
    application = shared._app(db_uri)
    _set_feature(application, "ci_status")
    return application


@pytest.fixture
async def client(application: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as session:
        yield session


@pytest.fixture
def owned(application: FastAPI, db_uri: str) -> None:
    """The grant the session list filters by, beside the stub the access checks read."""
    del application  # Creates the sessions.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(shared._OWNER)
    permissions.grant(shared._OWNER, shared._ROOT, LEVEL_OWNER)


async def _get(client: httpx.AsyncClient, path: str, caller: str | None) -> httpx.Response:
    return await client.get(path, headers={"X-Forwarded-Email": caller} if caller else {})


async def test_the_feature_turns_on_and_off_live_and_reads_nothing_while_off(
    application: FastAPI, client: httpx.AsyncClient, host: _Host
) -> None:
    paths = (_SESSION_CI, f"{_SESSION_CI}/jobs/10/log", _OVERVIEW)
    del application.state.feature_flags
    for path in paths:
        assert (await _get(client, path, shared._OWNER)).status_code == 404
    _set_feature(application, "-ci_status")
    for path in paths:
        assert (await _get(client, path, shared._OWNER)).status_code == 404
    assert host.calls == []

    _set_feature(application, "ci_status")
    for path in paths:
        assert (await _get(client, path, shared._OWNER)).status_code == 200


async def test_session_ci_says_what_each_check_means(
    client: httpx.AsyncClient, host: _Host
) -> None:
    first = await _get(client, _SESSION_CI, shared._VIEWER)
    second = await _get(client, _SESSION_CI, shared._OWNER)

    body = first.json()
    assert (body["object"], body["pr"]["number"]) == ("session.github.ci", 42)
    commit = body["commits"][0]
    assert (commit["state"], commit["failing"]) == ("failed", ["Tests"])
    assert commit["runs"][0]["checks"][0]["required"] is True
    assert body["error"] is None and body["stale"] is False
    assert second.json()["commits"] == body["commits"]
    # Two people watching one session cost one read.
    assert host.ops == ["github_ci"]
    assert host.calls[0][1]["default_pr_url"] == shared._PR


async def test_a_host_from_before_ci_status_is_an_error_state(
    client: httpx.AsyncClient, host: _Host, owned: None
) -> None:
    del owned
    host.answers.clear()

    session, overview = (
        await _get(client, _SESSION_CI, shared._OWNER),
        await _get(client, _OVERVIEW, shared._OWNER),
    )

    assert (session.status_code, session.json()["commits"]) == (200, [])
    assert session.json()["error"]["reason"] == "unsupported"
    assert overview.json()["loaded"] is False
    assert overview.json()["error"]["reason"] == "unsupported"


@pytest.mark.parametrize("code", [ErrorCode.CONFLICT, ErrorCode.SESSION_AGENT_MISSING])
async def test_the_overview_survives_a_session_without_a_runner(
    client: httpx.AsyncClient,
    host: _Host,
    owned: None,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    del owned, host

    async def refuse(**_: Any) -> dict[str, Any]:
        raise OmnigentError("not bound", code=code)

    monkeypatch.setattr(_host_filesystem, "read_workspace_from_host", refuse)

    answered = await _get(client, _OVERVIEW, shared._OWNER)

    assert answered.status_code == 200
    assert answered.json()["error"]["reason"] == "host_offline"


async def test_a_log_is_for_people_who_may_read_the_sessions_files(
    client: httpx.AsyncClient, host: _Host
) -> None:
    path = f"{_SESSION_CI}/jobs/10/log"

    assert (await _get(client, path, shared._VIEWER)).status_code == 403
    assert "github_ci_job_log" not in host.ops
    answered = await _get(client, path, shared._EDITOR)

    assert answered.json()["lines"] == ["boom"]
    assert host.calls[-1] == (
        "github_ci_job_log",
        {"host": "github.com", "repository": _REPOSITORY, "job_id": 10},
    )


@pytest.mark.parametrize("job_id", [20, 999])
async def test_a_log_is_only_read_for_a_failed_check_of_the_session(
    client: httpx.AsyncClient, host: _Host, job_id: int
) -> None:
    refused = await _get(client, f"{_SESSION_CI}/jobs/{job_id}/log", shared._OWNER)

    assert refused.status_code == 404
    assert "github_ci_job_log" not in host.ops


async def test_the_overview_covers_only_the_callers_own_sessions(
    client: httpx.AsyncClient, host: _Host, owned: None
) -> None:
    del owned
    assert (await _get(client, _OVERVIEW, None)).status_code == 401
    others = (await _get(client, _OVERVIEW, shared._VIEWER)).json()
    assert (others["repositories"], others["loaded"], others["active_runs"]) == ([], True, 0)
    assert host.calls == []

    mine = (await _get(client, _OVERVIEW, shared._OWNER)).json()

    linked = [_REPOSITORY, "example/two"]
    assert host.ops == ["github_ci_repository"] * 2
    assert [repository["repository"] for repository in mine["repositories"]] == linked
    entry = mine["repositories"][0]["entries"][0]
    assert (entry["session_id"], entry["group"], entry["state"]) == (
        shared._ROOT,
        "done",
        "failed",
    )
