"""Contract for the ``tools/list`` catalog served by the real ``/mcp`` ASGI app.

Every mode pulls the live catalog, so a new tool cannot ship without
annotations, a short description, or a strict schema.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.server.mcp_endpoint as mcp_endpoint
from omnigent.server.chat_rate_limit import reset_chat_rate_limits
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.server.mcp_tool_meta import MIXED_ALIASES, TOOLSET_BY_TOOL, TOOLSETS, toolset_of
from tests.server.chat_testkit import (
    AGENT_SECRET,
    JENS,
    build_chat_app,
    create_account,
    enable_provisioning,
    headers_for,
    result_json,
)

_ALL_FEATURES = "team_chat,agent_onboarding,mcp_feedback"
_ANNOTATION_KEYS = ("readOnlyHint", "destructiveHint", "openWorldHint")
_BACKEND_CALLS: list[str] = []


@contextlib.asynccontextmanager
async def _client(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    features: str = "",
    automations: bool = False,
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv(FEATURES_ENV_VAR, features)
    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", AGENT_SECRET)
    if features == _ALL_FEATURES:
        enable_provisioning(monkeypatch, tmp_path)
    reset_chat_rate_limits()
    app = build_chat_app(db_uri, tmp_path)
    if automations:
        app.state.automations_available = lambda: True
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    reset_chat_rate_limits()


async def _rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    query: dict[str, str] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    headers = headers_for(None if token else JENS, token)
    headers["MCP-Protocol-Version"] = "2025-11-25"
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    response = await client.post("/mcp", json=body, headers=headers, params=query)
    assert response.status_code == 200, response.text
    return response.json()


async def _tools(
    client: httpx.AsyncClient, *, query: dict[str, str] | None = None, token: str | None = None
) -> list[dict[str, Any]]:
    return (await _rpc(client, "tools/list", query=query, token=token))["result"]["tools"]


async def _call(
    client: httpx.AsyncClient,
    name: str,
    arguments: dict[str, Any],
    *,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    reply = await _rpc(client, "tools/call", {"name": name, "arguments": arguments}, query=query)
    return reply["result"]


def _error_code(result: dict[str, Any]) -> str | None:
    structured = result.get("structuredContent") or {}
    error = structured.get("error")
    return (error or structured).get("code")


@pytest.fixture()
def backend_guard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every dispatch to the backend; contract tests expect none."""
    _BACKEND_CALLS.clear()

    async def spy(request: Any, auth_provider: Any, name: str, args: Any) -> Any:
        _BACKEND_CALLS.append(name)
        raise AssertionError(f"{name} reached the backend")

    monkeypatch.setattr(mcp_endpoint, "_call_tool", spy)
    return _BACKEND_CALLS


def _assert_contract(tools: list[dict[str, Any]]) -> None:
    assert tools
    names = [tool["name"] for tool in tools]
    assert len(names) == len(set(names))
    for tool in tools:
        name = tool["name"]
        annotations = tool["annotations"]
        for key in _ANNOTATION_KEYS:
            assert isinstance(annotations[key], bool), (name, key)
        if annotations["readOnlyHint"]:
            assert annotations["destructiveHint"] is False, name
        assert len(tool["description"]) <= 240, (name, len(tool["description"]))
        schema = tool["inputSchema"]
        assert "anyOf" not in schema and "oneOf" not in schema, name
        assert schema["additionalProperties"] is False, name
        assert toolset_of(name) is not None, f"{name} has no toolset"


async def test_catalog_contract_owner_default(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        tools = await _tools(client)
    _assert_contract(tools)
    names = {tool["name"] for tool in tools}
    assert "sharing_get" in names
    assert "sharing_set" in names
    assert "sharing" not in names
    assert not names & {n for n in TOOLSET_BY_TOOL if n.startswith(("chat_", "bot_push_"))}


async def test_catalog_contract_agent_default(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch, features="team_chat") as client:
        token = (await create_account(client, JENS, "contract-bot")).json()["token"]
        tools = await _tools(client, token=token)
    _assert_contract(tools)


async def test_catalog_contract_read_only(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES) as client:
        tools = await _tools(client, query={"read_only": "TRUE"})
        assert await _tools(client, query={"read_only": "1"}) == tools
        assert await _tools(client, query={"read_only": "yes"}) == tools
        assert len(await _tools(client, query={"read_only": "no"})) > len(tools)
    _assert_contract(tools)
    assert all(tool["annotations"]["readOnlyHint"] is True for tool in tools)
    assert {"health", "list_sessions", "chat_read"} <= {tool["name"] for tool in tools}


async def test_catalog_contract_core_toolset(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES) as client:
        tools = await _tools(client, query={"toolsets": "core"})
    _assert_contract(tools)
    assert 0 < len(tools) < 17
    assert {toolset_of(tool["name"]) for tool in tools} == {"core"}


async def test_catalog_contract_all_features(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(
        db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES, automations=True
    ) as client:
        tools = await _tools(client)
        assert json.dumps(await _tools(client)) == json.dumps(tools)
        scoped = {
            label: [tool["name"] for tool in await _tools(client, query=query)]
            for label, query in {
                "toolsets": {"toolsets": "chat,core"},
                "toolsets_reversed": {"toolsets": "core,chat"},
                "read_only": {"read_only": "true"},
            }.items()
        }
    _assert_contract(tools)
    assert {tool["name"] for tool in tools} == set(TOOLSET_BY_TOOL)
    names = [tool["name"] for tool in tools]
    assert names == [
        name
        for toolset in TOOLSETS
        for name in sorted(name for name, owner in TOOLSET_BY_TOOL.items() if owner == toolset)
    ]
    # Narrowing the list drops tools without reordering the rest.
    assert scoped["toolsets"] == scoped["toolsets_reversed"]
    for narrowed in scoped.values():
        assert narrowed == [name for name in names if name in narrowed]
    for tool in tools:
        if tool["name"].startswith("chat_"):
            assert "idempotentHint" in tool["annotations"]


async def test_agent_does_not_see_tools_it_can_never_call(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES) as client:
        token = (await create_account(client, JENS, "hidden-bot")).json()["token"]
        agent_names = {tool["name"] for tool in await _tools(client, token=token)}
        owner_names = {tool["name"] for tool in await _tools(client)}
    hidden = {
        "onboarding_approve",
        "bot_push_rotate_secret",
        "project_provision",
        "onboarding_delegate",
    }
    assert hidden <= owner_names
    assert not hidden & agent_names
    assert agent_names == owner_names - hidden


async def test_bot_push_is_advertised_only_with_onboarding(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        off = {tool["name"] for tool in await _tools(client)}
    async with _client(db_uri, tmp_path, monkeypatch, features="agent_onboarding") as client:
        on = {tool["name"] for tool in await _tools(client)}
    bot_push = {name for name in TOOLSET_BY_TOOL if name.startswith("bot_push_")}
    assert not off & bot_push
    assert bot_push <= on


async def _instructions(client: httpx.AsyncClient, query: dict[str, str] | None = None) -> str:
    reply = await _rpc(
        client, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}}, query=query
    )
    return reply["result"]["instructions"]


async def test_instructions_follow_the_visible_tools(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        chat_off = await _instructions(client)
        read_only = await _instructions(client, {"read_only": "true"})
    async with _client(db_uri, tmp_path, monkeypatch, features="team_chat") as client:
        chat_on = await _instructions(client)
        chat_read_only = await _instructions(client, {"read_only": "true"})
    assert "chat_" not in chat_off
    assert "confirm" in chat_off
    assert "confirm" not in read_only
    assert "will_lose" not in read_only
    assert "chat_" in chat_on
    assert "chat_" in chat_read_only
    assert "confirm" not in chat_read_only
    for text in (chat_off, read_only, chat_on, chat_read_only):
        assert len(text) < 750


async def test_read_only_rejects_writes_before_the_backend(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_guard: list[str],
) -> None:
    del runtime_init
    async with _client(
        db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES, automations=True
    ) as client:
        tools = await _tools(client)
        writes = {tool["name"] for tool in tools if not tool["annotations"]["readOnlyHint"]}
        for name in sorted(writes | MIXED_ALIASES):
            result = await _call(client, name, {"confirm": True}, query={"read_only": "true"})
            assert result["isError"] is True, name
            assert _error_code(result) == "read_only_mode", name
        ordering = await _call(
            client,
            "project",
            {"action": "order", "ordered_project_ids": None, "confirm": True},
            query={"read_only": "true"},
        )
        assert _error_code(ordering) == "read_only_mode"
    assert backend_guard == []


async def test_malformed_tool_action_and_non_utf8_body(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_guard: list[str],
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        for name in ("session_files", "session_files_read"):
            result = await _call(client, name, {"action": []})
            assert _error_code(result) == "invalid_arguments"
        response = await client.post(
            "/mcp",
            headers={**headers_for(JENS), "Content-Type": "application/json"},
            content=b"\xff",
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32700
    assert backend_guard == []


async def test_toolsets_reject_calls_outside_the_selection(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_guard: list[str],
) -> None:
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        result = await _call(
            client, "session_files", {"action": "list"}, query={"toolsets": "core"}
        )
        assert result["isError"] is True
        assert _error_code(result) == "toolset_not_enabled"
        assert backend_guard == []
        response = await client.post(
            "/mcp",
            params={"toolsets": "core,nope"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers=headers_for(JENS),
        )
        assert response.json()["error"]["code"] == -32602
        assert "nope" in response.json()["error"]["message"]


async def test_every_advertised_tool_refuses_unknown_arguments(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_guard: list[str],
) -> None:
    del runtime_init
    async with _client(
        db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES, automations=True
    ) as client:
        tools = await _tools(client)
        for tool in tools:
            result = await _call(client, tool["name"], {"unexpected_argument": 1})
            assert result["isError"] is True, tool["name"]
            assert _error_code(result) == "invalid_arguments", tool["name"]
    assert backend_guard == []


async def test_results_are_compact_without_nulls(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    payload = {
        "a": None,
        "b": False,
        "c": 0,
        "d": "",
        "e": [],
        "f": {},
        "g": [{"h": None, "i": "ü"}],
    }

    async def fake(request: Any, auth_provider: Any, name: str, args: Any) -> Any:
        return payload

    monkeypatch.setattr(mcp_endpoint, "_call_tool", fake)
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        result = await _call(client, "health", {})
    text = result["content"][0]["text"]
    assert "\n" not in text
    assert text == '{"b":false,"c":0,"d":"","e":[],"f":{},"g":[{"i":"ü"}]}'


def test_dry_run_body_keeps_its_nulls() -> None:
    planned = {"dry_run": True, "body": {"git": None, "title": None}, "extra": None}
    assert mcp_endpoint._compact_payload(planned) == {
        "dry_run": True,
        "body": {"git": None, "title": None},
    }


async def test_oversized_results_become_a_valid_truncation_envelope(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    cap = 1024
    monkeypatch.setenv("OMNIGENT_MCP_MAX_RESPONSE_BYTES", str(cap))

    async def fake(request: Any, auth_provider: Any, name: str, args: Any) -> Any:
        return {"rows": ["x" * 100] * 50}

    monkeypatch.setattr(mcp_endpoint, "_call_tool", fake)
    async with _client(db_uri, tmp_path, monkeypatch, features="team_chat") as client:
        result = await _call(client, "list_sessions", {})
        chat_result = await _call(client, "chat_list_channels", {})
    text = result["content"][0]["text"]
    assert len(text.encode()) <= cap
    envelope = result_json(result)
    assert envelope["truncated"] is True
    assert envelope["max_bytes"] == cap
    assert envelope["original_bytes"] > cap
    assert envelope["preview"].startswith('{"rows":["xxx')
    assert "paginate" in envelope["hint"]
    assert chat_result["isError"] is True
    assert _error_code(chat_result) == "response_too_large"
    assert len(chat_result["content"][0]["text"].encode()) <= cap


# ---------------------------------------------------------------------------
# Step 2: split tools, aliases, read-only filtering
# ---------------------------------------------------------------------------

from omnigent.server.mcp_tool_meta import (  # noqa: E402
    SPLIT_TOOL_ACTIONS,
    alias_canonical,
)

_SPLIT_PAIRS = [
    ("session_files_read", "session_file_delete"),
    ("session_workspace_read", "session_workspace_write"),
    ("session_github_read", "session_github_write"),
    ("manage_session_read", "manage_session_write"),
    ("session_comments_list", "session_comments_write"),
    ("host_fs_read", "host_fs_mkdir"),
    ("project_read", "project_write"),
    ("policy_read", "policy_write"),
    ("session_mcp_list", "session_mcp_write"),
    ("session_access_read", "session_access_write"),
    ("sharing_get", "sharing_set"),
]


async def test_mixed_aliases_not_in_tools_list(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old mixed names must NOT appear in tools/list."""
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        names = {t["name"] for t in await _tools(client)}
    for alias in MIXED_ALIASES:
        assert alias not in names, f"alias {alias!r} should not be in tools/list"


async def test_split_tools_in_tools_list(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every new split tool must appear in tools/list (no read_only filter)."""
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        names = {t["name"] for t in await _tools(client)}
    for read_name, write_name in _SPLIT_PAIRS:
        assert read_name in names, f"{read_name!r} missing from tools/list"
        assert write_name in names, f"{write_name!r} missing from tools/list"


async def test_split_read_tools_visible_in_read_only_mode(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In ?read_only=true, only the read half of each pair must appear."""
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        names = {t["name"] for t in await _tools(client, query={"read_only": "true"})}
    for read_name, write_name in _SPLIT_PAIRS:
        assert read_name in names, f"{read_name!r} should be visible in read_only mode"
        assert write_name not in names, f"{write_name!r} should be hidden in read_only mode"


@pytest.mark.parametrize(
    "alias,read_action,write_action",
    [
        ("session_files", "list", "delete"),
        ("session_workspace", "read", "write"),
        ("session_github", "info", "attach_pr"),
        ("manage_session", "children", "update"),
        ("session_comments", None, "add"),
        ("host_fs", "list", "mkdir"),
        ("project", "get", "create"),
        ("policy", "list", "create"),
        ("session_mcp", None, "create"),
        ("session_access", "list", "grant"),
        ("sharing", None, None),
    ],
)
def test_alias_canonical_routing(
    alias: str, read_action: str | None, write_action: str | None
) -> None:
    """alias_canonical must map each alias + action to the correct split tool."""
    read_tool, write_tool = None, None
    for r, w in _SPLIT_PAIRS:
        # Match by alias prefix heuristic — exact pairs from the table
        if alias == "session_files" and r == "session_files_read":
            read_tool, write_tool = r, w
            break
        if alias == "session_workspace" and r == "session_workspace_read":
            read_tool, write_tool = r, w
            break
        if alias == "session_github" and r == "session_github_read":
            read_tool, write_tool = r, w
            break
        if alias == "manage_session" and r == "manage_session_read":
            read_tool, write_tool = r, w
            break
        if alias == "session_comments" and r == "session_comments_list":
            read_tool, write_tool = r, w
            break
        if alias == "host_fs" and r == "host_fs_read":
            read_tool, write_tool = r, w
            break
        if alias == "project" and r == "project_read":
            read_tool, write_tool = r, w
            break
        if alias == "policy" and r == "policy_read":
            read_tool, write_tool = r, w
            break
        if alias == "session_mcp" and r == "session_mcp_list":
            read_tool, write_tool = r, w
            break
        if alias == "session_access" and r == "session_access_read":
            read_tool, write_tool = r, w
            break
        if alias == "sharing" and r == "sharing_get":
            read_tool, write_tool = r, w
            break

    assert read_tool is not None, f"no pair found for alias {alias!r}"
    if read_action is not None:
        assert alias_canonical(alias, read_action) == read_tool
    if write_action is not None:
        assert alias_canonical(alias, write_action) == write_tool


# ---------------------------------------------------------------------------
# Step 3: callback_auth removed from onboarding MCP schema
# ---------------------------------------------------------------------------


def test_onboarding_submit_answers_has_no_callback_auth_field() -> None:
    """onboarding_submit_answers must not declare callback_auth."""
    from omnigent.server.agent_onboarding import onboarding_tool_definitions

    for tool in onboarding_tool_definitions():
        if tool["name"] == "onboarding_submit_answers":
            props = tool["inputSchema"].get("properties", {})
            assert "callback_auth" not in props, (
                "callback_auth must not be in onboarding_submit_answers schema"
            )
            return
    pytest.fail("onboarding_submit_answers tool not found")


# ---------------------------------------------------------------------------
# Step 2b: action enforcement — read tools reject write actions and vice versa
# ---------------------------------------------------------------------------

# (alias_canonical signature update: now accepts args for project+order routing)


@pytest.mark.parametrize(
    "tool,own_actions,wrong_actions",
    [
        # Read tools — reject write actions
        ("session_files_read", ("list", "get", "content"), ("delete",)),
        ("session_workspace_read", ("list", "read", "search"), ("write", "delete", "shell")),
        ("session_github_read", ("info", "ci", "changes", "diff"), ("attach_pr", "preferences")),
        ("manage_session_read", ("children", "agent", "labels"), ("update", "delete")),
        ("host_fs_read", ("list", "worktrees"), ("mkdir",)),
        ("project_read", ("get", "usage", "order"), ("create", "delete")),
        ("policy_read", ("list", "get", "registry"), ("create", "delete")),
        ("session_access_read", ("list", "owner"), ("grant", "revoke")),
        # Write tools — reject read actions
        ("session_workspace_write", ("write", "edit", "delete", "shell"), ("list", "read")),
        ("session_github_write", ("attach_pr", "preferences"), ("info", "diff")),
        (
            "manage_session_write",
            ("update", "fork", "delete", "reset_model"),
            ("children", "agent"),
        ),
        ("session_comments_write", ("add", "update", "delete", "send"), ("list",)),
        ("project_write", ("create", "update", "delete", "order"), ("get", "usage")),
        ("policy_write", ("create", "update", "delete", "evaluate"), ("list", "registry")),
        ("session_mcp_write", ("create", "update", "delete"), ("list",)),
        ("session_access_write", ("grant", "revoke"), ("list", "owner")),
    ],
)
async def test_split_tool_rejects_wrong_actions(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_guard: list[str],
    tool: str,
    own_actions: tuple[str, ...],
    wrong_actions: tuple[str, ...],
) -> None:
    """Every split tool must reject wrong-side actions before any backend call."""
    del runtime_init, own_actions
    async with _client(db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES) as client:
        for bad_action in wrong_actions[:2]:
            # Use minimal args; include session_id/confirm only when in the tool's schema.
            args: dict[str, Any] = {"action": bad_action}
            if "session" in tool:
                args["session_id"] = "s1"
            result = await _call(client, tool, args)
            assert result["isError"] is True, (
                f"{tool} with action={bad_action!r} should be rejected"
            )
            assert _error_code(result) == "invalid_arguments", (
                f"{tool}+{bad_action}: expected invalid_arguments, got {_error_code(result)!r}"
            )
    assert backend_guard == [], f"backend was reached for wrong action: {backend_guard}"


def test_split_tools_accept_every_action_they_advertise() -> None:
    """The action enum in a split tool's schema and its argument validation agree."""
    split_names = {name for pair in _SPLIT_PAIRS for name in pair}
    advertised = {
        tool["name"]: tool["inputSchema"]["properties"]["action"]["enum"]
        for tool in mcp_endpoint.tool_definitions()
        if tool["name"] in split_names and "action" in tool["inputSchema"]["properties"]
    }
    assert set(advertised) == set(SPLIT_TOOL_ACTIONS)

    rejected = []
    for name, actions in advertised.items():
        for action in actions:
            try:
                mcp_endpoint.validate_tool_arguments(name, {"action": action})
            except mcp_endpoint.ToolFailure as failure:
                rejected.append(f"{name}/{action}: {failure}")
    assert rejected == []


async def test_split_tool_rejects_wrong_actions_in_read_only_mode(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_guard: list[str],
) -> None:
    """In read_only mode, read tools still reject write actions as invalid_arguments."""
    del runtime_init
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        result = await _call(
            client,
            "project_read",
            {"action": "delete", "project_id": "x"},
            query={"read_only": "true"},
        )
        assert result["isError"] is True
        assert _error_code(result) == "invalid_arguments", (
            f"expected invalid_arguments, got {_error_code(result)!r}"
        )
    assert backend_guard == []


def test_project_order_alias_read_without_ids() -> None:
    """project+order without ordered_project_ids is a read (GET /v1/projects/order)."""
    from omnigent.server.mcp_tool_meta import alias_canonical

    # No args → read
    assert alias_canonical("project", "order") == "project_read"
    assert alias_canonical("project", "order", {}) == "project_read"
    assert alias_canonical("project", "order", {"project_id": "x"}) == "project_read"
    # With ordered_project_ids → write
    assert alias_canonical("project", "order", {"ordered_project_ids": ["a", "b"]}) == (
        "project_write"
    )
    assert alias_canonical("project", "order", {"ordered_project_ids": None}) == "project_write"
