"""Size budget of ``tools/list`` and the role presets bound to agent accounts.

Sizes are measured on the served catalog with every feature but ``mcp_feedback`` on, as
compact JSON; that one has a limit of its own.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.orm import Session

import omnigent.server.mcp_endpoint as mcp_endpoint
from omnigent.db.db_models import SqlChatAgentAccount, SqlProject
from omnigent.db.utils import get_or_create_engine
from omnigent.server.chat_rate_limit import reset_chat_rate_limits
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.server.mcp_output_schemas import OUTPUT_SCHEMAS
from omnigent.server.mcp_tool_meta import (
    AGENT_HIDDEN_TOOLS,
    FEEDBACK_TOOLS,
    MCP_PRESETS,
    MIXED_ALIASES,
    READ_ONLY_TOOLS,
    TOOLSET_BY_TOOL,
)
from omnigent.server.routes.agent_accounts import McpPreset
from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore
from tests.server.chat_testkit import (
    AGENT_SECRET,
    ANNA,
    JENS,
    WEBHOOK_OK,
    build_chat_app,
    channel_id,
    enable_provisioning,
    ensure_live_user,
    headers_for,
    post_message,
)

_CHARS_PER_TOKEN = 4
# The world runs without mcp_feedback, whose two tools are then not in the catalog.
_CATALOG = set(TOOLSET_BY_TOOL) - FEEDBACK_TOOLS
_READS = READ_ONLY_TOOLS - FEEDBACK_TOOLS
_CHAT = {name for name, toolset in TOOLSET_BY_TOOL.items() if toolset == "chat"}
_LEAD_EXCLUDED = {
    "session_workspace_write",
    "project_write",
    "session_mcp_write",
    "policy_read",
    "policy_write",
    "session_access_write",
    "sharing_set",
    "host_fs_mkdir",
    "session_file_delete",
    "automation_create",
    "bot_push_retry",
}
_LEAD_INCLUDED = {
    "create_session",
    "send_message",
    "answer_elicitation",
    "manage_session_write",
    "session_github_read",
    "session_github_write",
    "session_comments_write",
    "session_workspace_read",
    "chat_post",
    "onboarding_submit_answers",
}


class _World:
    def __init__(self, client: httpx.AsyncClient, db_uri: str) -> None:
        self.client = client
        self.db_uri = db_uri

    async def account(self, handle: str, **extra: Any) -> tuple[str, str]:
        """Create an account and return its id and token."""
        response = await self.client.post(
            "/v1/agent-accounts",
            json={"display_name": handle, "handle": handle, **extra},
            headers=headers_for(JENS),
        )
        assert response.status_code == 201, response.text
        body = response.json()
        return body["account"]["id"], body["token"]

    async def patch(self, account_id: str, body: dict[str, Any]) -> httpx.Response:
        return await self.client.patch(
            f"/v1/agent-accounts/{account_id}", json=body, headers=headers_for(JENS)
        )

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        token: str | None = None,
        query: str = "",
    ) -> dict[str, Any]:
        headers = headers_for(None if token else JENS, token)
        headers["MCP-Protocol-Version"] = "2025-11-25"
        response = await self.client.post(
            f"/mcp{query}",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        return response.json()["result"]

    async def tools(self, *, token: str | None = None, query: str = "") -> list[dict[str, Any]]:
        return (await self.rpc("tools/list", token=token, query=query))["tools"]

    async def names(self, *, token: str | None = None, query: str = "") -> set[str]:
        return {tool["name"] for tool in await self.tools(token=token, query=query)}

    async def call(
        self, name: str, arguments: dict[str, Any], *, token: str, query: str = ""
    ) -> dict[str, Any]:
        params = {"name": name, "arguments": arguments}
        return await self.rpc("tools/call", params, token=token, query=query)


@pytest_asyncio.fixture()
async def world(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_World]:
    del runtime_init
    monkeypatch.setenv(FEATURES_ENV_VAR, "team_chat,agent_onboarding")
    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", AGENT_SECRET)
    enable_provisioning(monkeypatch, tmp_path)
    reset_chat_rate_limits()
    ensure_live_user(db_uri, JENS)
    app = build_chat_app(db_uri, tmp_path)
    app.state.automations_available = lambda: True
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield _World(client, db_uri)
    reset_chat_rate_limits()


@contextlib.contextmanager
def _no_backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Fail when a refused call still reaches a tool handler."""
    reached: list[str] = []

    async def spy(request: Any, auth_provider: Any, name: str, args: Any) -> Any:
        reached.append(name)
        return {}

    with monkeypatch.context() as patch:
        patch.setattr(mcp_endpoint, "_call_tool", spy)
        yield reached


def _size(tools: list[dict[str, Any]]) -> int:
    return len(json.dumps({"tools": tools}, separators=(",", ":"), ensure_ascii=False).encode())


def _error(result: dict[str, Any]) -> tuple[str, str]:
    assert result["isError"] is True, result
    structured = result["structuredContent"]
    error = structured.get("error", structured)
    return error["code"], error["message"]


# --- size budget ---


@pytest.mark.parametrize(
    ("query", "preset", "max_tokens", "max_with_schemas"),
    [
        ("?toolsets=core", None, 2700, 4100),
        ("?toolsets=core,chat", None, 5400, 6800),
        ("?toolsets=core,workspace", None, 5300, 7050),
        ("?toolsets=core,automations,bot_push", None, 5150, 7650),
        ("?toolsets=core,workspace&read_only=true", None, 2450, 3800),
        ("", "lead", 9050, 11500),
        ("", "observer", 5350, 7300),
        ("", "admin", 13800, 16700),
        ("", None, 14600, 17600),
    ],
)
async def test_tools_list_stays_inside_its_token_budget(
    world: _World, query: str, preset: str | None, max_tokens: int, max_with_schemas: int
) -> None:
    """Raise a bound only on purpose, and update the table in ``docs/mcp.md`` with it.

    ``max_tokens`` covers what a client gives its model: names, descriptions, and
    input schemas (``chat_*`` output schemas count here too). The schemas in
    ``OUTPUT_SCHEMAS`` come on top, up to ``max_with_schemas``.
    """
    token = None
    if preset is not None:
        _, token = await world.account("bot", mcp_preset=preset)
    tools = await world.tools(token=token, query=query)

    assert tools
    base = [
        {key: value for key, value in tool.items() if key != "outputSchema"}
        if tool["name"] in OUTPUT_SCHEMAS
        else tool
        for tool in tools
    ]
    for catalog, limit in ((base, max_tokens), (tools, max_with_schemas)):
        size = _size(catalog)
        tokens = size // _CHARS_PER_TOKEN
        assert tokens <= limit, f"{len(catalog)} tools, {size} bytes, ~{tokens} tokens"


async def test_feedback_adds_a_bounded_amount_to_the_catalog(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``mcp_feedback`` puts ``intent`` on every tool, so its cost grows with the catalog."""
    before = _size(await world.tools())
    monkeypatch.setattr(mcp_endpoint, "feedback_enabled", lambda state: True)
    tools = await world.tools()

    assert {tool["name"] for tool in tools} == set(TOOLSET_BY_TOOL)
    added = (_size(tools) - before) // _CHARS_PER_TOKEN
    assert 0 < added <= 2800, f"~{added} tokens"
    for tool in tools:
        if tool["name"] in FEEDBACK_TOOLS:
            assert len(tool["description"]) <= 220, tool["name"]


async def test_descriptions_are_short_and_writes_name_confirm(world: _World) -> None:
    for tool in await world.tools():
        name, description = tool["name"], tool["description"]
        # chat_post carries a fixed warning about untrusted bodies; create_session
        # has to say what message does.
        limit = 240 if name in {"chat_post", "create_session"} else 220
        assert len(description) <= limit, (name, len(description))
        assert (
            "Dry-run unless confirm is true." in description
            or (tool["annotations"]["readOnlyHint"])
        ), name


@pytest.mark.parametrize(
    ("name", "other"),
    [
        ("create_session", "send_message"),
        ("session_files_read", "session_workspace_read"),
        ("session_workspace_read", "session_files_read"),
        ("get_session", "get_session_items"),
        ("interrupt_turn", "stop_session"),
        ("stop_session", "interrupt_turn"),
    ],
)
async def test_overlapping_tools_point_at_each_other(world: _World, name: str, other: str) -> None:
    (tool,) = [tool for tool in await world.tools() if tool["name"] == name]
    assert other in tool["description"]


# --- role presets ---


def test_api_and_catalog_name_the_same_presets() -> None:
    assert get_args(McpPreset) == MCP_PRESETS


async def test_no_preset_and_admin_keep_the_full_catalog(world: _World) -> None:
    owner = await world.tools()
    _, plain = await world.account("plain")
    _, admin = await world.account("admin", mcp_preset="admin")

    assert {tool["name"] for tool in owner} == _CATALOG
    expected = [tool for tool in owner if tool["name"] not in AGENT_HIDDEN_TOOLS]
    assert await world.tools(token=plain) == expected
    assert await world.tools(token=admin) == expected


async def test_lead_catalog(world: _World) -> None:
    _, token = await world.account("lead", mcp_preset="lead")
    names = await world.names(token=token)

    assert names >= _LEAD_INCLUDED | _CHAT
    assert not names & _LEAD_EXCLUDED
    assert not names & AGENT_HIDDEN_TOOLS


async def test_observer_catalog_is_every_read_tool(world: _World) -> None:
    _, token = await world.account("observer", mcp_preset="observer")
    assert await world.names(token=token) == _READS


@pytest.mark.parametrize(
    ("preset", "code"), [("lead", "toolset_not_enabled"), ("observer", "read_only_mode")]
)
async def test_calls_outside_the_preset_are_refused_before_the_backend(
    world: _World, monkeypatch: pytest.MonkeyPatch, preset: str, code: str
) -> None:
    _, token = await world.account(preset, mcp_preset=preset)
    allowed = await world.names(token=token)
    refused = _CATALOG - allowed - AGENT_HIDDEN_TOOLS
    assert refused
    with _no_backend(monkeypatch) as reached:
        for name in sorted(refused):
            got, message = _error(await world.call(name, {"confirm": True}, token=token))
            assert got == code, name
            assert preset in message and "tools/list" in message, message
    assert reached == []


async def test_old_tool_names_follow_the_preset(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, lead = await world.account("lead", mcp_preset="lead")
    _, observer = await world.account("observer", mcp_preset="observer")
    shell = {"action": "shell", "session_id": "a" * 32, "command": "true", "confirm": True}
    listing = {"action": "list", "session_id": "a" * 32}
    with _no_backend(monkeypatch) as reached:
        refused = await world.call("session_workspace", shell, token=lead)
        assert _error(refused)[0] == "toolset_not_enabled"
        for args in ({"action": "list"}, {"action": "registry"}):
            refused = await world.call("policy", args, token=lead)
            assert _error(refused)[0] == "toolset_not_enabled"
        for name in sorted(MIXED_ALIASES):
            refused = await world.call(name, {"action": "x", "confirm": True}, token=observer)
            assert _error(refused)[0] == "read_only_mode", name
        assert reached == []
        for token in (lead, observer):
            assert "isError" not in await world.call("session_workspace", listing, token=token)
    assert reached == ["session_workspace"] * 2


async def test_the_query_narrows_a_preset_but_never_widens_it(world: _World) -> None:
    _, token = await world.account("lead", mcp_preset="lead")
    full = await world.names(token=token)

    assert await world.names(token=token, query="?toolsets=core,workspace,admin") == {
        name for name in full if TOOLSET_BY_TOOL[name] in {"core", "workspace", "admin"}
    }
    assert await world.names(token=token, query="?read_only=true") == full & _READS
    refused = await world.call(
        "project_write", {"action": "create"}, token=token, query="?toolsets=admin"
    )
    assert _error(refused)[0] == "toolset_not_enabled"


async def test_url_refusals_name_the_parameter_to_change(world: _World) -> None:
    _, token = await world.account("plain")
    outside = await world.call("list_hosts", {}, token=token, query="?toolsets=core")
    write = await world.call("stop_session", {}, token=token, query="?read_only=true")

    assert "Add workspace to ?toolsets=" in _error(outside)[1]
    assert "read_only" in _error(write)[1]


async def test_a_change_applies_to_the_next_request_and_keeps_other_fields(world: _World) -> None:
    project_id = "a" * 32
    with Session(get_or_create_engine(world.db_uri)) as session:
        session.add(SqlProject(id=project_id, name="Alpha", user_id=JENS, created_at=1))
        session.commit()
    account_id, token = await world.account("bot", project_ids=[project_id])

    changed = await world.patch(account_id, {"mcp_preset": "observer"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["mcp_preset"] == "observer"
    assert changed.json()["project_ids"] == [project_id]
    assert await world.names(token=token) == _READS

    unscoped = await world.patch(account_id, {"project_ids": None})
    assert unscoped.json()["mcp_preset"] == "observer"
    assert unscoped.json()["project_ids"] is None

    cleared = await world.patch(account_id, {"mcp_preset": None})
    assert cleared.json()["mcp_preset"] is None
    assert "session_workspace_write" in await world.names(token=token)


async def test_a_rejected_change_leaves_the_preset(world: _World) -> None:
    account_id, token = await world.account("bot", mcp_preset="observer")

    assert (await world.patch(account_id, {})).status_code == 422
    assert (await world.patch(account_id, {"mcp_preset": "owner"})).status_code == 422
    foreign = {"mcp_preset": None, "project_ids": ["b" * 32]}
    assert (await world.patch(account_id, foreign)).status_code == 404
    stranger = await world.client.patch(
        f"/v1/agent-accounts/{account_id}", json={"mcp_preset": None}, headers=headers_for(ANNA)
    )
    assert stranger.status_code == 404
    for path in ("/v1/agent-accounts", "/v1/chat/agent-accounts"):
        by_bot = await world.client.patch(
            f"{path}/{account_id}", json={"mcp_preset": None}, headers=headers_for(None, token)
        )
        assert by_bot.status_code in {401, 403}, by_bot.text
    assert await world.names(token=token) == _READS


async def test_rotating_the_token_keeps_the_preset(world: _World) -> None:
    account_id, _ = await world.account("bot", mcp_preset="observer")
    rotated = await world.client.post(
        f"/v1/agent-accounts/{account_id}/rotate", headers=headers_for(JENS)
    )
    assert await world.names(token=rotated.json()["token"]) == _READS


async def test_an_unknown_stored_preset_permits_nothing(world: _World) -> None:
    account_id, token = await world.account("bot")
    with Session(get_or_create_engine(world.db_uri)) as session:
        row = session.query(SqlChatAgentAccount).filter_by(id=account_id).one()
        row.mcp_preset = "future"
        session.commit()

    assert await world.names(token=token) == set()
    refused = await world.call("list_sessions", {}, token=token)
    assert _error(refused)[0] == "toolset_not_enabled"
    guide = await world.client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "resources/read",
            "params": {"uri": f"omnigent://onboarding/{'a' * 32}"},
        },
        headers=headers_for(None, token),
    )
    assert guide.json()["error"]["message"] == "toolset_not_enabled"
    direct = await world.client.get("/v1/chat/bootstrap", headers=headers_for(None, token))
    assert direct.status_code == 403


async def test_direct_chat_routes_follow_the_preset(world: _World) -> None:
    general = await channel_id(world.client, JENS, "general")
    statuses: dict[str, int] = {}
    for preset in (None, "lead", "observer"):
        extra = {"mcp_preset": preset, "webhook_url": WEBHOOK_OK}
        account_id, token = await world.account(preset or "plain", **extra)
        SqlAlchemyChatStore(world.db_uri).add_member(general, f"agent:{account_id}")
        posted = await post_message(world.client, JENS, general, "hi", token=token)
        statuses[preset or "plain"] = posted.status_code
        read = await world.client.get(
            f"/v1/chat/channels/{general}/messages", headers=headers_for(None, token)
        )
        assert read.status_code == 200, read.text
        rotated = await world.client.post(
            "/v1/chat/agent-accounts/self/push-secret/rotate", headers=headers_for(None, token)
        )
        assert (rotated.status_code == 403) == (preset is not None), rotated.text

    assert statuses["plain"] == statuses["lead"]
    assert statuses["plain"] < 300
    assert statuses["observer"] == 403


async def test_an_observer_leaves_no_presence_stamp(world: _World) -> None:
    seen: dict[str, bool] = {}
    for preset in ("lead", "observer"):
        account_id, token = await world.account(preset, mcp_preset=preset)
        await world.call("list_sessions", {}, token=token)
        await world.client.get("/v1/chat/channels", headers=headers_for(None, token))
        with Session(get_or_create_engine(world.db_uri)) as session:
            row = session.query(SqlChatAgentAccount).filter_by(id=account_id).one()
            seen[preset] = row.last_seen_at is not None
    assert seen == {"lead": True, "observer": False}


async def test_one_audit_row_names_every_changed_limit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list[dict[str, str | None]] = []

    def record(**attrs: Any) -> None:
        if str(attrs.get("action", "")).startswith("chat.agent_account."):
            rows.append({key: attrs[key] for key in ("action", "outcome", "mcp_preset")})

    monkeypatch.setattr("omnigent.server.routes.agent_accounts.add_audit_attrs", record)
    account_id, _ = await world.account("bot", mcp_preset="lead")
    await world.patch(account_id, {"project_ids": None, "mcp_preset": "observer"})
    await world.patch(account_id, {"project_ids": None})
    await world.patch(account_id, {"mcp_preset": None})

    scope, preset = "chat.agent_account.scope", "chat.agent_account.mcp_preset"
    assert rows == [
        {"action": "chat.agent_account.create", "outcome": "created", "mcp_preset": "lead"},
        {"action": scope, "outcome": "unscoped", "mcp_preset": "observer"},
        {"action": scope, "outcome": "unscoped", "mcp_preset": None},
        {"action": preset, "outcome": "updated", "mcp_preset": "cleared"},
    ]


async def test_a_lead_posts_to_chat_over_mcp(world: _World) -> None:
    """The in-process chat call behind an allowed tool is not refused again."""
    general = await channel_id(world.client, JENS, "general")
    account_id, token = await world.account("lead", mcp_preset="lead")
    SqlAlchemyChatStore(world.db_uri).add_member(general, f"agent:{account_id}")
    posted = await world.call(
        "chat_post", {"channel": general, "body": "hi", "confirm": True}, token=token
    )
    assert not posted.get("isError"), posted
