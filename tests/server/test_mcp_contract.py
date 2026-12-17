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
from omnigent.server.mcp_tool_meta import TOOLSET_BY_TOOL, toolset_of
from tests.server.chat_testkit import (
    AGENT_SECRET,
    JENS,
    build_chat_app,
    create_account,
    headers_for,
)

_ALL_FEATURES = "team_chat,agent_onboarding"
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
        assert len(tool["description"]) <= 250, (name, len(tool["description"]))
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
    assert "sharing" in names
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
    assert 0 < len(tools) < 15
    assert {toolset_of(tool["name"]) for tool in tools} == {"core"}


async def test_catalog_contract_all_features(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime_init
    async with _client(
        db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES, automations=True
    ) as client:
        tools = await _tools(client)
    _assert_contract(tools)
    assert {tool["name"] for tool in tools} == set(TOOLSET_BY_TOOL)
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
    hidden = {"onboarding_approve", "bot_push_rotate_secret"}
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
    async with _client(db_uri, tmp_path, monkeypatch, features=_ALL_FEATURES) as client:
        for name in ("create_session", "session_files", "chat_post", "onboarding_reset"):
            result = await _call(client, name, {"confirm": True}, query={"read_only": "true"})
            assert result["isError"] is True, name
            assert _error_code(result) == "read_only_mode", name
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
    async with _client(db_uri, tmp_path, monkeypatch) as client:
        result = await _call(client, "list_sessions", {})
    text = result["content"][0]["text"]
    assert len(text.encode()) <= cap
    envelope = json.loads(text)
    assert envelope["truncated"] is True
    assert envelope["max_bytes"] == cap
    assert envelope["original_bytes"] > cap
    assert envelope["preview"].startswith('{"rows":["xxx')
    assert "paginate" in envelope["hint"]
