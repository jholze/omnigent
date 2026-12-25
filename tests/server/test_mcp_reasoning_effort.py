"""``reasoning_effort`` on the MCP session tools, and the terminal-menu guard."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

import omnigent.server.mcp_endpoint as mcp_endpoint
from tests.server.chat_testkit import (
    JENS,
    chat_client,
    create_account,
    tool_payload,
    tool_result,
    tools_call,
)
from tests.server.helpers import create_test_agent

_ = chat_client


async def _call(client: httpx.AsyncClient, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return tool_payload(await tools_call(client, name, args, user=JENS))


async def _claude_native_agent(client: httpx.AsyncClient) -> str:
    agent = await create_test_agent(
        client,
        name="native-agent",
        user=JENS,
        executor={"type": "omnigent", "config": {"harness": "claude-native"}},
    )
    return agent["id"]


async def _create(client: httpx.AsyncClient, **extra: Any) -> str:
    agent_id = await _claude_native_agent(client)
    created = await _call(
        client, "create_session", {"agent_id": agent_id, "confirm": True, **extra}
    )
    return created["session"]["id"]


async def _stored(client: httpx.AsyncClient, session_id: str) -> tuple[Any, Any]:
    """The effort as get_session and as list_sessions report it."""
    single = await _call(client, "get_session", {"session_id": session_id})
    rows = (await _call(client, "list_sessions", {}))["data"]
    row = next(row for row in rows if row["id"] == session_id)
    return single.get("reasoning_effort"), row.get("reasoning_effort")


# --- reasoning_effort ---


async def test_create_session_forwards_a_given_effort_only(chat_client: httpx.AsyncClient) -> None:
    agent_id = await _claude_native_agent(chat_client)
    for extra, sent in (
        ({"reasoning_effort": "high"}, {"reasoning_effort": "high"}),
        ({"reasoning_effort": "  "}, {}),
        ({"reasoning_effort": None}, {}),
        ({}, {}),
    ):
        preview = await _call(chat_client, "create_session", {"agent_id": agent_id, **extra})
        assert preview["body"] == {"agent_id": agent_id, **sent}

    assert await _stored(chat_client, await _create(chat_client, reasoning_effort="high")) == (
        "high",
        "high",
    )
    assert await _stored(chat_client, await _create(chat_client)) == (None, None)


@pytest.mark.parametrize("value", ["extreme", 3])
async def test_create_session_refuses_a_bad_effort(
    chat_client: httpx.AsyncClient, value: Any
) -> None:
    args = {
        "agent_id": await _claude_native_agent(chat_client),
        "reasoning_effort": value,
        "confirm": True,
    }
    result = tool_result(await tools_call(chat_client, "create_session", args, user=JENS))
    assert result["isError"] is True
    assert "reasoning_effort" in result["content"][0]["text"]


@pytest.mark.parametrize("tool", ["manage_session_write", "manage_session"])
@pytest.mark.parametrize("clear", ["default", "reset", "off", "Default", ""])
async def test_update_sets_and_clears_the_effort(
    chat_client: httpx.AsyncClient, tool: str, clear: str
) -> None:
    session_id = await _create(chat_client, reasoning_effort="low")
    update = {"action": "update", "session_id": session_id}

    preview = await _call(chat_client, tool, {**update, "reasoning_effort": "max"})
    assert preview["body"] == {"reasoning_effort": "max"}
    assert await _stored(chat_client, session_id) == ("low", "low")

    await _call(chat_client, tool, {**update, "reasoning_effort": "max", "confirm": True})
    assert await _stored(chat_client, session_id) == ("max", "max")
    await _call(chat_client, tool, {**update, "title": "renamed", "confirm": True})
    assert await _stored(chat_client, session_id) == ("max", "max")
    await _call(chat_client, tool, {**update, "reasoning_effort": clear, "confirm": True})
    assert await _stored(chat_client, session_id) == (None, None)


# --- terminal menu commands ---


@pytest.fixture()
def posted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record message posts instead of sending them; every other route stays real."""
    texts: list[str] = []
    real = mcp_endpoint._Api.call

    async def call(self: Any, method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        if method == "POST" and path.endswith("/events"):
            texts.append(args[0]["data"]["content"][0]["text"])
            return {"queued": True}
        return await real(self, method, path, *args, **kwargs)

    monkeypatch.setattr(mcp_endpoint._Api, "call", call)
    return texts


@pytest.mark.parametrize("command", ["skills", "plugins", "config", "mcp", "model"])
async def test_a_terminal_menu_command_is_refused_before_it_is_queued(
    chat_client: httpx.AsyncClient, posted: list[str], command: str
) -> None:
    session_id = await _create(chat_client)
    for text in (f"/{command}", f"  /{command}\n", f"/{command} some argument"):
        for extra in ({}, {"confirm": True}, {"confirm": True, "wait": True}):
            args = {"session_id": session_id, "text": text, **extra}
            result = tool_result(await tools_call(chat_client, "send_message", args, user=JENS))
            assert result["isError"] is True, text
            error = result["structuredContent"]
            assert error["code"] == "interactive_command"
            assert error["retryable"] is False
            assert f"/{command} " in error["message"]
            assert error["hint"] and error["hint"] in result["content"][0]["text"]
    assert posted == []


@pytest.mark.parametrize(
    "text",
    [
        "/code-review",
        "/review",
        "/security-review",
        "/effort high",
        "/compact",
        "/clear",
        "/simplify",
        "/init",
        "/my-skill now",
        "/configure",
        "/model-check",
        "/mcp:tool",
        "see /config",
        "plain text",
    ],
)
async def test_other_messages_pass_through_unchanged(
    chat_client: httpx.AsyncClient, posted: list[str], text: str
) -> None:
    session_id = await _create(chat_client)
    args = {"session_id": session_id, "text": text, "confirm": True}
    assert await _call(chat_client, "send_message", args) == {"queued": True}
    assert posted == [text]


async def test_other_harnesses_get_the_command(
    chat_client: httpx.AsyncClient, posted: list[str]
) -> None:
    agent = await create_test_agent(chat_client, name="plain-agent", user=JENS)
    args = {"session_id": agent["_session_id"], "text": "/config", "confirm": True}
    assert await _call(chat_client, "send_message", args) == {"queued": True}
    assert posted == ["/config"]


async def test_a_foreign_session_stays_unknown(chat_client: httpx.AsyncClient) -> None:
    """The guard reads the session as the caller, so it reveals no foreign harness."""
    session_id = await _create(chat_client)
    token = (await create_account(chat_client, "anna@example.com", "bot-a")).json()["token"]
    answers = [
        tool_result(
            await tools_call(
                chat_client,
                "send_message",
                {"session_id": target, "text": "/config", "confirm": True},
                token=token,
            )
        )
        for target in (session_id, "f" * 32)
    ]
    assert all(answer["isError"] for answer in answers)
    assert "interactive_command" not in json.dumps(answers)


@pytest.mark.parametrize(
    ("session", "expected"),
    [
        ({"harness": "claude-native"}, "claude-native"),
        (
            {"harness": "auto", "labels": {"omnigent.wrapper": "claude-code-native-ui"}},
            "claude-native",
        ),
        (
            {"harness": "claude-sdk", "labels": {"omnigent.wrapper": "claude-code-native-ui"}},
            "claude-sdk",
        ),
        ({"harness": None, "labels": None}, None),
    ],
)
def test_session_harness_falls_back_to_the_wrapper_label(
    session: dict[str, Any], expected: str | None
) -> None:
    assert mcp_endpoint._session_harness(session) == expected
