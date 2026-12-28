"""Focused tests for the MCP audit security fixes (AC-MSF-001..004).

AC-MSF-001: unknown arguments and non-boolean confirm/wait are refused with
invalid_arguments before any REST call or side effect.
AC-MSF-002: a watched turn that ends failed returns isError:true keeping the
observed fields; timed_out stays a normal result with a poll hint.
AC-MSF-003: raw non-JSON error bodies and httpx exception text never reach
the caller; they are logged server-side instead.
AC-MSF-004: session_github pr_action is an attach/remove enum and the
preview's effect text follows the action.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server import mcp_endpoint
from omnigent.server.mcp_endpoint import ToolFailure, _Api, _TurnState, tool_definitions
from tests.server.test_mcp_endpoint import (
    _bind_scripted,
    _confirmed_session,
    _rpc_body,
    _send,
    _tool_text,
    _unbind_scripted,
    mcp_app,
    mcp_client,
)
from tests.server.test_mcp_extensions import _record_calls

_ = mcp_app, mcp_client  # re-exported fixtures


async def _call(client: httpx.AsyncClient, name: str, arguments: dict[str, Any]) -> httpx.Response:
    return await client.post(
        "/mcp",
        json=_rpc_body("tools/call", {"name": name, "arguments": arguments}),
    )


def _error(response: httpx.Response) -> tuple[str | None, str]:
    """(structured code, text) of a failed tool call."""
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result.get("isError") is True, result
    structured = result.get("structuredContent")
    code = structured.get("code") if isinstance(structured, dict) else None
    return code, str(result["content"][0]["text"])


def _assert_unknown_tool(response: httpx.Response, name: str) -> None:
    """The call is a JSON-RPC -32602 error, not a tool result."""
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["error"] == {"code": -32602, "message": f"Unknown tool: {name}"}
    assert "result" not in payload


# ── AC-MSF-001: central argument validation ──────────────────────────────────


async def test_unknown_argument_refused_before_any_rest_call(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stray key on a write tool is invalid_arguments; no REST call happens."""
    seen = _record_calls(monkeypatch)
    session_id = await _confirmed_session(mcp_client, "msf-unknown")
    seen.clear()

    code, text = _error(
        await _call(
            mcp_client,
            "manage_session",
            {
                "action": "delete",
                "session_id": session_id,
                "confirm": True,
                "cascade": True,
                "titel": "typo",
            },
        )
    )
    assert code == "invalid_arguments"
    assert text == "invalid arguments for manage_session: unknown argument cascade, titel"
    assert seen == []
    # The session is still there: nothing was deleted.
    listed = _tool_text(await _call(mcp_client, "get_session", {"session_id": session_id}))
    assert listed["id"] == session_id


async def test_unknown_argument_refused_on_core_read_tools(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core reads refuse stray keys too, before their GET runs."""
    seen = _record_calls(monkeypatch)
    code, text = _error(await _call(mcp_client, "list_sessions", {"limit": 5, "page": 2}))
    assert code == "invalid_arguments"
    assert "unknown argument page" in text
    assert seen == []


async def test_string_confirm_is_refused_not_downgraded(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """confirm:"true" is invalid_arguments, never a silent dry run or a write."""
    seen = _record_calls(monkeypatch)
    session_id = await _confirmed_session(mcp_client, "msf-confirm")
    seen.clear()
    code, text = _error(
        await _call(
            mcp_client,
            "send_message",
            {"session_id": session_id, "text": "hi", "confirm": "true"},
        )
    )
    assert code == "invalid_arguments"
    assert "confirm must be a boolean" in text
    assert seen == []


async def test_string_wait_is_refused(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wait:"true" is invalid_arguments instead of silently becoming no-wait."""
    seen = _record_calls(monkeypatch)
    session_id = await _confirmed_session(mcp_client, "msf-wait")
    seen.clear()
    code, text = _error(
        await _call(
            mcp_client,
            "send_message",
            {"session_id": session_id, "text": "hi", "confirm": True, "wait": "true"},
        )
    )
    assert code == "invalid_arguments"
    assert "wait must be a boolean" in text
    assert seen == []


async def test_unknown_tool_keeps_its_error(mcp_client: httpx.AsyncClient) -> None:
    """An unknown tool name is a protocol error, not invalid_arguments."""
    _assert_unknown_tool(await _call(mcp_client, "no_such_tool", {"x": 1}), "no_such_tool")


async def test_invalid_arguments_is_audited(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit outcome records error_code invalid_arguments."""
    seen: list[dict[str, Any]] = []
    real = mcp_endpoint.add_audit_attrs

    def spy(**attrs: Any) -> None:
        seen.append(dict(attrs))
        real(**attrs)

    monkeypatch.setattr(mcp_endpoint, "add_audit_attrs", spy)
    await _call(mcp_client, "list_agents", {"scope": "user", "bogus": 1})
    attrs = seen[-1]
    assert attrs["action"] == "mcp.tools_call"
    assert attrs["outcome"] == "error"
    assert attrs["error_code"] == "invalid_arguments"
    await _call(mcp_client, "no_such_tool", {})
    assert seen[-1]["tool"] == "no_such_tool"
    assert seen[-1]["outcome"] == "error"
    assert seen[-1]["error_code"] == "unknown_tool"


# ── AC-MSF-002: failed watched turn is an error result ───────────────────────


def test_turn_state_failed_marks_error_and_timeout_hints_poll() -> None:
    """to_result flags a failed turn; a timeout keeps a normal result + hint."""
    state = _TurnState()
    state.observe({"type": "response.output_text.delta", "delta": "partial", "message_id": "m"})
    state.observe({"type": "response.failed", "response": {"error": {"message": "boom"}}})
    result = state.to_result({"ok": True}, False)
    assert result["status"] == "failed"
    assert result["reply"] == "partial"
    assert result["_mcp_is_error"] is True

    timed = _TurnState()
    timed.observe({"type": "session.status", "status": "running", "response_id": "r1"})
    timed.finish("timeout")
    out = timed.to_result({"ok": True}, True)
    assert "_mcp_is_error" not in out
    assert out["timed_out"] is True
    assert out["next"] == "poll get_session_items"


async def test_failed_watched_turn_returns_is_error(mcp_client: httpx.AsyncClient) -> None:
    """send_message wait over a turn that fails: isError true, reply kept."""
    session_id = await _confirmed_session(mcp_client, "msf-failed")
    sessions_module, original, runner = await _bind_scripted(session_id, "record")
    try:
        # Emit a running status, then a hard failure, once the message posts.
        async def emit_failure() -> None:
            events = [
                {"type": "session.status", "status": "running"},
                {
                    "type": "response.output_text.delta",
                    "delta": "half",
                    "message_id": "m1",
                },
                {
                    "type": "response.failed",
                    "response": {"error": {"message": "harness died"}},
                },
            ]
            await runner._emit([f"data: {json.dumps(event)}\n\n" for event in events])

        import asyncio

        task = asyncio.create_task(emit_failure())
        sent = await mcp_client.post(
            "/mcp",
            json=_rpc_body(
                "tools/call",
                {
                    "name": "send_message",
                    "arguments": {
                        "session_id": session_id,
                        "text": "ping from mcp",
                        "confirm": True,
                        "wait": True,
                        "timeout_seconds": 15,
                    },
                },
            ),
        )
        await task
        result = sent.json()["result"]
        assert result.get("isError") is True, result
        outcome = json.loads(result["content"][0]["text"])
        assert outcome["status"] == "failed"
        assert outcome["error"] == "harness died"
        assert outcome["reply"] == "half"
        assert "_mcp_is_error" not in outcome
    finally:
        await _unbind_scripted(sessions_module, original, runner)


async def test_timed_out_watch_stays_normal_with_poll_hint(
    mcp_client: httpx.AsyncClient,
) -> None:
    """A timed-out watch is not an error and says to poll get_session_items."""
    session_id = await _confirmed_session(mcp_client, "msf-timeout")
    sessions_module, original, runner = await _bind_scripted(session_id, "timeout")
    try:
        outcome = await _send(mcp_client, session_id, timeout_seconds=1)
        assert outcome["timed_out"] is True
        assert outcome["next"] == "poll get_session_items"
    finally:
        await _unbind_scripted(sessions_module, original, runner)


# ── AC-MSF-003: sanitized errors ─────────────────────────────────────────────


class _FailingApp:
    """ASGI app answering every request with one canned response."""

    def __init__(self, status: int, body: bytes, content_type: str = "text/html") -> None:
        self.status = status
        self.body = body
        self.content_type = content_type

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status,
                "headers": [(b"content-type", self.content_type.encode())],
            }
        )
        await send({"type": "http.response.body", "body": self.body})


def _api_for(app: Any, mcp_app: FastAPI) -> _Api:
    """An _Api whose in-process transport serves *app* instead of the real one."""
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [],
        "query_string": b"",
        "app": mcp_app,
        "state": {},
    }
    request = Request(scope)
    api = _Api(request, None)
    api._app = app
    return api


async def test_raw_non_json_error_body_is_not_returned(
    mcp_app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    """A proxy-style HTML 500 body is logged, never echoed to the caller."""
    secret = "INTERNAL-STACK-7f3a /srv/private/path"
    body = f"<html><body><pre>{secret}</pre></body></html>".encode()
    api = _api_for(_FailingApp(500, body), mcp_app)
    with caplog.at_level(logging.WARNING, logger="omnigent.server.mcp_endpoint"):
        with pytest.raises(ToolFailure) as caught:
            await api.call("GET", "/v1/sessions/abc")
    message = str(caught.value)
    assert secret not in message
    assert "<html>" not in message
    assert message == (
        "Omnigent GET /v1/sessions/abc failed with HTTP 500; "
        "check the arguments and retry, or read the session state."
    )
    assert caught.value.http_status == 500
    assert secret in caplog.text


async def test_structured_error_message_passes_through(mcp_app: FastAPI) -> None:
    """The error.message envelope is untouched by the sanitizing."""
    body = json.dumps({"error": {"code": "not_found", "message": "Session not found"}}).encode()
    api = _api_for(_FailingApp(404, body, "application/json"), mcp_app)
    with pytest.raises(ToolFailure) as caught:
        await api.call("GET", "/v1/sessions/abc")
    assert str(caught.value) == "Session not found"
    assert caught.value.code == "not_found"


async def test_httpx_exception_text_is_not_returned(
    mcp_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Transport exception text is logged server-side, not sent to the caller."""
    api = _api_for(mcp_app, mcp_app)
    secret = "connect internals: 10.0.0.7:9999 refused"

    async def boom(*_args: Any, **_kwargs: Any) -> httpx.Response:
        raise httpx.ConnectError(secret)

    monkeypatch.setattr(httpx.AsyncClient, "request", boom)
    with caplog.at_level(logging.WARNING, logger="omnigent.server.mcp_endpoint"):
        with pytest.raises(ToolFailure) as caught:
            await api.call("GET", "/v1/hosts")
    message = str(caught.value)
    assert secret not in message
    assert message == (
        "Omnigent GET /v1/hosts failed; check the arguments and retry, or read the session state."
    )
    assert secret in caplog.text


# ── AC-MSF-004: pr_action enum and effect text ───────────────────────────────


def test_pr_action_is_declared_as_enum() -> None:
    tool = next(item for item in tool_definitions() if item["name"] == "session_github_write")
    pr_action = tool["inputSchema"]["properties"]["pr_action"]
    assert pr_action["enum"] == ["attach", "remove"]


async def test_pr_action_refuses_unknown_value(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pr_action outside attach/remove is invalid_arguments before any call."""
    seen = _record_calls(monkeypatch)
    session_id = await _confirmed_session(mcp_client, "msf-pr")
    seen.clear()
    code, text = _error(
        await _call(
            mcp_client,
            "session_github",
            {
                "action": "attach_pr",
                "session_id": session_id,
                "url": "https://github.com/example/repo/pull/1",
                "pr_action": "detach",
            },
        )
    )
    assert code == "invalid_arguments"
    assert "pr_action must be attach or remove" in text
    assert seen == []


async def test_pr_preview_effect_follows_the_action(mcp_client: httpx.AsyncClient) -> None:
    """The dry-run effect describes attach vs remove, and the body matches."""
    session_id = await _confirmed_session(mcp_client, "msf-pr-effect")
    url = "https://github.com/example/repo/pull/2"
    attached = _tool_text(
        await _call(
            mcp_client,
            "session_github",
            {"action": "attach_pr", "session_id": session_id, "url": url},
        )
    )
    assert attached["dry_run"] is True
    assert attached["body"]["action"] == "attach"
    assert attached["effect"].startswith("Attaches")

    removed = _tool_text(
        await _call(
            mcp_client,
            "session_github",
            {
                "action": "attach_pr",
                "session_id": session_id,
                "url": url,
                "pr_action": "remove",
            },
        )
    )
    assert removed["dry_run"] is True
    assert removed["body"]["action"] == "remove"
    assert removed["effect"].startswith("Removes")


# ── AC-MSF-001: every tool family, and fail-closed dispatch ──────────────────


@pytest.fixture()
def all_families_app(mcp_app: FastAPI) -> FastAPI:
    """The plain MCP app with team chat and onboarding switched on."""
    from omnigent.server.feature_flags import Feature, FeatureFlags

    mcp_app.state.feature_flags = FeatureFlags(
        enabled_features=frozenset({Feature.TEAM_CHAT, Feature.AGENT_ONBOARDING})
    )
    return mcp_app


@pytest.mark.parametrize(
    ("tool", "arguments", "has_confirm"),
    [
        ("approvals_pending", {}, False),
        ("bot_push_deliveries", {}, False),
        ("bot_push_rotate_secret", {}, True),
        ("chat_list_channels", {}, False),
        ("onboarding_status", {"project_id": "proj_msf"}, False),
    ],
)
@pytest.mark.parametrize("stray", ["unknown_key", "string_confirm"])
async def test_every_tool_family_refuses_stray_args_before_any_call(
    all_families_app: FastAPI,
    mock_llm: Any,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    has_confirm: bool,
    stray: str,
) -> None:
    """ADR-0012, chat, and onboarding tools refuse stray args before any REST call.

    Parametrized so a future catalog split cannot silently drop a family
    from the central validation (review-1 minor 4). On read-only tools a
    stray confirm is an unknown argument; on write tools it is a
    non-boolean confirm — both invalid_arguments.
    """
    from tests.server.conftest import _app_client

    async with _app_client(all_families_app, mock_llm, tmp_path) as client:
        seen = _record_calls(monkeypatch)
        payload = dict(arguments)
        if stray == "unknown_key":
            payload["definitely_not_declared"] = 1
            expected = "unknown argument definitely_not_declared"
        else:
            payload["confirm"] = "true"
            expected = "confirm must be a boolean" if has_confirm else "unknown argument confirm"
        response = await _call(client, tool, payload)
        result = response.json()["result"]
        assert result.get("isError") is True, result
        text = str(result["content"][0]["text"])
        assert "invalid_arguments" in text or "invalid arguments" in text, text
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            error = structured.get("error", structured)
            assert error.get("code") == "invalid_arguments", structured
        assert expected in text
        assert seen == []


async def test_dispatchable_but_undeclared_tool_fails_closed(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler patched in without a declared schema is refused, not skipped.

    validate_tool_arguments must fail closed for any name _call_tool can
    dispatch (review-1 minor 3); truly unknown names are -32602.
    """
    from omnigent.server import mcp_extensions

    calls: list[str] = []

    async def undeclared(api: Any, args: dict[str, Any]) -> Any:
        calls.append("ran")
        return {"ran": True}

    monkeypatch.setitem(mcp_extensions._HANDLERS, "x_undeclared", undeclared)
    code, text = _error(await _call(mcp_client, "x_undeclared", {"anything": 1}))
    assert code == "invalid_arguments"
    assert "declares no argument schema" in text
    assert calls == []

    # A name no registry dispatches keeps its own error.
    _assert_unknown_tool(await _call(mcp_client, "x_not_registered", {}), "x_not_registered")
