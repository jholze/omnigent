"""Server-side worktree defaults on ``POST /v1/sessions`` (Feature.SESSION_WORKTREE_DEFAULT).

Drives the JSON create path through the full app with a fake host that answers
``host.stat``, ``host.list_worktrees`` and ``host.create_worktree``. AC markers refer to
the PR's acceptance criteria.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.host.frames import (
    HOST_CAPABILITIES,
    HostCreateWorktreeFrame,
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostListWorktreesFrame,
    HostRemoveWorktreeFrame,
    HostStatFrame,
    decode_host_frame,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostConnection
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

_HOST_ID = "5c1f0a9e2b7d4c3a8e6f1b2d3c4a5e6f"
_REPO = "/Users/alice/myrepo"
_LINKED = "/Users/alice/myrepo/.worktrees/feat-x"
_GENERATED = re.compile(r"^worktree-[0-9a-f]{8}$")


@pytest.fixture()
def app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """The shared test app plus a project store, for the project opt-out cases."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
    )


class _FakeWebSocket:
    async def send_text(self, data: str) -> None:
        """No-op: frames flow through the outbound queue."""


@dataclass
class _Host:
    """What the fake host saw, and how it answers worktree listings."""

    worktrees: list[dict[str, Any]] | None = None
    list_error: str | None = None
    lists: list[HostListWorktreesFrame] = field(default_factory=list)
    creates: list[HostCreateWorktreeFrame] = field(default_factory=list)


RegisterHost = Callable[..., _Host]


@pytest_asyncio.fixture()
async def fake_host(app: FastAPI, db_uri: str) -> AsyncIterator[RegisterHost]:
    conns: list[HostConnection] = []

    def _register(
        *, worktrees: list[dict[str, Any]] | None = None, list_error: str | None = None
    ) -> _Host:
        HostStore(db_uri).upsert_on_connect(_HOST_ID, "wt-default-host", RESERVED_USER_LOCAL)
        conn = app.state.host_registry.register(
            host_id=_HOST_ID,
            ws=_FakeWebSocket(),  # type: ignore[arg-type]
            hello=HostHelloFrame(
                version="0.1.0-test",
                frame_protocol_version=1,
                name="wt-default-host",
                capabilities=HOST_CAPABILITIES,
            ),
            owner=RESERVED_USER_LOCAL,
        )
        host = _Host(
            worktrees=worktrees
            if worktrees is not None
            else [{"path": _REPO, "branch": "main", "is_main": True, "detached": False}],
            list_error=list_error,
        )

        def _answer(
            pending: dict[str, asyncio.Future[dict[str, Any]]], rid: str, value: dict[str, Any]
        ) -> None:
            fut = pending.pop(rid, None)
            if fut is not None and not fut.done():
                fut.set_result(value)

        async def _drain() -> None:
            while True:
                item = await conn.outbound_queue.get()
                if item is None:
                    return
                frame = decode_host_frame(item.data)
                if isinstance(frame, HostStatFrame):
                    _answer(
                        conn.pending_stats,
                        frame.request_id,
                        {
                            "status": "ok",
                            "exists": True,
                            "type": "directory",
                            "canonical_path": frame.path,
                            "error": None,
                        },
                    )
                elif isinstance(frame, HostListWorktreesFrame):
                    host.lists.append(frame)
                    if host.list_error is not None:
                        result = {"status": "failed", "error": host.list_error}
                    else:
                        result = {"status": "ok", "worktrees": host.worktrees, "error": None}
                    _answer(conn.pending_list_worktrees, frame.request_id, result)
                elif isinstance(frame, HostCreateWorktreeFrame):
                    host.creates.append(frame)
                    _answer(
                        conn.pending_create_worktrees,
                        frame.request_id,
                        {
                            "status": "ok",
                            "worktree_path": f"{_REPO}-worktrees/{frame.branch_name}",
                            "workspace": None,
                            "branch": frame.branch_name,
                            "error": None,
                        },
                    )
                elif isinstance(frame, HostRemoveWorktreeFrame):
                    _answer(
                        conn.pending_remove_worktrees,
                        frame.request_id,
                        {"status": "ok", "error": None},
                    )
                elif isinstance(frame, HostLaunchRunnerFrame):
                    _answer(
                        conn.pending_launches,
                        frame.request_id,
                        {"status": "launched", "error": None},
                    )

        conn._drain_task_for_test = asyncio.create_task(_drain())  # type: ignore[attr-defined]
        conns.append(conn)
        return host

    yield _register

    for conn in conns:
        conn.outbound_queue.put_nowait(None)
        task = conn._drain_task_for_test  # type: ignore[attr-defined]
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
            await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
        if not task.done():
            task.cancel()


def _enable(app: FastAPI) -> None:
    app.state.feature_flags = FeatureFlags(
        app.state.feature_flags.enabled_features | {Feature.SESSION_WORKTREE_DEFAULT}
    )


async def _create(
    client: httpx.AsyncClient,
    agent_id: str,
    *,
    headers: dict[str, str] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    body = {"agent_id": agent_id, "host_id": _HOST_ID, "workspace": _REPO, **fields}
    response = await client.post("/v1/sessions", json=body, headers=headers or {})
    assert response.status_code == 201, response.text
    return response.json()


async def test_ac6_feature_off_leaves_create_unchanged(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-off")

    session = await _create(client, agent["id"])

    assert session["git_branch"] is None
    assert session["workspace"] == _REPO
    assert host.lists == [] and host.creates == []


async def test_ac1_main_checkout_gets_its_own_worktree(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-main")

    session = await _create(client, agent["id"])

    assert len(host.creates) == 1
    branch = host.creates[0].branch_name
    assert _GENERATED.match(branch), branch
    assert host.creates[0].repo_path == _REPO
    assert host.creates[0].base_branch is None
    assert session["git_branch"] == branch
    assert session["workspace"] == f"{_REPO}-worktrees/{branch}"


async def test_ac2_linked_worktree_is_bound_to_its_branch(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host(
        worktrees=[
            {"path": _REPO, "branch": "main", "is_main": True, "detached": False},
            {"path": _LINKED, "branch": "feat/x", "is_main": False, "detached": False},
        ]
    )
    agent = await create_test_agent(client, name="wt-default-linked")

    session = await _create(client, agent["id"], workspace=f"{_LINKED}/src")

    assert host.creates == []
    assert session["git_branch"] == "feat/x"
    assert session["workspace"] == f"{_LINKED}/src"


@pytest.mark.parametrize("detached_workspace", [_REPO, _LINKED])
async def test_detached_worktree_is_left_alone(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost, detached_workspace: str
) -> None:
    _enable(app)
    host = fake_host(
        worktrees=[
            {
                "path": _REPO,
                "branch": None if detached_workspace == _REPO else "main",
                "is_main": True,
                "detached": detached_workspace == _REPO,
            },
            {
                "path": _LINKED,
                "branch": None if detached_workspace == _LINKED else "feat/x",
                "is_main": False,
                "detached": detached_workspace == _LINKED,
            },
        ]
    )
    agent = await create_test_agent(client, name="wt-default-detached")

    session = await _create(client, agent["id"], workspace=detached_workspace)

    assert host.creates == []
    assert session["git_branch"] is None
    assert session["workspace"] == detached_workspace


async def test_ac1_non_git_workspace_starts_as_before(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host(list_error="not a git repository: /Users/alice/notes")
    agent = await create_test_agent(client, name="wt-default-nogit")

    session = await _create(client, agent["id"], workspace="/Users/alice/notes")

    assert len(host.lists) == 1
    assert host.creates == []
    assert session["git_branch"] is None
    assert session["workspace"] == "/Users/alice/notes"


async def test_ac4_explicit_null_git_opts_out(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-null")

    session = await _create(client, agent["id"], git=None)

    assert host.lists == [] and host.creates == []
    assert session["git_branch"] is None
    assert session["workspace"] == _REPO


async def test_ac4_explicit_git_wins(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-explicit")

    session = await _create(client, agent["id"], git={"branch_name": "feature/login"})

    assert host.lists == []
    assert [frame.branch_name for frame in host.creates] == ["feature/login"]
    assert session["git_branch"] == "feature/login"


async def test_ac5_web_composer_keeps_its_own_choice(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-web")

    session = await _create(client, agent["id"], headers={"x-omnigent-client": "web"})

    assert host.lists == [] and host.creates == []
    assert session["git_branch"] is None


async def test_ac3_child_shares_parent_worktree(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-parent")
    parent = await _create(client, agent["id"])
    assert len(host.creates) == 1

    # A child placed in the parent's workspace, or in the repository's main
    # checkout (where a spawn without a workspace of its own used to land), runs
    # in the parent's worktree on the parent's branch. Nothing new is created.
    for requested in (parent["workspace"], _REPO):
        child = await _create(
            client, agent["id"], workspace=requested, parent_session_id=parent["id"]
        )
        assert child["workspace"] == parent["workspace"]
        assert child["git_branch"] == parent["git_branch"]
    assert len(host.creates) == 1


async def test_ac3_child_with_other_workspace_keeps_it(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-other")
    parent = await _create(client, agent["id"])

    child = await _create(
        client, agent["id"], workspace="/Users/alice/elsewhere", parent_session_id=parent["id"]
    )

    assert child["workspace"] == "/Users/alice/elsewhere"
    assert child["git_branch"] is None
    assert len(host.creates) == 1


async def test_ac4_child_explicit_null_git_opts_out(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    fake_host()
    agent = await create_test_agent(client, name="wt-default-child-null")
    parent = await _create(client, agent["id"])

    child = await _create(client, agent["id"], parent_session_id=parent["id"], git=None)

    assert child["workspace"] == _REPO
    assert child["git_branch"] is None


async def test_ac4_project_use_worktree_false_opts_out(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-project")
    created = await client.post(
        "/v1/projects", json={"name": "No worktrees", "config": {"use_worktree": False}}
    )
    assert created.status_code in (200, 201), created.text

    session = await _create(client, agent["id"], project_id=created.json()["id"])

    assert host.lists == [] and host.creates == []
    assert session["git_branch"] is None


async def test_ac1_project_base_branch_is_used(
    app: FastAPI, client: httpx.AsyncClient, fake_host: RegisterHost
) -> None:
    _enable(app)
    host = fake_host()
    agent = await create_test_agent(client, name="wt-default-base")
    created = await client.post(
        "/v1/projects", json={"name": "Base", "config": {"base_branch": "origin/main"}}
    )
    assert created.status_code in (200, 201), created.text

    session = await _create(client, agent["id"], project_id=created.json()["id"])

    assert [frame.base_branch for frame in host.creates] == ["origin/main"]
    assert session["git_branch"] == host.creates[0].branch_name
