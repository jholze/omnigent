"""Fixtures for the ADR-0012 server tests: one owner project, workspace and mock receiver."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from omnigent.server import approval_gate, bot_push, mcp_events
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.auto_approvals.testkit import MockReceivers, World
from tests.server.chat_testkit import (
    AGENT_SECRET,
    ANNA,
    JENS,
    build_chat_app,
    ensure_live_user,
)
from tests.server.helpers import create_test_agent


@pytest.fixture(autouse=True)
def _reset_aap_modules():
    approval_gate.reset_for_tests()
    bot_push.reset_for_tests()
    mcp_events.reset_for_tests()
    yield
    approval_gate.reset_for_tests()
    bot_push.reset_for_tests()
    mcp_events.reset_for_tests()


@pytest.fixture()
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The server config this test writes."""
    path = tmp_path / "server-config.yaml"
    path.write_text("")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(path))
    return path


@pytest.fixture()
def events_on(world: World, config_file: Path) -> None:
    """Turn MCP Events on after the app was built, as a config edit does."""
    del world
    config_file.write_text("mcp_events:\n  enabled: true\n")
    mcp_events.reset_for_tests()


@pytest_asyncio.fixture()
async def world(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[World]:
    """Owner project with workspace, one owner session, and a mock receiver."""
    del runtime_init
    monkeypatch.setenv(FEATURES_ENV_VAR, "agent_onboarding,agent_approval_membership,team_chat")
    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", AGENT_SECRET)
    monkeypatch.setenv("OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST", "1")
    monkeypatch.setenv("OMNIGENT_AGENT_MCP_RPM", "10000")
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "data" / "creds"))
    ensure_live_user(db_uri, JENS)
    ensure_live_user(db_uri, ANNA)
    project_id = uuid.uuid4().hex
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    SqlAlchemyProjectStore(db_uri).create(
        project_id, "aap-project", JENS, config={"workspace": str(workspace)}
    )
    (workspace / "README.md").write_text("hello\n")
    app = build_chat_app(db_uri, tmp_path)
    receivers = MockReceivers()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agent = await create_test_agent(client, "aap-agent", user=JENS)
        built = World(
            client=client,
            db_uri=db_uri,
            tmp_path=tmp_path,
            project_id=project_id,
            workspace=workspace,
            agent_id=agent["id"],
            session_id="",
            receivers=receivers,
        )
        built.session_id = built.new_session()
        yield built
