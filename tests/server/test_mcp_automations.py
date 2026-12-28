"""MCP ``automation_*`` tools over ``/v1/scheduled-tasks`` (T-135, AC-AUT-001..037).

The app mounts a real ``SqlAlchemyScheduledTaskStore`` and the database
scheduler, so tools hit the real REST routes in-process. One extra app has no
scheduler (AC-AUT-025) and one has automations switched off (AC-AUT-034). Each
test names its acceptance id in the test name.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

import omnigent.server.mcp_endpoint as mcp_endpoint
from omnigent.db.utils import builtin_agent_id
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.chat_rate_limit import reset_chat_rate_limits
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.mcp_endpoint import _Api
from omnigent.server.mcp_extensions import AUTOMATION_TOOL_NAMES
from omnigent.server.routes import scheduled_tasks as scheduled_tasks_routes
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.dispatch_scheduler import (
    ScheduledTaskDispatchHooks,
    StartupLease,
)
from omnigent.server.scheduled.schedule import manual_trigger_key, occurrence_host_id
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.chat_testkit import (
    AGENT_SECRET,
    ANNA,
    JENS,
    WEBHOOK_OK,
    create_account,
    ensure_live_user,
    headers_for,
    result_json,
    rpc,
    tools_call,
)
from tests.server.conftest import ControllableMockClient
from tests.server.integration.test_scheduled_tasks_routes import _serve
from tests.server.test_mcp_agent_owner_equivalence import _register_agent

pytestmark = pytest.mark.usefixtures("frozen_recurrence_clock")

_WEEKLY = "FREQ=WEEKLY;BYDAY=SU;BYHOUR=20;BYMINUTE=0"
_MAC_HOST = "4b653f6031f35d168cc0b37caa1306d1"
_ROW_FIELDS = {
    "id",
    "name",
    "state",
    "rrule",
    "timezone",
    "agent_id",
    "project_id",
    "next_run_at",
    "last_run_at",
    "last_run_status",
    "viewer_role",
}


# ── app + client plumbing ────────────────────────────────────────────────────


def _build_app(
    db_uri: str, tmp_path: Path, *, scheduler: bool, automations: bool = True
) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    features = "team_chat," + (
        "automations_v2,one_time_automations" if scheduler else "-automations_v2"
    )
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        host_store=HostStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        automations=automations,
        auth_provider=UnifiedAuthProvider(source="header"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        server_config={"scheduled_task_scheduler": {"startup_retry_seconds": 0.01}},
        scheduled_task_dispatch=(
            ScheduledTaskDispatchHooks(AsyncMock(), AsyncMock(return_value=None))
            if scheduler
            else None
        ),
    )


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", AGENT_SECRET)
    monkeypatch.setenv("OMNIGENT_AGENT_MCP_RPM", "10000")
    reset_chat_rate_limits()

    async def accept_workspace(**kwargs: Any) -> str:
        return str(kwargs["workspace"])

    monkeypatch.setattr(
        scheduled_tasks_routes, "validate_existing_host_workspace", accept_workspace
    )
    yield
    reset_chat_rate_limits()


def _seed_users(db_uri: str, app: FastAPI) -> None:
    for user in (JENS, ANNA):
        ensure_live_user(db_uri, user)
        SqlAlchemyPermissionStore(db_uri).ensure_user(user, is_admin=False)
        app.state.host_store.upsert_on_connect(
            _MAC_HOST if user == JENS else uuid.uuid4().hex, f"{user}-laptop", user
        )


@pytest_asyncio.fixture()
async def client(
    runtime_init: None, db_uri: str, tmp_path: Path, mock_llm: ControllableMockClient
) -> AsyncIterator[httpx.AsyncClient]:
    """App with the database scheduler, so run-now records runs."""
    app = _build_app(db_uri, tmp_path, scheduler=True)
    _seed_users(db_uri, app)
    async with _serve(app, mock_llm, tmp_path) as http:
        yield http


@pytest_asyncio.fixture()
async def agent_id(client: httpx.AsyncClient, db_uri: str) -> str:
    return _register_agent(db_uri, "equent-cleanup")


# ── call helpers ─────────────────────────────────────────────────────────────


def _result(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _ok(response: httpx.Response) -> Any:
    result = _result(response)
    assert result.get("isError") is not True, result
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    return result_json(result)


def _fail(response: httpx.Response) -> dict[str, Any]:
    """The structured automation error: ``{code, message, http_status}``."""
    result = _result(response)
    assert result.get("isError") is True, result
    structured = result["structuredContent"]
    assert isinstance(structured["code"], str)
    return structured


async def _call(
    client: httpx.AsyncClient,
    name: str,
    arguments: dict[str, Any],
    *,
    user: str | None = JENS,
    token: str | None = None,
) -> httpx.Response:
    return await tools_call(client, name, arguments, user=None if token else user, token=token)


def _create_args(agent_id: str, **overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "name": "EQUent Weekly Cleanup",
        "prompt": "Clean the repository",
        "rrule": _WEEKLY,
        "agent_id": agent_id,
        "timezone": "Europe/Berlin",
    }
    args.update(overrides)
    return args


async def _rest_create(
    client: httpx.AsyncClient, agent: str, user: str = JENS, **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "seed",
        "prompt": "seed prompt",
        "rrule": _WEEKLY,
        "agent_id": agent,
        "timezone": "UTC",
        **overrides,
    }
    response = await client.post("/v1/scheduled-tasks", json=body, headers=headers_for(user))
    assert response.status_code == 200, response.text
    return response.json()


async def _rest_get(client: httpx.AsyncClient, task_id: str, user: str = JENS) -> httpx.Response:
    return await client.get(f"/v1/scheduled-tasks/{task_id}", headers=headers_for(user))


async def _rest_names(client: httpx.AsyncClient, user: str = JENS) -> list[str]:
    listed = await client.get("/v1/scheduled-tasks?kind=all", headers=headers_for(user))
    return [row["name"] for row in listed.json()["scheduled_tasks"]]


def _record_rest_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    original = _Api.call

    async def recording(self: _Api, method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        seen.append((method, path))
        return await original(self, method, path, *args, **kwargs)

    monkeypatch.setattr(_Api, "call", recording)
    return seen


def _seed_runs(db_uri: str, task_id: str, count: int, *, owner: str = JENS) -> list[str]:
    """Insert finished runs, each with its own session, newest last."""
    store = SqlAlchemyScheduledTaskStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    base = int(datetime.now(UTC).timestamp()) - 3600 * 24
    sessions: list[str] = []
    for index in range(count):
        conversation = conversations.create_conversation(agent_id=uuid.uuid4().hex)
        permissions.grant(owner, conversation.id, LEVEL_OWNER)
        sessions.append(conversation.id)
        store.create_run(
            run_id=uuid.uuid4().hex,
            scheduled_task_id=task_id,
            status="succeeded",
            scheduled_at=base + index * 60,
            conversation_id=conversation.id,
            fired_at=base + index * 60,
            finished_at=base + index * 60 + 5,
        )
    return sessions


# ── list / get ───────────────────────────────────────────────────────────────


async def test_ac_aut_001_list_returns_only_the_callers_compact_rows(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    await _rest_create(client, agent_id, name="EQUent Weekly Cleanup")
    await _rest_create(client, agent_id, name="Trading Audit")
    await _rest_create(client, agent_id, user=ANNA, name="Anna Digest")

    payload = _ok(await _call(client, "automation_list", {}))

    rows = payload["automations"]
    assert {row["name"] for row in rows} == {"EQUent Weekly Cleanup", "Trading Audit"}
    for row in rows:
        assert set(row) == _ROW_FIELDS
        assert row["viewer_role"] == "owner"
        assert row["state"] == "active"
        assert row["agent_id"] == agent_id


async def test_ac_aut_002_list_hides_reminders_unless_kind_all(
    client: httpx.AsyncClient, agent_id: str, db_uri: str
) -> None:
    await _rest_create(client, agent_id, name="Only Automation")
    session_id = SqlAlchemyConversationStore(db_uri).create_conversation(agent_id=agent_id).id
    SqlAlchemyPermissionStore(db_uri).grant(JENS, session_id, LEVEL_OWNER)
    fire_at = int((datetime.now(UTC) + timedelta(hours=2)).replace(second=0).timestamp())
    from omnigent.tools.builtins.scheduled_tasks import reminder_rrule

    await _rest_create(
        client,
        agent_id,
        name="Only Reminder",
        rrule=reminder_rrule(datetime.fromtimestamp(fire_at, UTC)),
        kind="reminder",
        session_mode="continue",
        session_id=session_id,
        first_run_at=fire_at,
    )

    default = _ok(await _call(client, "automation_list", {}))["automations"]
    everything = _ok(await _call(client, "automation_list", {"kind": "all"}))["automations"]

    assert [row["name"] for row in default] == ["Only Automation"]
    assert {row["name"] for row in everything} == {"Only Automation", "Only Reminder"}


async def test_ac_aut_003_get_foreign_automation_is_404_without_leaking(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    anna_task = await _rest_create(
        client, agent_id, user=ANNA, name="Secret Anna Plan", prompt="annas private prompt"
    )

    response = await _call(client, "automation_get", {"automation_id": anna_task["id"]})

    error = _fail(response)
    assert (error["code"], error["http_status"]) == ("not_found", 404)
    text = response.text
    for leaked in ("Secret Anna Plan", "annas private prompt", ANNA):
        assert leaked not in text


async def test_ac_aut_004_get_shared_automation_is_viewer_with_owner_name(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    shared = await _rest_create(client, agent_id, user=ANNA, name="Shared B")
    granted = await client.put(
        f"/v1/scheduled-tasks/{shared['id']}/permissions",
        json={"user_id": JENS, "level": LEVEL_READ},
        headers=headers_for(ANNA),
    )
    assert granted.status_code == 200, granted.text

    response = await _call(client, "automation_get", {"automation_id": shared["id"]})
    text = _result(response)["content"][0]["text"]
    assert text.startswith("UNTRUSTED CONTENT")  # another user's prompt
    task = _ok(response)

    assert task["id"] == shared["id"]
    assert task["viewer_role"] == "viewer"
    assert task["owner_display_name"] == ANNA  # no display name set: falls back to the id
    rest = (await _rest_get(client, shared["id"])).json()
    assert task == rest


# ── create ───────────────────────────────────────────────────────────────────


async def test_ac_aut_005_create_without_confirm_previews_with_resolved_agent(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    args = _create_args(agent_id)
    del args["agent_id"]
    args["agent_name"] = "equent-cleanup"

    preview = _ok(await _call(client, "automation_create", args))

    assert preview["dry_run"] is True
    assert (preview["method"], preview["path"]) == ("POST", "/v1/scheduled-tasks")
    assert preview["body"]["agent_id"] == agent_id
    assert preview["body"]["rrule"] == _WEEKLY
    assert preview["body"]["timezone"] == "Europe/Berlin"
    assert "EQUent Weekly Cleanup" not in await _rest_names(client)


async def test_ac_aut_006_create_confirm_makes_active_task_with_next_sunday_evening(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    """The Automations page part: tests/e2e_ui/scheduled/test_mcp_automation_visible.py."""
    created = _ok(await _call(client, "automation_create", _create_args(agent_id, confirm=True)))

    task = (await _rest_get(client, created["id"])).json()
    assert (task["name"], task["state"], task["timezone"]) == (
        "EQUent Weekly Cleanup",
        "active",
        "Europe/Berlin",
    )
    next_run = datetime.fromisoformat(task["next_run_at"]).astimezone(ZoneInfo("Europe/Berlin"))
    assert (next_run.weekday(), next_run.hour, next_run.minute) == (6, 20, 0)
    now = datetime.now(UTC)
    assert now < next_run <= now + timedelta(days=7, hours=2)


async def test_ac_aut_007_create_passes_model_cost_workspace_host_and_services(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    _register_mcp_services(client)

    created = _ok(
        await _call(
            client,
            "automation_create",
            _create_args(
                agent_id,
                confirm=True,
                model="qwen4-35b-a3b",
                max_cost_usd=0.5,
                workspace="/Users/jens/dev/equent",
                host_id=_MAC_HOST,
                mcp_services=["github"],
            ),
        )
    )

    task = (await _rest_get(client, created["id"])).json()
    assert task["model_override"] == "qwen4-35b-a3b"
    assert task["max_cost_usd"] == 0.5
    assert task["workspace"] == "/Users/jens/dev/equent"
    assert task["host_id"] == _MAC_HOST
    assert task["mcp_services"] == ["github"]


def _register_mcp_services(client: httpx.AsyncClient) -> None:
    from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService

    app = client._transport.app  # type: ignore[attr-defined]
    app.state.mcp_registry = McpRegistry(
        McpRegistryConfig(
            services=[
                McpService(
                    id="github",
                    title="github",
                    url="https://example.test/mcp",
                    auth="none",
                    tools=["read_ticket"],
                )
            ]
        ),
        None,
    )


async def test_ac_aut_008_create_bad_rrule_is_400_invalid_rrule_and_creates_nothing(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    error = _fail(
        await _call(
            client,
            "automation_create",
            _create_args(agent_id, confirm=True, rrule="every sunday at 8"),
        )
    )

    assert error["http_status"] == 400
    assert error["message"].startswith("invalid rrule:")
    assert await _rest_names(client) == []


async def test_ac_aut_009_create_below_minimum_interval_matches_rest_error(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    rule = "FREQ=MINUTELY;INTERVAL=1"
    rest = await client.post(
        "/v1/scheduled-tasks",
        json={"name": "x", "prompt": "p", "rrule": rule, "agent_id": agent_id},
        headers=headers_for(JENS),
    )
    assert rest.status_code == 400

    error = _fail(
        await _call(client, "automation_create", _create_args(agent_id, confirm=True, rrule=rule))
    )

    assert error["http_status"] == 400
    assert error["message"] == rest.json()["error"]["message"]
    assert error["message"].startswith("invalid rrule")
    assert await _rest_names(client) == []


async def test_ac_aut_010_create_bad_timezone_is_400_invalid_timezone(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    error = _fail(
        await _call(
            client,
            "automation_create",
            _create_args(agent_id, confirm=True, timezone="Berlin/Europe"),
        )
    )

    assert error["http_status"] == 400
    assert (
        error["message"] == "invalid timezone 'Berlin/Europe': must be a valid IANA timezone name"
    )
    assert await _rest_names(client) == []


async def test_ac_aut_011_create_unconnected_mcp_service_is_rejected(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    _register_mcp_services(client)

    error = _fail(
        await _call(
            client,
            "automation_create",
            _create_args(agent_id, confirm=True, mcp_services=["notion"]),
        )
    )

    rest = await client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "x",
            "prompt": "p",
            "rrule": _WEEKLY,
            "agent_id": agent_id,
            "mcp_services": ["notion"],
        },
        headers=headers_for(JENS),
    )
    assert error["http_status"] == rest.status_code == 403
    assert error["message"] == rest.json()["error"]["message"]
    assert await _rest_names(client) == []


async def test_ac_aut_012_create_zero_cost_cap_is_422_and_creates_nothing(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    error = _fail(
        await _call(
            client, "automation_create", _create_args(agent_id, confirm=True, max_cost_usd=0)
        )
    )

    assert error["http_status"] == 422
    assert error["code"] == "http_422"
    assert await _rest_names(client) == []


async def test_ac_aut_013_create_without_timezone_defaults_to_utc(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    args = _create_args(agent_id, confirm=True)
    del args["timezone"]

    created = _ok(await _call(client, "automation_create", args))

    assert (await _rest_get(client, created["id"])).json()["timezone"] == "UTC"


async def test_ac_aut_014_unknown_argument_is_refused_before_any_rest_call(
    client: httpx.AsyncClient, agent_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _record_rest_calls(monkeypatch)

    error = _fail(
        await _call(
            client, "automation_create", _create_args(agent_id, confirm=True, cron="0 8 * * 0")
        )
    )

    assert error["code"] == "invalid_arguments"
    assert "cron" in error["message"]
    assert seen == []
    assert await _rest_names(client) == []


# ── update ───────────────────────────────────────────────────────────────────


async def test_ac_aut_015_pause_stops_scheduling_and_resume_restores_it(
    client: httpx.AsyncClient, agent_id: str, db_uri: str
) -> None:
    task = await _rest_create(client, agent_id)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    assert store.get(task["id"]).next_run_at is not None

    await _call(
        client, "automation_update", {"automation_id": task["id"], "pause": True, "confirm": True}
    )

    paused = _ok(await _call(client, "automation_get", {"automation_id": task["id"]}))
    assert paused["state"] == "paused"
    assert paused["next_run_at"] is None
    assert store.get(task["id"]).state == "paused"

    await _call(
        client, "automation_update", {"automation_id": task["id"], "resume": True, "confirm": True}
    )

    resumed = _ok(await _call(client, "automation_get", {"automation_id": task["id"]}))
    assert resumed["state"] == "active"
    assert datetime.fromisoformat(resumed["next_run_at"]) > datetime.now(UTC)


async def test_ac_aut_016_update_null_cost_and_empty_services_clear_only_those(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    _register_mcp_services(client)
    task = await _rest_create(
        client, agent_id, name="Keep Me", max_cost_usd=0.5, mcp_services=["github"]
    )

    _ok(
        await _call(
            client,
            "automation_update",
            {
                "automation_id": task["id"],
                "max_cost_usd": None,
                "mcp_services": [],
                "confirm": True,
            },
        )
    )

    after = (await _rest_get(client, task["id"])).json()
    assert after["max_cost_usd"] is None
    assert after["mcp_services"] == []
    for field in ("name", "prompt", "rrule", "agent_id"):
        assert after[field] == task[field], field


async def test_ac_aut_017_update_state_deleted_returns_rest_message_and_changes_nothing(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    task = await _rest_create(client, agent_id)

    error = _fail(
        await _call(
            client,
            "automation_update",
            {"automation_id": task["id"], "state": "deleted", "confirm": True},
        )
    )

    assert error["http_status"] == 422
    assert "state must be 'active' or 'paused'; use DELETE to delete a task" in error["message"]
    assert (await _rest_get(client, task["id"])).json()["state"] == "active"


async def test_ac_aut_018_update_without_confirm_previews_patch_with_only_rrule(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    task = await _rest_create(client, agent_id)
    new_rule = "FREQ=WEEKLY;BYDAY=SA;BYHOUR=20;BYMINUTE=0"

    preview = _ok(
        await _call(client, "automation_update", {"automation_id": task["id"], "rrule": new_rule})
    )

    assert preview["dry_run"] is True
    assert (preview["method"], preview["path"]) == ("PATCH", f"/v1/scheduled-tasks/{task['id']}")
    assert preview["body"] == {"rrule": new_rule}
    assert (await _rest_get(client, task["id"])).json()["rrule"] == _WEEKLY


async def test_ac_aut_019_viewer_cannot_update_shared_automation(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    shared = await _rest_create(client, agent_id, user=ANNA)
    await client.put(
        f"/v1/scheduled-tasks/{shared['id']}/permissions",
        json={"user_id": JENS, "level": LEVEL_READ},
        headers=headers_for(ANNA),
    )

    error = _fail(
        await _call(
            client,
            "automation_update",
            {"automation_id": shared["id"], "pause": True, "confirm": True},
        )
    )

    assert error["http_status"] == 404
    assert (await _rest_get(client, shared["id"], ANNA)).json()["state"] == "active"


# ── delete ───────────────────────────────────────────────────────────────────


async def test_ac_aut_020_delete_preview_names_task_id_and_run_history(
    client: httpx.AsyncClient, agent_id: str, db_uri: str
) -> None:
    task = await _rest_create(client, agent_id, name="Trading Audit")
    _seed_runs(db_uri, task["id"], 88)

    preview = _ok(await _call(client, "automation_delete", {"automation_id": task["id"]}))

    assert preview["dry_run"] is True
    assert (preview["method"], preview["path"]) == ("DELETE", f"/v1/scheduled-tasks/{task['id']}")
    assert "Trading Audit" in preview["will_lose"]
    assert task["id"] in preview["will_lose"]
    assert "run history" in preview["will_lose"]
    assert (await _rest_get(client, task["id"])).status_code == 200


async def test_ac_aut_021_confirmed_delete_removes_task_but_keeps_run_sessions(
    client: httpx.AsyncClient, agent_id: str, db_uri: str
) -> None:
    task = await _rest_create(client, agent_id, name="Trading Audit")
    sessions = _seed_runs(db_uri, task["id"], 3)
    _ok(await _call(client, "automation_delete", {"automation_id": task["id"]}))

    _ok(await _call(client, "automation_delete", {"automation_id": task["id"], "confirm": True}))

    assert (await _rest_get(client, task["id"])).status_code == 404
    conversations = SqlAlchemyConversationStore(db_uri)
    assert all(conversations.get_conversation(session) is not None for session in sessions)


@pytest.mark.parametrize("not_true", ["true", 1], ids=["string", "one"])
async def test_ac_aut_022_delete_with_non_boolean_confirm_is_refused(
    client: httpx.AsyncClient, agent_id: str, not_true: object
) -> None:
    """AC-MSF-001: a non-boolean confirm is invalid_arguments, not a silent dry run."""
    task = await _rest_create(client, agent_id)

    error = _fail(
        await _call(
            client, "automation_delete", {"automation_id": task["id"], "confirm": not_true}
        )
    )

    assert error["code"] == "invalid_arguments"
    assert "confirm must be a boolean" in error["message"]
    assert (await _rest_get(client, task["id"])).status_code == 200


# ── run now / runs ───────────────────────────────────────────────────────────


async def test_ac_aut_023_run_now_on_paused_task_returns_202_payload_and_records_run(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    task = await _rest_create(client, agent_id)
    await client.patch(
        f"/v1/scheduled-tasks/{task['id']}", json={"state": "paused"}, headers=headers_for(JENS)
    )

    payload = _ok(
        await _call(client, "automation_run_now", {"automation_id": task["id"], "confirm": True})
    )

    assert payload["triggered"] is True
    assert payload["id"] == task["id"]
    runs = _ok(await _call(client, "automation_runs_list", {"automation_id": task["id"]}))["runs"]
    assert [run["id"] for run in runs] == [payload["run_id"]]


async def test_run_now_is_limited_per_project_of_the_automation(
    client: httpx.AsyncClient, agent_id: str, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_AUTOMATION_RUN_RPM", "1")
    projects = SqlAlchemyProjectStore(db_uri)
    tasks = []
    for name, owner_project in (("a1", "a"), ("a2", "a"), ("b1", "b")):
        project_id = owner_project * 32
        if projects.get(project_id, user_id=JENS) is None:
            projects.create(project_id, owner_project, JENS)
        tasks.append(await _rest_create(client, agent_id, name=name, project_id=project_id))
    first, same_project, other_project = (
        {"automation_id": task["id"], "confirm": True} for task in tasks
    )

    _ok(await _call(client, "automation_run_now", first))
    error = _fail(await _call(client, "automation_run_now", same_project))
    assert error["code"] == "rate_limited"
    assert "per project" in error["hint"]
    missing = {"automation_id": "f" * 32, "confirm": True}
    assert _fail(await _call(client, "automation_run_now", missing))["http_status"] == 404
    _ok(await _call(client, "automation_run_now", other_project))


async def test_ac_aut_023_run_now_session_is_new_top_level_with_the_tasks_agent(
    db_uri: str,
) -> None:
    """The app harness mocks dispatch, so no run session exists there.

    The claimed-run executor harness fires a manual run for real: it must create a
    new top-level conversation of the task's agent.
    """
    from tests.server.scheduled.test_claimed_fire import (
        _AGENT_ID,
        _ConversationStore,
        _deps,
        _runs,
    )

    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    created = store.create(
        uuid.uuid4().hex, "nightly", "do it", _WEEKLY, None, _AGENT_ID, "UTC",
        workspace="/repo", host_id=uuid.uuid4().hex,
    )  # fmt: skip
    task = store.get(created.id)
    assert task is not None
    trigger_key = manual_trigger_key(None)
    run = store.request_manual_run(
        task,
        now=1_800_000_000,
        trigger_key=trigger_key,
        host_id=occurrence_host_id(task, trigger_key),
    )
    assert run is not None
    claimed = store.claim_pending_run(run, now=1_800_000_000, lease_seconds=120)
    assert claimed is not None
    task, run = claimed
    conversations = _ConversationStore()
    executor = fire_mod.ClaimedRunExecutor(
        _deps(store, conversation_store=conversations), launch_dispatch=AsyncMock()
    )

    await executor.fire(
        task, StartupLease(store, run, now=lambda: 1_800_000_000, lease_seconds=120)
    )

    [session_id] = conversations.ids
    [request] = conversations.created
    assert request["agent_id"] == _AGENT_ID
    assert request.get("parent_conversation_id") is None
    assert [item.conversation_id for item in _runs(store, task)] == [session_id]


async def test_ac_aut_023_run_now_recorded_run_has_no_session_until_dispatch(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    task = await _rest_create(client, agent_id)
    assert task.get("source_session_id") is None
    assert task["agent_id"] == agent_id

    payload = _ok(
        await _call(client, "automation_run_now", {"automation_id": task["id"], "confirm": True})
    )

    runs = _ok(await _call(client, "automation_runs_list", {"automation_id": task["id"]}))["runs"]
    assert [run["id"] for run in runs] == [payload["run_id"]]
    assert not runs[0].get("session_id") and not runs[0].get("conversation_id")


async def test_ac_aut_024_run_now_without_confirm_previews_and_records_nothing(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    task = await _rest_create(client, agent_id)

    preview = _ok(await _call(client, "automation_run_now", {"automation_id": task["id"]}))

    assert preview["dry_run"] is True
    assert (preview["method"], preview["path"]) == (
        "POST",
        f"/v1/scheduled-tasks/{task['id']}/run",
    )
    runs = _ok(await _call(client, "automation_runs_list", {"automation_id": task["id"]}))["runs"]
    assert runs == []


async def test_ac_aut_025_run_now_without_scheduler_is_rest_503(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> None:
    app = _build_app(db_uri, tmp_path, scheduler=False)
    _seed_users(db_uri, app)
    async with _serve(app, mock_llm, tmp_path) as http:
        task = await _rest_create(http, builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME))
        app.state.scheduled_task_run_now = None  # scheduler subsystem not running

        error = _fail(
            await _call(http, "automation_run_now", {"automation_id": task["id"], "confirm": True})
        )

        assert error["http_status"] == 503
        runs = _ok(await _call(http, "automation_runs_list", {"automation_id": task["id"]}))
        assert runs["runs"] == []


async def test_ac_aut_026_runs_list_pages_20_then_remaining_10(
    client: httpx.AsyncClient, agent_id: str, db_uri: str
) -> None:
    task = await _rest_create(client, agent_id)
    _seed_runs(db_uri, task["id"], 30)

    first = _ok(await _call(client, "automation_runs_list", {"automation_id": task["id"]}))
    assert len(first["runs"]) == 20
    assert first["next_cursor"]

    second = _ok(
        await _call(
            client,
            "automation_runs_list",
            {"automation_id": task["id"], "after": first["next_cursor"]},
        )
    )
    assert len(second["runs"]) == 10
    assert second["next_cursor"] is None
    ids = [run["id"] for run in first["runs"] + second["runs"]]
    assert len(set(ids)) == 30


async def test_ac_aut_027_runs_list_foreign_automation_is_404(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    anna_task = await _rest_create(client, agent_id, user=ANNA)

    error = _fail(await _call(client, "automation_runs_list", {"automation_id": anna_task["id"]}))

    assert error["http_status"] == 404


# ── account matrix: user / unscoped ogc_ / project-scoped ogc_ / revoked ─────


async def _account(client: httpx.AsyncClient, handle: str, **extra: Any) -> dict[str, Any]:
    ensure_live_user(
        client._transport.app.state.team_chat_store.storage_location,  # type: ignore[attr-defined]
        JENS,
    )
    body = {"display_name": "Grok", "handle": handle, "webhook_url": WEBHOOK_OK, **extra}
    created = await client.post("/v1/chat/agent-accounts", json=body, headers=headers_for(JENS))
    assert created.status_code == 201, created.text
    return created.json()


async def test_ac_aut_028_unscoped_agent_account_behaves_like_its_owner(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    token = (await create_account(client, JENS, "grok-jens")).json()["token"]
    await _rest_create(client, agent_id, name="Jens Existing")

    listed = _ok(await _call(client, "automation_list", {}, token=token))
    created = _ok(
        await _call(client, "automation_create", _create_args(agent_id, confirm=True), token=token)
    )
    updated = _ok(
        await _call(
            client,
            "automation_update",
            {"automation_id": created["id"], "pause": True, "confirm": True},
            token=token,
        )
    )

    assert [row["name"] for row in listed["automations"]] == ["Jens Existing"]
    assert created["owner_user_id"] == JENS
    assert updated["state"] == "paused"
    as_user = _ok(await _call(client, "automation_list", {}))
    assert {row["name"] for row in as_user["automations"]} == {
        "Jens Existing",
        "EQUent Weekly Cleanup",
    }


async def test_ac_aut_029_unscoped_agent_account_cannot_reach_foreign_automation(
    client: httpx.AsyncClient, agent_id: str
) -> None:
    token = (await create_account(client, JENS, "grok-jens")).json()["token"]
    anna_task = await _rest_create(client, agent_id, user=ANNA)

    got = _fail(
        await _call(client, "automation_get", {"automation_id": anna_task["id"]}, token=token)
    )
    deleted = _fail(
        await _call(
            client,
            "automation_delete",
            {"automation_id": anna_task["id"], "confirm": True},
            token=token,
        )
    )

    assert (got["http_status"], deleted["http_status"]) == (404, 404)
    assert (await _rest_get(client, anna_task["id"], ANNA)).status_code == 200


async def test_ac_aut_030_project_scoped_agent_account_is_403_out_of_scope_everywhere(
    client: httpx.AsyncClient, agent_id: str, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "EQUent", JENS)
    account = await _account(client, "equent-bot", project_ids=[project_id])
    token = account["token"]
    task = await _rest_create(client, agent_id, name="Untouchable")
    denials: list[dict[str, Any]] = []
    import omnigent.debug_logging as debug_logging

    real = debug_logging.add_audit_attrs

    def spy(**attrs: object) -> None:
        denials.append(dict(attrs))
        real(**attrs)

    monkeypatch.setattr(debug_logging, "add_audit_attrs", spy)
    calls = {
        "automation_create": _create_args(agent_id, confirm=True, name="Blocked"),
        "automation_list": {},
        "automation_get": {"automation_id": task["id"]},
        "automation_update": {"automation_id": task["id"], "pause": True, "confirm": True},
        "automation_delete": {"automation_id": task["id"], "confirm": True},
        "automation_run_now": {"automation_id": task["id"], "confirm": True},
        "automation_runs_list": {"automation_id": task["id"]},
    }
    assert set(calls) == AUTOMATION_TOOL_NAMES

    for name, arguments in calls.items():
        error = _fail(await _call(client, name, arguments, token=token))
        assert error["code"] == "out_of_scope", name
        assert error["http_status"] == 403, name

    assert await _rest_names(client) == ["Untouchable"]
    untouched = (await _rest_get(client, task["id"])).json()
    assert untouched["state"] == "active"
    recorded = [row for row in denials if row.get("scope_denied")]
    assert recorded
    assert {row["account_id"] for row in recorded} == {account["account"]["id"]}


@pytest.mark.parametrize(
    "tool",
    ["automation_create", "automation_update", "automation_delete", "automation_run_now"],
)
async def test_ac_aut_030_project_scoped_unconfirmed_write_is_denied_after_one_read(
    client: httpx.AsyncClient,
    agent_id: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
) -> None:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "EQUent", JENS)
    account = await _account(client, "equent-bot", project_ids=[project_id])
    task = await _rest_create(client, agent_id, name="Untouchable")
    task_path = f"/v1/scheduled-tasks/{task['id']}"
    arguments = {
        "automation_create": _create_args(agent_id, name="Blocked"),
        "automation_update": {"automation_id": task["id"], "pause": True},
        "automation_delete": {"automation_id": task["id"]},
        "automation_run_now": {"automation_id": task["id"]},
    }[tool]
    expected_read = "/v1/scheduled-tasks" if tool == "automation_create" else task_path
    seen = _record_rest_calls(monkeypatch)
    denials: list[dict[str, Any]] = []
    import omnigent.debug_logging as debug_logging

    real = debug_logging.add_audit_attrs

    def spy(**attrs: object) -> None:
        denials.append(dict(attrs))
        real(**attrs)

    monkeypatch.setattr(debug_logging, "add_audit_attrs", spy)

    error = _fail(await _call(client, tool, arguments, token=account["token"]))

    assert (error["code"], error["http_status"]) == ("out_of_scope", 403)
    assert not {"dry_run", "will_lose", "method", "path", "body"} & set(error)
    assert seen == [("GET", expected_read)]
    recorded = [row for row in denials if row.get("scope_denied")]
    assert {row["account_id"] for row in recorded} == {account["account"]["id"]}
    assert await _rest_names(client) == ["Untouchable"]
    assert (await _rest_get(client, task["id"])).json()["state"] == "active"
    runs = _ok(await _call(client, "automation_runs_list", {"automation_id": task["id"]}))
    assert runs["runs"] == []


@pytest.mark.parametrize("as_account", [False, True], ids=["user", "unscoped_account"])
async def test_ac_aut_030_unscoped_previews_still_work_and_mutate_nothing(
    client: httpx.AsyncClient, agent_id: str, as_account: bool
) -> None:
    token = (
        (await create_account(client, JENS, "grok-jens")).json()["token"] if as_account else None
    )
    task = await _rest_create(client, agent_id, name="Untouched")
    previews = {
        "automation_create": _create_args(agent_id, name="Never Created"),
        "automation_update": {"automation_id": task["id"], "pause": True},
        "automation_delete": {"automation_id": task["id"]},
        "automation_run_now": {"automation_id": task["id"]},
    }

    for name, arguments in previews.items():
        preview = _ok(await _call(client, name, arguments, token=token))
        assert preview["dry_run"] is True, name

    assert await _rest_names(client) == ["Untouched"]
    assert (await _rest_get(client, task["id"])).json()["state"] == "active"
    runs = _ok(await _call(client, "automation_runs_list", {"automation_id": task["id"]}))
    assert runs["runs"] == []


async def _shared_with_jens_as_viewer(client: httpx.AsyncClient, agent_id: str) -> dict[str, Any]:
    shared = await _rest_create(client, agent_id, user=ANNA, name="Anna Shared")
    granted = await client.put(
        f"/v1/scheduled-tasks/{shared['id']}/permissions",
        json={"user_id": JENS, "level": LEVEL_READ},
        headers=headers_for(ANNA),
    )
    assert granted.status_code == 200, granted.text
    return shared


@pytest.mark.parametrize("tool", ["automation_update", "automation_delete", "automation_run_now"])
async def test_ac_aut_019_020_030_viewer_preview_is_404_not_found_without_will_lose(
    client: httpx.AsyncClient, agent_id: str, tool: str
) -> None:
    shared = await _shared_with_jens_as_viewer(client, agent_id)
    arguments: dict[str, Any] = {"automation_id": shared["id"]}
    if tool == "automation_update":
        arguments["pause"] = True

    error = _fail(await _call(client, tool, arguments))

    assert error["code"] == "not_found"
    assert error["http_status"] == 404
    assert error["message"] == "Scheduled task not found"
    assert not {"dry_run", "will_lose", "method", "path", "body"} & set(error)
    assert (await _rest_get(client, shared["id"], ANNA)).json()["state"] == "active"
    runs = _ok(await _call(client, "automation_runs_list", {"automation_id": shared["id"]}))
    assert runs["runs"] == []


@pytest.mark.parametrize("tool", ["automation_update", "automation_delete", "automation_run_now"])
@pytest.mark.parametrize("confirm", [False, True], ids=["preview", "confirmed"])
async def test_ac_aut_019_020_viewer_mcp_error_mirrors_rest_status_and_code(
    client: httpx.AsyncClient, agent_id: str, tool: str, confirm: bool
) -> None:
    """AC-AUT-019/020: a viewer's MCP write error equals the REST status, detail and code."""
    shared = await _shared_with_jens_as_viewer(client, agent_id)
    path = f"/v1/scheduled-tasks/{shared['id']}"
    rest_call = {
        "automation_update": lambda: client.patch(
            path, json={"state": "paused"}, headers=headers_for(JENS)
        ),
        "automation_delete": lambda: client.delete(path, headers=headers_for(JENS)),
        "automation_run_now": lambda: client.post(f"{path}/run", headers=headers_for(JENS)),
    }[tool]
    rest = await rest_call()
    assert rest.status_code == 404, (tool, rest.status_code, rest.text)
    rest_error = rest.json()["error"]
    assert rest_error["code"] == "not_found"

    arguments: dict[str, Any] = {"automation_id": shared["id"]}
    if tool == "automation_update":
        arguments["pause"] = True
    if confirm:
        arguments["confirm"] = True
    error = _fail(await _call(client, tool, arguments))

    assert error["http_status"] == rest.status_code
    assert error["code"] == rest_error["code"]
    assert error["message"] == rest_error["message"]
    task = (await _rest_get(client, shared["id"], ANNA)).json()
    assert task["state"] == "active"
    runs = _ok(await _call(client, "automation_runs_list", {"automation_id": shared["id"]}))
    assert runs["runs"] == []


async def test_ac_aut_031_revoked_agent_account_gets_401_and_no_tool_runs(
    client: httpx.AsyncClient, agent_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = (await create_account(client, JENS, "grok-jens")).json()
    revoked = await client.post(
        f"/v1/chat/agent-accounts/{created['account']['id']}/revoke", headers=headers_for(JENS)
    )
    assert revoked.status_code == 204, revoked.text
    seen = _record_rest_calls(monkeypatch)

    response = await _call(client, "automation_list", {}, token=created["token"])

    assert response.status_code == 401, response.text
    assert seen == []


async def test_ac_aut_032_orchestration_source_header_is_not_forwarded(
    client: httpx.AsyncClient, agent_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    forwarded: list[dict[str, str]] = []
    original = _Api.call

    async def spying(self: _Api, method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        forwarded.append(dict(self._headers))
        return await original(self, method, path, *args, **kwargs)

    monkeypatch.setattr(_Api, "call", spying)
    source = {"X-Omnigent-Orchestration-Source": uuid.uuid4().hex}

    spoofed = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "automation_create",
                "arguments": _create_args(agent_id, confirm=True, name="Spoofed"),
            },
        },
        headers={**headers_for(JENS), **source, "MCP-Protocol-Version": "2025-11-25"},
    )
    plain = await _call(
        client, "automation_create", _create_args(agent_id, confirm=True, name="Plain")
    )

    assert _ok(spoofed)["state"] == _ok(plain)["state"] == "active"
    assert forwarded
    assert all("x-omnigent-orchestration-source" not in {k.lower() for k in h} for h in forwarded)


async def test_ac_aut_033_agent_account_is_rate_limited_and_audit_has_no_prompt(
    client: httpx.AsyncClient, agent_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A limit of 3 per minute stands in for 200 calls: the same code path."""
    monkeypatch.setenv("OMNIGENT_AGENT_MCP_RPM", "3")
    reset_chat_rate_limits()
    created = (await create_account(client, JENS, "grok-jens")).json()
    audit: list[dict[str, Any]] = []
    real = mcp_endpoint.add_audit_attrs

    def spy(**attrs: object) -> None:
        audit.append(dict(attrs))
        real(**attrs)

    monkeypatch.setattr(mcp_endpoint, "add_audit_attrs", spy)
    secret_prompt = "very secret prompt text"
    outcomes = []
    for _ in range(5):
        response = await _call(
            client,
            "automation_create",
            _create_args(agent_id, prompt=secret_prompt),
            token=created["token"],
        )
        outcomes.append(response)

    limited = [r for r in outcomes if r.json()["result"].get("isError") is True]
    assert limited
    error = limited[0].json()["result"]["structuredContent"]["error"]
    assert error["code"] == "rate_limited"
    assert 1 <= error["retry_after_s"] <= 60
    calls = [row for row in audit if row.get("action") == "mcp.tools_call"]
    assert calls
    assert all(row["tool"] == "automation_create" for row in calls)
    assert all(row["account_id"] == created["account"]["id"] for row in calls)
    assert secret_prompt not in json.dumps(audit, default=str)


# ── tool surface ─────────────────────────────────────────────────────────────


async def _tools(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    listed = await rpc(client, "tools/list", user=JENS, protocol="2025-11-25")
    return {tool["name"]: tool for tool in listed.json()["result"]["tools"]}


async def test_ac_aut_034_disabled_automations_hide_tools_and_refuse_calls(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> None:
    app = _build_app(db_uri, tmp_path, scheduler=True, automations=False)
    _seed_users(db_uri, app)
    async with _serve(app, mock_llm, tmp_path) as http:
        tools = await _tools(http)
        error = _fail(await _call(http, "automation_list", {}))

    assert not set(tools) & AUTOMATION_TOOL_NAMES
    assert "automations disabled" in error["message"]
    assert error["code"] == "automations_disabled"


async def test_ac_aut_035_descriptions_state_scope_rrule_dry_run_and_will_lose(
    client: httpx.AsyncClient,
) -> None:
    tools = await _tools(client)

    assert set(tools) >= AUTOMATION_TOOL_NAMES
    for name in AUTOMATION_TOOL_NAMES:
        description = tools[name]["description"]
        assert "Owner-scoped" in description, name
        assert "RRULE" in description, name
        schema = tools[name]["inputSchema"]
        assert schema["additionalProperties"] is False, name
    for name in (
        "automation_create",
        "automation_update",
        "automation_delete",
        "automation_run_now",
    ):
        assert "Dry-run unless confirm is true" in tools[name]["description"], name
    assert "will_lose" in tools["automation_delete"]["description"]


async def test_ac_aut_036_full_lifecycle_smoke(
    client: httpx.AsyncClient, agent_id: str, db_uri: str
) -> None:
    args = _create_args(agent_id)
    preview = _ok(await _call(client, "automation_create", args))
    assert preview["dry_run"] is True
    assert await _rest_names(client) == []

    created = _ok(await _call(client, "automation_create", {**args, "confirm": True}))
    task_id = created["id"]

    rows = _ok(await _call(client, "automation_list", {}))["automations"]
    assert [row["id"] for row in rows] == [task_id]
    got = _ok(await _call(client, "automation_get", {"automation_id": task_id}))
    assert got["name"] == "EQUent Weekly Cleanup"

    _ok(
        await _call(
            client, "automation_update", {"automation_id": task_id, "pause": True, "confirm": True}
        )
    )
    assert (
        _ok(await _call(client, "automation_get", {"automation_id": task_id}))["state"] == "paused"
    )
    _ok(
        await _call(
            client,
            "automation_update",
            {"automation_id": task_id, "resume": True, "confirm": True},
        )
    )
    assert (
        _ok(await _call(client, "automation_get", {"automation_id": task_id}))["state"] == "active"
    )

    run = _ok(
        await _call(client, "automation_run_now", {"automation_id": task_id, "confirm": True})
    )
    assert run["triggered"] is True
    runs = _ok(await _call(client, "automation_runs_list", {"automation_id": task_id}))["runs"]
    assert [item["id"] for item in runs] == [run["run_id"]]

    delete_preview = _ok(await _call(client, "automation_delete", {"automation_id": task_id}))
    assert delete_preview["dry_run"] is True
    assert "EQUent Weekly Cleanup" in delete_preview["will_lose"]
    _ok(await _call(client, "automation_delete", {"automation_id": task_id, "confirm": True}))

    gone = _fail(await _call(client, "automation_get", {"automation_id": task_id}))
    assert gone["http_status"] == 404
    assert (await _rest_get(client, task_id)).status_code == 404


async def test_ac_aut_037_list_filters_by_project_and_name(
    client: httpx.AsyncClient, agent_id: str, db_uri: str
) -> None:
    projects = SqlAlchemyProjectStore(db_uri)
    equent, development = uuid.uuid4().hex, uuid.uuid4().hex
    projects.create(equent, "EQUent", JENS)
    projects.create(development, "Omnigent Development", JENS)
    await _rest_create(client, agent_id, name="X EQUent sweep", project_id=equent)
    await _rest_create(client, agent_id, name="Y dev", project_id=development)
    await _rest_create(client, agent_id, name="Z loose")

    async def names(**arguments: str) -> set[str]:
        rows = _ok(await _call(client, "automation_list", arguments))["automations"]
        return {row["name"] for row in rows}

    assert await names(project_id=equent) == {"X EQUent sweep"}
    assert await names(project_id="") == {"Z loose"}
    assert await names(name_contains="equent") == {"X EQUent sweep"}
    assert await names(name_contains="EQUENT") == {"X EQUent sweep"}
