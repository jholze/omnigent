"""Per-tool windows and the waiting-send cap of ``/mcp``, isolated per caller."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

import omnigent.server.chat_rate_limit as limits
import omnigent.server.mcp_endpoint as mcp_endpoint
from omnigent.db.db_models import SqlProject
from omnigent.db.utils import get_or_create_engine
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.chat_testkit import (
    JENS,
    chat_client,
    create_account,
    headers_for,
    tool_result,
    tools_call,
)

_ = chat_client
_PROJECT_A = "a" * 32
_PROJECT_B = "b" * 32


class _Backend:
    """Stands in for the tool handlers; ``send_message`` waits block until released."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.waiting = 0
        self.release = asyncio.Event()

    async def __call__(self, request: Any, auth: Any, name: str, args: dict[str, Any]) -> Any:
        self.calls.append(name)
        if args.get("wait") is True and args.get("confirm") is True:
            self.waiting += 1
            try:
                await self.release.wait()
            finally:
                self.waiting -= 1
        return {"ok": True}

    async def until_waiting(self, count: int) -> None:
        async with asyncio.timeout(20):
            while self.waiting != count:
                await asyncio.sleep(0.01)


@pytest.fixture()
def backend(monkeypatch: pytest.MonkeyPatch) -> _Backend:
    """Identical calls all reach the limits: the dedupe window is off."""
    stub = _Backend()
    monkeypatch.setenv("OMNIGENT_MCP_IMPLICIT_DEDUPE_SECONDS", "0")
    monkeypatch.setattr(mcp_endpoint, "_call_tool", stub)
    return stub


async def _bot(client: httpx.AsyncClient, handle: str) -> str:
    created = await create_account(client, JENS, handle)
    assert created.status_code == 201, created.text
    return created.json()["token"]


def _session(db_uri: str, project_id: str | None = None, parent: str | None = None) -> str:
    with Session(get_or_create_engine(db_uri)) as session:
        if project_id and session.get(SqlProject, (0, project_id)) is None:
            session.add(SqlProject(id=project_id, name=project_id, user_id=JENS, created_at=1))
            session.commit()
    store = SqlAlchemyConversationStore(db_uri)
    kind = "sub_agent" if parent else "default"
    return store.create_conversation(
        kind=kind, title=parent, project_id=project_id, parent_conversation_id=parent
    ).id


async def _call(
    client: httpx.AsyncClient, name: str, args: dict[str, Any], token: str | None = None
) -> dict[str, Any]:
    user = None if token else JENS
    response = await tools_call(client, name, {"confirm": True, **args}, token=token, user=user)
    assert response.status_code == 200, response.text
    return tool_result(response)


def _refused(result: dict[str, Any]) -> bool:
    if not result.get("isError"):
        return False
    assert result["structuredContent"]["code"] == "rate_limited", result
    return True


# --- limits ---


@pytest.mark.parametrize(
    ("tool", "variable", "default"),
    [
        ("create_session", "OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", 10),
        ("send_message", "OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM", 30),
        ("automation_run_now", "OMNIGENT_MCP_LIMIT_AUTOMATION_RUN_RPM", 10),
        ("session_workspace_write", "OMNIGENT_MCP_LIMIT_SESSION_WORKSPACE_WRITE_RPM", 20),
        ("session_github_write", "OMNIGENT_MCP_LIMIT_SESSION_GITHUB_WRITE_RPM", 20),
        ("bot_push_retry", "OMNIGENT_MCP_LIMIT_BOT_PUSH_RETRY_RPM", 20),
    ],
)
def test_defaults_and_overrides(
    monkeypatch: pytest.MonkeyPatch, tool: str, variable: str, default: int
) -> None:
    monkeypatch.delenv(variable, raising=False)
    assert limits.mcp_tool_limit(tool) == default
    for raw, expected in (("3", 3), ("0", None), ("-1", default), ("x", default), ("", default)):
        monkeypatch.setenv(variable, raw)
        assert limits.mcp_tool_limit(tool) == expected


def test_window_recovers_and_forgets_idle_keys() -> None:
    window = limits._SlidingWindow()
    assert window.consume("a", limit=1, now=100.0, window=60.0) is None
    assert window.consume("a", limit=1, now=130.0, window=60.0) == 30
    assert window.consume("a", limit=1, now=160.0, window=60.0) is None
    assert window.consume("b", limit=1, now=300.0, window=60.0) is None
    assert set(window._hits) == {"b"}


@pytest.mark.parametrize(
    ("tool", "variable", "args"),
    [
        ("create_session", "CREATE_SESSION", {"agent_name": "x"}),
        ("send_message", "SEND_MESSAGE", {"session_id": "s1", "text": "hi"}),
        ("automation_run_now", "AUTOMATION_RUN", {"automation_id": "t1"}),
        (
            "session_workspace_write",
            "SESSION_WORKSPACE_WRITE",
            {"session_id": "s1", "action": "shell", "command": "true"},
        ),
        (
            "session_github_write",
            "SESSION_GITHUB_WRITE",
            {"session_id": "s1", "action": "preferences"},
        ),
        ("bot_push_retry", "BOT_PUSH_RETRY", {"account_id": "a1", "event_id": "e1"}),
    ],
)
async def test_a_refusal_is_structured_and_never_reaches_the_tool(
    chat_client: httpx.AsyncClient,
    backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    variable: str,
    args: dict[str, Any],
) -> None:
    monkeypatch.setenv(f"OMNIGENT_MCP_LIMIT_{variable}_RPM", "1")
    for _attempt in range(3):
        assert not _refused(await _call(chat_client, tool, {**args, "confirm": False}))
    assert not _refused(await _call(chat_client, tool, args))
    reached = len(backend.calls)

    response = await tools_call(chat_client, tool, {**args, "confirm": True}, user=JENS)
    result = tool_result(response)
    assert _refused(result)
    error = result["structuredContent"]
    wait = error["retry_after_seconds"]
    assert error["retryable"] is True
    assert 1 <= wait <= 60
    assert response.headers["retry-after"] == str(wait)
    for part in (tool, f"Wait {wait} seconds", "this token"):
        assert part in error["hint"]
    assert error["hint"] in result["content"][0]["text"]
    assert len(backend.calls) == reached
    assert not _refused(await _call(chat_client, tool, {**args, "confirm": False}))


async def test_zero_turns_a_limit_off_and_the_window_ends(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = {"agent_name": "x"}
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", "1")
    assert not _refused(await _call(chat_client, "create_session", args))
    assert _refused(await _call(chat_client, "create_session", args))
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", "0")
    for _attempt in range(3):
        assert not _refused(await _call(chat_client, "create_session", args))
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", "1")
    monkeypatch.setattr(limits, "_WINDOW_SECONDS", 0.0)
    assert not _refused(await _call(chat_client, "create_session", args))


async def test_an_old_alias_shares_the_limit_of_its_tool(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_SESSION_WORKSPACE_WRITE_RPM", "1")
    write = {"session_id": "s1", "action": "shell", "command": "true"}
    assert not _refused(await _call(chat_client, "session_workspace_write", write))
    assert _refused(await _call(chat_client, "session_workspace", write))
    listing = {"session_id": "s1", "action": "list"}
    assert not _refused(await _call(chat_client, "session_workspace", listing))


# --- isolation ---


async def test_one_token_never_uses_up_the_window_of_another(
    chat_client: httpx.AsyncClient,
    db_uri: str,
    backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM", "1")
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", "1")
    first, second = await _bot(chat_client, "bot-a"), await _bot(chat_client, "bot-b")
    send = {"session_id": _session(db_uri, _PROJECT_A), "text": "hi"}
    for tool, args in (("send_message", send), ("create_session", {"agent_name": "x"})):
        assert not _refused(await _call(chat_client, tool, args, first))
        assert _refused(await _call(chat_client, tool, args, first))
        assert not _refused(await _call(chat_client, tool, args, second))
        assert not _refused(await _call(chat_client, tool, args))


async def test_projects_and_sessions_of_one_token_are_separate(
    chat_client: httpx.AsyncClient,
    db_uri: str,
    backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM", "1")
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", "1")
    token = await _bot(chat_client, "bot-a")
    root = _session(db_uri, _PROJECT_A)
    child = _session(db_uri, parent=root)
    for session_id in (root, child, _session(db_uri, _PROJECT_B)):
        send = {"session_id": session_id, "text": "hi"}
        assert not _refused(await _call(chat_client, "send_message", send, token))
        assert _refused(await _call(chat_client, "send_message", send, token))

    in_a = {"agent_name": "x", "project_id": _PROJECT_A}
    assert not _refused(await _call(chat_client, "create_session", in_a, token))
    # A child session belongs to the project of its parent's root session.
    below = {"agent_name": "x", "parent_session_id": child}
    assert _refused(await _call(chat_client, "create_session", below, token))
    in_b = {"agent_name": "x", "project_id": _PROJECT_B}
    assert not _refused(await _call(chat_client, "create_session", in_b, token))


async def test_another_spelling_of_an_id_is_the_same_budget(
    chat_client: httpx.AsyncClient,
    db_uri: str,
    backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM", "1")
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", "1")

    def spellings(value: str) -> list[str]:
        return [
            value.upper(),
            f"{value[:8]}-{value[8:]}",
            f"conv_{value}",
            f"{value[:31]}-{value[31:]}",
        ]

    session_id = _session(db_uri, _PROJECT_A)
    for tool, key, value, rest in (
        ("create_session", "project_id", _PROJECT_A, {"agent_name": "x"}),
        ("send_message", "session_id", session_id, {"text": "hi"}),
        ("send_message", "session_id", "f" * 32, {"text": "hi"}),
    ):
        assert not _refused(await _call(chat_client, tool, {**rest, key: value}))
        for other in spellings(value):
            assert _refused(await _call(chat_client, tool, {**rest, key: other})), other


async def test_a_refusal_does_not_tell_whether_a_session_exists(
    chat_client: httpx.AsyncClient,
    db_uri: str,
    backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM", "1")
    token = await _bot(chat_client, "bot-a")
    messages = set()
    for session_id in (_session(db_uri, _PROJECT_A), _session(db_uri), "f" * 32):
        send = {"session_id": session_id, "text": "hi"}
        assert not _refused(await _call(chat_client, "send_message", send, token))
        refused = await _call(chat_client, "send_message", send, token)
        assert _refused(refused)
        messages.add(refused["structuredContent"]["message"])
    assert len(messages) == 1


async def test_two_connectors_of_one_person_are_separate(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", "1")

    async def create(credential: str) -> bool:
        response = await chat_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "create_session",
                    "arguments": {"agent_name": "x", "confirm": True},
                },
            },
            headers={**headers_for(JENS), "Authorization": f"Bearer {credential}"},
        )
        return _refused(tool_result(response))

    assert [await create("one"), await create("one"), await create("two")] == [False, True, False]


# --- waiting sends ---


async def test_waiting_sends_are_capped_per_token_and_project(
    chat_client: httpx.AsyncClient,
    db_uri: str,
    backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_MAX_CONCURRENT_WAITS", "2")
    first, second = await _bot(chat_client, "bot-a"), await _bot(chat_client, "bot-b")
    in_a = [_session(db_uri, _PROJECT_A) for _index in range(3)]
    in_b = _session(db_uri, _PROJECT_B)

    def send(session_id: str, token: str, wait: bool = True) -> Any:
        args = {"session_id": session_id, "text": "hi", "wait": wait}
        return _call(chat_client, "send_message", args, token)

    held = [asyncio.create_task(send(session_id, first)) for session_id in in_a[:2]]
    try:
        await backend.until_waiting(2)
        refused = await send(in_a[2], first)
        assert _refused(refused)
        error = refused["structuredContent"]
        assert error["retryable"] is True
        assert error["retry_after_seconds"] == limits.WAIT_SLOT_RETRY_SECONDS
        assert "send_message" in error["hint"] and "per project" in error["hint"]
        assert not _refused(await send(in_a[2], first, wait=False))

        # Another project and another token keep their own slots.
        held.append(asyncio.create_task(send(in_b, first)))
        held.append(asyncio.create_task(send(in_a[0], second)))
        await backend.until_waiting(4)
        backend.release.set()
        assert not any(_refused(result) for result in await asyncio.gather(*held))
        assert not _refused(await send(in_a[2], first))
    finally:
        for task in held:
            task.cancel()
        await asyncio.gather(*held, return_exceptions=True)
    assert limits._wait_slots._active == {}


async def test_a_cancelled_or_failed_wait_gives_its_slot_back(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = {"session_id": "s1", "text": "hi", "wait": True}
    task = asyncio.create_task(_call(chat_client, "send_message", args))
    await backend.until_waiting(1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert limits._wait_slots._active == {}

    async def fail(*_args: Any) -> Any:
        assert limits._wait_slots._active
        raise mcp_endpoint.ToolFailure("runner is gone")

    monkeypatch.setattr(mcp_endpoint, "_call_tool", fail)
    result = await _call(chat_client, "send_message", args)
    assert result["isError"] is True
    assert limits._wait_slots._active == {}

    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM", "1")
    assert _refused(await _call(chat_client, "send_message", args))
    assert limits._wait_slots._active == {}


# --- error shape and audit ---


async def test_a_backend_429_carries_the_same_guidance(
    chat_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_args: Any) -> Any:
        raise mcp_endpoint.ToolFailure("slow down", code="rate_limited", retry_after_seconds=7)

    monkeypatch.setattr(mcp_endpoint, "_call_tool", fail)
    result = await _call(chat_client, "interrupt_turn", {"session_id": "s1"})
    error = result["structuredContent"]
    assert error["retryable"] is True
    assert error["retry_after_seconds"] == 7
    assert "Wait 7 seconds" in error["hint"]


async def test_the_audit_names_the_refusal_and_no_content(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_endpoint, "add_audit_attrs", lambda **attrs: rows.append(attrs))
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM", "1")
    token = await _bot(chat_client, "bot-a")
    args = {"session_id": "s1", "text": "MARKER-7f3a"}
    await _call(chat_client, "send_message", args, token)
    assert _refused(await _call(chat_client, "send_message", args, token))
    row = rows[-1]
    assert (row["tool"], row["outcome"], row["error_code"], row["confirm"]) == (
        "send_message",
        "error",
        "rate_limited",
        "true",
    )
    assert "MARKER-7f3a" not in str(rows) and token not in str(rows)
