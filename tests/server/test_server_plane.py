"""The project plane serves one existing read without session workers."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.planes.guards import CONVERSATION_READS, PlaneWriteError
from omnigent.planes.routes import (
    PROJECT_SERVED_NOW,
    SHARED_ROUTES,
    record_route_planes,
    route_identity,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import app as app_module
from omnigent.server import manager_webhook_dispatcher, session_live_state, stall_watchdog
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import create_auth_provider
from omnigent.server.principals import principals, set_principal_resolver
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.test_factory_access import ALICE, AS_ALICE, AS_BOB, _app

FACTORY_PATH = "/v1/projects/{project_id}/factory"


@pytest.fixture
def plane_app(runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened = []

    def build(plane: str | None, features: str = "factory") -> FastAPI:
        app, _ = _app(db_uri, tmp_path, features, plane=plane)
        opened.append(app)
        return app

    yield build
    for app in opened:
        app.state.factory.close()


def _routes(app: FastAPI) -> list[tuple[str, tuple[str, ...], Any]]:
    return [
        (
            route.path,
            tuple(sorted(getattr(route, "methods", ()) or ())),
            getattr(route, "endpoint", None),
        )
        for route in app.routes
    ]


def test_default_and_all_mount_the_same_routes(plane_app, monkeypatch) -> None:
    # Plane selection is CLI-only; no module may read an environment override.
    monkeypatch.setenv("OMNIGENT_PLANE", "project")
    default = plane_app(None)
    explicit = plane_app("all")

    # Inline endpoint closures differ; their module and qualified names must agree.
    def describe(app):
        return [
            (
                path,
                methods,
                (getattr(endpoint, "__module__", None), getattr(endpoint, "__qualname__", None)),
            )
            for path, methods, endpoint in _routes(app)
        ]

    assert describe(default) == describe(explicit)
    assert any(path == "/v1/sessions" for path, _, _ in _routes(default))
    assert any(path == FACTORY_PATH and "GET" in methods for path, methods, _ in _routes(default))


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["all", "session", "project"])
async def test_plane_store_write_contract(plane_app, db_uri: str, plane: str) -> None:
    # App wiring can retain an unguarded store even when a standalone wrapper looks correct.
    seeded = SqlAlchemyConversationStore(db_uri).create_conversation(title="Existing session")
    app = plane_app(plane)
    factory = app.state.factory
    store = factory.conversation_store
    assert store is not None
    assert store.get_conversation(seeded.id).title == "Existing session"
    if plane == "project":
        for name in dir(ConversationStore):
            if not name.startswith("_") and callable(getattr(ConversationStore, name)):
                if name not in CONVERSATION_READS:
                    with pytest.raises(PlaneWriteError, match=f"conversation.{name}.*read-only"):
                        getattr(store, name)
        with pytest.raises(PlaneWriteError, match=r"future_write.*read-only"):
            store.future_write()
    else:
        created = store.create_conversation(title="Write contract")
        assert store.get_conversation(created.id) is not None
    # Factory settings are unlisted today, so their writes remain available in every mode.
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Write contract", ALICE)
    updated = factory.settings.update(project.id, actor_user_id=ALICE, changes={"enabled": True})
    assert updated.config["factory"]["enabled"] is True
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.identity_sessions import start_identity_session
    from omnigent.server.auth import LEVEL_MANAGE
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    identity = factory.identities.create_identity(project.id, actor_user_id=ALICE, name="Reviewer")
    if plane == "project":
        # A future route move must refuse a missing transport, not create in the read-only process.
        with pytest.raises(OmnigentError) as error:
            await start_identity_session(
                Request({"type": "http", "app": app, "headers": []}),
                factory,
                FactoryCaller(ALICE, updated, LEVEL_MANAGE),
                identity.id,
            )
        assert error.value.code == ErrorCode.RUNNER_UNAVAILABLE
        assert "session-plane client" in str(error.value)
    else:
        role_session = store.create_conversation(
            project_id=project.id,
            labels={PROJECT_IDENTITY_LABEL_KEY: identity.id},
        )
        assert factory.identities.set_active_session(
            project.id, identity.id, role_session.id, expected=None
        )
        assert await store.delete_conversation(role_session.id)
        assert factory.identities.get_identity(project.id, identity.id).active_session_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["project", "session"])
@pytest.mark.parametrize("web_ui", [False, True], ids=["api-only", "with-web-ui"])
async def test_plane_route_mounting(
    plane_app,
    db_uri: str,
    plane: str,
    web_ui: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = tmp_path / "web-ui"
    if web_ui:
        ui.mkdir()
        (ui / "index.html").write_text("<!doctype html><title>Test UI</title>")
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", ui)
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", ALICE)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project.id, actor_user_id=ALICE, changes={"enabled": True}
    )
    app = plane_app(plane)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        health = await client.get("/health")
        assert health.status_code == 200 and health.json() == {"status": "ok"}
        factory = await client.get(FACTORY_PATH.format(project_id=project.id), headers=AS_ALICE)
        assert factory.status_code == (200 if plane == "project" else 404), factory.text
        if plane == "session":
            updated = await client.put(
                FACTORY_PATH.format(project_id=project.id),
                json={"enabled": False},
                headers=AS_ALICE,
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["enabled"] is False
        sessions = await client.get("/v1/sessions", headers=AS_ALICE)
        assert sessions.status_code == (404 if plane == "project" else 200), sessions.text
    routes = {(path, method) for path, methods, _ in _routes(app) for method in methods}
    recorded = record_route_planes(app.routes)
    if plane == "project":
        assert {route_identity(entry.route) for entry in recorded} == PROJECT_SERVED_NOW | set(
            SHARED_ROUTES
        )
        assert routes == {(FACTORY_PATH, "GET"), ("/health", "GET")}
        assert len(app.routes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["flag", "opt-in", "permission"])
async def test_project_plane_keeps_existing_factory_gates(
    plane_app, db_uri: str, failure: str
) -> None:
    """Project plane keeps existing factory gates."""
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", ALICE)
    if failure != "opt-in":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project.id, actor_user_id=ALICE, changes={"enabled": True}
        )
    responses = []
    for plane in ("all", "project"):
        app = plane_app(plane, "-factory" if failure == "flag" else "factory")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            result = await client.get(
                FACTORY_PATH.format(project_id=project.id),
                headers=AS_BOB if failure == "permission" else AS_ALICE,
            )
            responses.append((result.status_code, result.json()))
    assert responses[0] == responses[1]
    assert responses[0][0] in (403, 404)


def test_unknown_plane_refuses_startup(plane_app) -> None:
    with pytest.raises(ValueError, match=r"plane.*session.*project.*all"):
        plane_app("unknown")


@pytest.mark.asyncio
async def test_project_lifespan_starts_no_application_workers(
    plane_app, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    from omnigent.factory.notifications import FactoryNotifications
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
    from omnigent.server.managed_sandbox_reaper import ManagedSandboxReaper

    started = []

    def forbidden(*args, **kwargs):
        started.append(1)
        raise AssertionError("Project plane started an application worker or seeder")

    monkeypatch.setattr(HarnessProcessManager, "start", forbidden)
    monkeypatch.setattr(FactoryNotifications, "start", forbidden)
    monkeypatch.setattr(FactoryRuntime, "start_beta_hooks", forbidden)
    monkeypatch.setattr(FactoryRuntime, "start_beta_retention", forbidden)
    monkeypatch.setattr(ManagedSandboxReaper, "start", forbidden)
    monkeypatch.setattr(app_module, "_ensure_default_agents", forbidden)
    monkeypatch.setattr(stall_watchdog, "start_stall_watchdog", forbidden)
    monkeypatch.setattr(manager_webhook_dispatcher, "start_dispatcher", forbidden)
    caplog.set_level("INFO", logger=app_module.__name__)
    app = plane_app("project")
    async with app.router.lifespan_context(app):
        assert started == []
        for name in (
            "harness_process_manager",
            "scheduled_task_scheduler",
            "managed_sandbox_reaper",
            "factory_retention_task",
        ):
            assert getattr(app.state, name, None) is None
    assert started == []
    assert caplog.messages.count("Starting server plane: project") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["all", "session"])
async def test_session_plane_keeps_the_existing_worker_lifespan(
    plane_app, monkeypatch: pytest.MonkeyPatch, plane: str
) -> None:
    from omnigent.factory.notifications import FactoryNotifications
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    started = []

    async def harness_start(self):
        started.append("harness")

    def seed(*args, **kwargs):
        started.append("seed")
        return frozenset()

    monkeypatch.setattr(HarnessProcessManager, "start", harness_start)
    monkeypatch.setattr(app_module, "_ensure_default_agents", seed)
    monkeypatch.setattr(
        FactoryRuntime, "start_beta_hooks", lambda self: started.append("beta-hooks")
    )
    monkeypatch.setattr(
        FactoryRuntime, "start_beta_retention", lambda self, **kwargs: started.append("retention")
    )
    monkeypatch.setattr(
        FactoryNotifications, "start", lambda self, **kwargs: started.append("notifications")
    )
    app = plane_app(plane)
    async with app.router.lifespan_context(app):
        assert started == ["harness", "seed", "beta-hooks", "retention", "notifications"]


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["all", "session"])
async def test_stall_watchdog_and_webhook_dispatcher_start_on_owning_planes(
    plane_app, monkeypatch: pytest.MonkeyPatch, plane: str
) -> None:
    started = []
    monkeypatch.setattr(
        stall_watchdog, "start_stall_watchdog", lambda: started.append("watchdog") or None
    )
    monkeypatch.setattr(
        manager_webhook_dispatcher,
        "start_dispatcher",
        lambda store: started.append("dispatcher") or None,
    )
    app = plane_app(plane)
    async with app.router.lifespan_context(app):
        assert started == ["watchdog", "dispatcher"]


@pytest.mark.parametrize("plane", ["all", "session", "project"])
def test_account_principal_resolver_is_installed_on_every_plane(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plane: str,
) -> None:
    """A linked email authorizes the username on every plane; only the bootstrap is gated."""
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "accounts")
    monkeypatch.setenv("OMNIGENT_ACCOUNTS_COOKIE_SECRET", "ab" * 32)
    monkeypatch.setenv("OMNIGENT_ACCOUNTS_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD", "admin-pw-12345")
    monkeypatch.setenv("OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-creds"))
    monkeypatch.setenv("OMNIGENT_ACCOUNTS_AUTO_OPEN", "0")
    monkeypatch.delenv("OMNIGENT_OIDC_ISSUER", raising=False)
    accounts = SqlAlchemyAccountStore(db_uri)
    set_principal_resolver(None)
    try:
        app = app_module.create_app(
            agent_store=SqlAlchemyAgentStore(db_uri),
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
            agent_cache=AgentCache(
                artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
                cache_dir=tmp_path / "cache",
            ),
            permission_store=SqlAlchemyPermissionStore(db_uri),
            auth_provider=create_auth_provider(),
            account_store=accounts,
            plane=plane,
        )
        # Seeded after boot so the first-boot bootstrap still sees an empty user table.
        accounts.create_user_with_password("linked-user", "hash")
        accounts.link_google(
            "https://issuer.example.com", "sub-1", "linked-user", "linked@example.com"
        )
        assert principals("linked-user") == {"linked-user", "linked@example.com"}
        assert (accounts.get_user("admin") is None) == (plane == "project")
    finally:
        set_principal_resolver(None)
        # create_app wires the (read-only on the project plane) store into this global.
        session_live_state.configure(None)
        if app.state.factory is not None:
            app.state.factory.close()
