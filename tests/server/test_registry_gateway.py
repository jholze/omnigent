"""Registry MCP caller identity follows the app's auth provider."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.server import mcp_policy_adapter
from omnigent.server.auth import RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.mcp_policy_adapter import McpPolicyAdapter
from omnigent.server.registry_gateway import registry_user
from omnigent.server.routes.connections_base import ConnectionError


def test_registry_user_prefers_the_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")

    assert registry_user({"run_as": "alice"}, UnifiedAuthProvider(source="accounts")) == "alice"


def test_registry_user_falls_back_only_for_local_header_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The single-user marker is not enough: accounts mode must not use local."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    # The process env says header. The app provider is what /v1/info uses.
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    header = UnifiedAuthProvider(source="header")

    assert registry_user(None, header) == RESERVED_USER_LOCAL

    with pytest.raises(ConnectionError, match="authenticated user"):
        registry_user(None, UnifiedAuthProvider(source="accounts"))

    with pytest.raises(ConnectionError, match="authenticated user"):
        registry_user({}, UnifiedAuthProvider(source="oidc"))


def test_registry_user_without_the_marker_requires_an_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")

    with pytest.raises(ConnectionError, match="authenticated user"):
        registry_user(None, UnifiedAuthProvider(source="header"))


def test_registry_user_without_a_provider_uses_the_local_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No provider is /v1/info mode ``none``, which still counts as local."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "accounts")

    assert registry_user(None, None) == RESERVED_USER_LOCAL


class _FakeFactory:
    """Factory stand-in whose preflight refusal text is set by the test."""

    def __init__(self, tool_error: str | None) -> None:
        self.tool_error = tool_error
        self.preflight_calls: list[tuple[Any, ...]] = []

    def has_tool_providers(self) -> bool:
        return True

    def session_active(self, conversation: Any, owner: Any) -> bool:
        return True

    async def preflight_tool_request(
        self, request: Any, *args: Any, gate_only: bool = False
    ) -> str | None:
        self.preflight_calls.append(args)
        return self.tool_error


class _FakeRequest:
    def __init__(self, body: dict[str, Any], **state: Any) -> None:
        self._body = body
        self.app = SimpleNamespace(state=SimpleNamespace(**state))

    async def json(self) -> dict[str, Any]:
        return self._body


def _adapter(provider: UnifiedAuthProvider | None) -> McpPolicyAdapter:
    return McpPolicyAdapter(SimpleNamespace(), SimpleNamespace(), provider, None)


def _tool_call_body() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "project_board_read", "arguments": {}},
    }


@pytest.mark.asyncio
async def test_factory_authorize_returns_preflight_error_and_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Factory authorization carries the preflight refusal, actor and registry user."""
    actor = {"run_as": "alice", "extra": "x"}
    monkeypatch.setattr(
        mcp_policy_adapter, "runner_authorized", lambda request, conv, bound_only=False: True
    )
    monkeypatch.setattr(
        mcp_policy_adapter, "mcp_policy_actor", lambda request, conv, caller: actor
    )
    factory = _FakeFactory("board is closed")
    request = _FakeRequest(
        {}, factory=factory, mcp_registry_auth=UnifiedAuthProvider(source="accounts")
    )
    conv = SimpleNamespace()

    context = await _adapter(None)._authorize_factory(request, conv, "alice")  # type: ignore[arg-type]

    assert context.tool_error == "board is closed"
    assert context.policy_actor is actor
    assert context.credential_user == "alice"
    assert factory.preflight_calls == [(conv, actor)]


@pytest.mark.asyncio
async def test_registry_authorize_uses_two_arg_registry_user_with_registry_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry service resolves its user from the actor and the app's registry auth."""
    conv = SimpleNamespace(archived=False)
    spec = SimpleNamespace(
        mcp_servers=[SimpleNamespace(transport="registry", name="svc")],
    )
    seen: list[tuple[Any, Any]] = []
    users: list[str] = []

    class _Registry:
        def service(self, service_id: str, user: str) -> str:
            users.append(user)
            return "service"

    def fake_registry_user(actor: Any, auth: Any) -> str:
        seen.append((actor, auth))
        return actor["run_as"]

    async def allow(*args: Any, **kwargs: Any) -> None:
        return None

    registry_auth = UnifiedAuthProvider(source="accounts")
    monkeypatch.setattr(mcp_policy_adapter, "require_user", lambda request, provider: "alice")
    monkeypatch.setattr(mcp_policy_adapter, "require_access", allow)
    monkeypatch.setattr(mcp_policy_adapter, "registry_user", fake_registry_user)
    monkeypatch.setattr(mcp_policy_adapter, "_load_agent_spec_for_session", lambda c, s: spec)
    monkeypatch.setattr(mcp_policy_adapter, "mcp_policy_actor", lambda request, conv, caller: None)
    adapter = McpPolicyAdapter(
        SimpleNamespace(get_conversation=lambda session_id, *, label_keys=None: conv),
        SimpleNamespace(),
        None,
        None,
    )
    request = _FakeRequest({}, mcp_registry=_Registry(), mcp_registry_auth=registry_auth)

    context = await adapter.authorize(request, "s1", "svc")  # type: ignore[arg-type]

    assert seen == [({"run_as": "alice"}, registry_auth)]
    assert users == ["alice"]
    assert context.credential_user == "alice"


@pytest.mark.asyncio
async def test_preflight_returns_tool_error_for_a_disabled_factory_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_policy_adapter, "require_user", lambda request, provider: "alice")
    factory = _FakeFactory("board is closed")

    response = await _adapter(None).preflight(
        _FakeRequest(_tool_call_body(), factory=factory),  # type: ignore[arg-type]
        FACTORY_MCP_SERVICE,
    )

    assert response is not None
    payload = json.loads(response.body)
    assert payload["id"] == 7
    assert payload["result"] == {
        "content": [{"type": "text", "text": "board is closed"}],
        "isError": True,
    }


@pytest.mark.asyncio
async def test_preflight_passes_through_when_open_or_not_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_policy_adapter, "require_user", lambda request, provider: "alice")
    adapter = _adapter(None)
    open_factory = _FakeRequest(_tool_call_body(), factory=_FakeFactory(None))

    assert await adapter.preflight(open_factory, FACTORY_MCP_SERVICE) is None  # type: ignore[arg-type]
    closed = _FakeRequest(_tool_call_body(), factory=_FakeFactory("board is closed"))
    assert await adapter.preflight(closed, "other-service") is None  # type: ignore[arg-type]
