"""``idempotency_key`` and the payload-hash window of the ``/mcp`` write tools."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator

import omnigent.server.mcp_endpoint as mcp_endpoint
from omnigent.server.mcp_idempotency import (
    IDEMPOTENT_TOOLS,
    IdempotencyStore,
    IdempotencyStores,
    KeyConflict,
    StillRunning,
    implicit_dedupe_seconds,
    payload_hash,
)
from omnigent.server.mcp_output_schemas import OUTPUT_SCHEMAS
from omnigent.server.routes.sessions import routes_events
from tests._helpers.polling import poll_until_async
from tests.server.chat_testkit import (
    JENS,
    chat_client,
    create_account,
    result_json,
    tool_result,
    tools_call,
)
from tests.server.helpers import create_test_agent
from tests.server.test_mcp_automations import _create_args, _env, agent_id
from tests.server.test_mcp_automations import client as automation_client
from tests.server.test_mcp_endpoint import (
    _bind_scripted,
    _confirmed_session,
    _unbind_scripted,
    mcp_app,
    mcp_client,
)

_ = (_env, agent_id, automation_client, chat_client, mcp_app, mcp_client)
_WINDOW = "OMNIGENT_MCP_IMPLICIT_DEDUPE_SECONDS"
_KEY = "pr-256-review-1"
_CREATE = {"agent_name": "x", "title": "one"}
_SEND = {"session_id": "s1", "text": "hi"}


# --- store ---


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _finish(store: IdempotencyStore, key: str, result: Any, payload: str = "p") -> None:
    with store.claim((key,), payload, ttl=10) as claim:
        claim.keep(result)


async def _stored(store: IdempotencyStore, key: str, payload: str = "p") -> str | None:
    return await store.replay((key,), payload, wait_seconds=0)


async def test_a_result_is_replayed_until_its_time_is_up() -> None:
    clock = _Clock()
    store = IdempotencyStore(clock=clock)
    _finish(store, "a", {"id": 1})
    clock.now = 9.9
    assert await _stored(store, "a") == '{"id": 1}'
    with pytest.raises(KeyConflict):
        await _stored(store, "a", "other")
    clock.now = 10.0
    assert await _stored(store, "a", "other") is None


async def test_a_full_store_drops_expired_then_least_recently_used_results() -> None:
    clock = _Clock()
    store = IdempotencyStore(max_results=2, clock=clock)
    _finish(store, "old", 1)
    clock.now = 5.0
    _finish(store, "a", 1)
    clock.now = 11.0
    _finish(store, "b", 1)
    assert await _stored(store, "a") == "1"
    _finish(store, "c", 1)
    assert [await _stored(store, key) for key in ("a", "b", "c")] == ["1", None, "1"]


async def test_a_running_call_is_never_dropped_and_a_kept_result_survives_an_error() -> None:
    store = IdempotencyStore(max_results=1)
    with pytest.raises(RuntimeError), store.claim(("run",), "p", ttl=10) as claim:
        _finish(store, "a", 1)
        _finish(store, "b", 1)
        with pytest.raises(StillRunning):
            await _stored(store, "run")
        with pytest.raises(KeyConflict):
            await _stored(store, "run", "other")
        claim.keep("delivered")
        raise RuntimeError
    assert await _stored(store, "run") == '"delivered"'


def test_the_payload_hash_covers_everything_but_confirm_and_the_key() -> None:
    first = payload_hash({"text": "hi", "session_id": "s1", "confirm": True})
    assert first == payload_hash({"session_id": "s1", "text": "hi", "idempotency_key": "k"})
    assert first != payload_hash({"session_id": "s1", "text": "hi "})
    assert first != payload_hash({"session_id": "s1", "text": "hi", "wait": True})


def test_the_window_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_WINDOW, raising=False)
    assert implicit_dedupe_seconds() == 60
    for raw, expected in (("5", 5), ("0", 0), ("-1", 60), ("x", 60), ("", 60)):
        monkeypatch.setenv(_WINDOW, raw)
        assert implicit_dedupe_seconds() == expected


# --- which calls run ---


class _Backend:
    """Stands in for the tool handlers and numbers each call that reaches one."""

    def __init__(self) -> None:
        self.calls = 0
        self.outcomes: list[Any] = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def __call__(self, request: Any, auth: Any, name: str, args: dict[str, Any]) -> Any:
        self.calls += 1
        call = self.calls
        await self.gate.wait()
        outcome = self.outcomes.pop(0) if self.outcomes else {"call": call}
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def until_called(self, count: int) -> None:
        await poll_until_async(lambda: self.calls >= count, timeout_s=20)


@pytest.fixture()
def backend(monkeypatch: pytest.MonkeyPatch) -> _Backend:
    stub = _Backend()
    monkeypatch.setattr(mcp_endpoint, "_call_tool", stub)
    monkeypatch.delenv(_WINDOW, raising=False)
    return stub


async def _call(
    client: httpx.AsyncClient,
    name: str,
    args: dict[str, Any],
    *,
    token: str | None = None,
    protocol: str | None = "2025-11-25",
) -> dict[str, Any]:
    user = None if token else JENS
    arguments = {"confirm": True, **args}
    return tool_result(
        await tools_call(client, name, arguments, token=token, user=user, protocol=protocol)
    )


def _error(result: dict[str, Any]) -> dict[str, Any]:
    assert result["isError"] is True, result
    return result["structuredContent"]


@pytest.mark.parametrize("tool", sorted(IDEMPOTENT_TOOLS))
async def test_the_same_key_runs_once_and_another_payload_conflicts(
    chat_client: httpx.AsyncClient, backend: _Backend, tool: str
) -> None:
    args = {
        "create_session": _CREATE,
        "send_message": _SEND,
        "automation_create": {"name": "a", "prompt": "p", "rrule": "r"},
        "automation_run_now": {"automation_id": "t1"},
    }[tool]
    first = await _call(chat_client, tool, {**args, "idempotency_key": _KEY})
    assert result_json(first) == {"call": 1}
    again = await _call(chat_client, tool, {**args, "idempotency_key": _KEY})
    assert again["structuredContent"] == result_json(again)
    assert result_json(again) == {
        "idempotent_replay": True,
        "dedupe_mode": "idempotency_key",
        "call": 1,
    }

    changed = {**args, next(iter(args)): "other", "idempotency_key": _KEY}
    error = _error(await _call(chat_client, tool, changed))
    assert (error["code"], error["retryable"]) == ("idempotency_conflict", False)
    assert "new idempotency_key" in error["hint"]
    Draft202012Validator(OUTPUT_SCHEMAS[tool]).validate(error)
    old = await _call(chat_client, tool, changed, protocol="2025-03-26")
    assert old["isError"] is True and error["hint"] in old["content"][0]["text"]

    assert backend.calls == 1
    await _call(chat_client, tool, {**args, "idempotency_key": f"{_KEY}-b"})
    assert backend.calls == 2


async def test_without_a_key_only_create_and_send_are_deduplicated(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    for tool, args, field in (
        ("create_session", _CREATE, "title"),
        ("send_message", _SEND, "text"),
    ):
        before = backend.calls
        assert "idempotent_replay" not in result_json(await _call(chat_client, tool, args))
        replay = result_json(await _call(chat_client, tool, {**args, "idempotency_key": " "}))
        assert (replay["idempotent_replay"], replay["dedupe_mode"]) == (True, "payload_hash")
        assert "new idempotency_key" in replay["hint"]
        assert backend.calls == before + 1
        await _call(chat_client, tool, {**args, field: "different"})
        await _call(chat_client, tool, {**args, "idempotency_key": _KEY})
        assert backend.calls == before + 3
        monkeypatch.setenv(_WINDOW, "0")
        await _call(chat_client, tool, args)
        assert backend.calls == before + 4
        monkeypatch.delenv(_WINDOW)

    before = backend.calls
    for _attempt in range(2):
        await _call(chat_client, "automation_run_now", {"automation_id": "t1"})
        await _call(chat_client, "interrupt_turn", {"session_id": "s1"})
    assert backend.calls == before + 4


async def test_a_dry_run_neither_fills_nor_reads_the_cache(
    chat_client: httpx.AsyncClient, backend: _Backend
) -> None:
    for args in (_CREATE, {**_CREATE, "idempotency_key": _KEY}):
        before = backend.calls
        for confirm in (False, False, True, False):
            result = await _call(chat_client, "create_session", {**args, "confirm": confirm})
            assert "idempotent_replay" not in result_json(result)
        assert backend.calls == before + 4


async def test_failed_calls_are_not_kept(
    chat_client: httpx.AsyncClient, backend: _Backend
) -> None:
    backend.outcomes = [
        mcp_endpoint.ToolFailure("host is offline"),
        {"reply": "partial", "status": "failed", "_mcp_is_error": True},
    ]
    keyed = {**_SEND, "idempotency_key": _KEY}
    assert (await _call(chat_client, "send_message", keyed))["isError"] is True
    # The key is free again, so the corrected call may differ from the failed one.
    corrected = {**keyed, "text": "fixed"}
    assert (await _call(chat_client, "send_message", corrected))["isError"] is True
    assert result_json(await _call(chat_client, "send_message", corrected)) == {"call": 3}


@pytest.mark.parametrize("key", ["k" * 129, "caf\u00e9", "a\nb", 7])
async def test_a_bad_key_is_refused_before_the_tool_runs(
    chat_client: httpx.AsyncClient, backend: _Backend, key: Any
) -> None:
    for confirm in (True, False):
        args = {**_CREATE, "idempotency_key": key, "confirm": confirm}
        error = _error(await _call(chat_client, "create_session", args))
        assert error["code"] == "invalid_arguments"
        assert "idempotency_key" in error["hint"]
    assert backend.calls == 0


async def test_callers_never_see_each_others_results(
    chat_client: httpx.AsyncClient, backend: _Backend
) -> None:
    tokens = []
    for handle in ("bot-a", "bot-b"):
        created = await create_account(chat_client, JENS, handle)
        tokens.append(created.json()["token"])
    for args in (_CREATE, {**_CREATE, "idempotency_key": _KEY}):
        for token in (*tokens, None):
            result = await _call(chat_client, "create_session", args, token=token)
            assert "idempotent_replay" not in result_json(result)
    assert backend.calls == 6


async def test_a_replay_uses_no_rate_limit_and_is_marked_in_the_audit(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_endpoint, "add_audit_attrs", lambda **attrs: rows.append(attrs))
    monkeypatch.setenv("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", "1")
    for _attempt in range(3):
        assert "isError" not in await _call(chat_client, "create_session", _CREATE)
    assert [row["idempotent_replay"] for row in rows] == [None, "true", "true"]
    limited = await _call(chat_client, "create_session", {**_CREATE, "title": "two"})
    assert _error(limited)["code"] == "rate_limited"


@pytest.mark.parametrize(("extra", "seconds"), [({"idempotency_key": _KEY}, 600), ({}, 60)])
async def test_how_long_a_result_is_replayed(
    chat_client: httpx.AsyncClient, backend: _Backend, extra: dict[str, Any], seconds: int
) -> None:
    clock = _Clock()
    stores = IdempotencyStores()
    stores.by_key._clock = stores.by_payload._clock = clock
    transport = chat_client._transport
    assert isinstance(transport, httpx.ASGITransport)
    transport.app.state.mcp_idempotency = stores  # type: ignore[attr-defined]
    for now, calls in ((0, 1), (seconds - 1, 1), (seconds, 2)):
        clock.now = now
        await _call(chat_client, "create_session", {**_CREATE, **extra})
        assert backend.calls == calls


async def test_workspaces_do_not_share_results(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    for workspace in (1, 2):
        monkeypatch.setattr(mcp_endpoint, "current_workspace_id", lambda value=workspace: value)
        await _call(chat_client, "create_session", _CREATE)
        assert backend.calls == workspace


async def test_an_oversized_result_is_stored_as_its_short_envelope(
    chat_client: httpx.AsyncClient, backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_MAX_RESPONSE_BYTES", "512")
    backend.outcomes = [{"reply": "x" * 5000}]
    first = result_json(await _call(chat_client, "send_message", _SEND))
    monkeypatch.delenv("OMNIGENT_MCP_MAX_RESPONSE_BYTES")
    again = result_json(await _call(chat_client, "send_message", _SEND))
    assert first["truncated"] is True
    assert again["idempotent_replay"] is True
    assert again["original_bytes"] == first["original_bytes"]
    assert backend.calls == 1


# --- calls in flight ---


@pytest.fixture()
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One entry per call that has looked for an earlier result."""
    seen: list[str] = []
    real_replay = IdempotencyStore.replay

    async def replay(self: IdempotencyStore, key: Any, payload: str, **kwargs: Any) -> Any:
        seen.append(payload)
        return await real_replay(self, key, payload, **kwargs)

    monkeypatch.setattr(IdempotencyStore, "replay", replay)
    return seen


@pytest.mark.parametrize("extra", [{}, {"idempotency_key": _KEY}])
async def test_a_repeat_waits_for_the_running_call(
    chat_client: httpx.AsyncClient,
    backend: _Backend,
    lookups: list[str],
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
) -> None:
    backend.gate.clear()
    args = {**_SEND, **extra}
    first = asyncio.create_task(_call(chat_client, "send_message", args))
    await backend.until_called(1)
    with monkeypatch.context() as patch:
        patch.setattr(mcp_endpoint, "IN_PROGRESS_WAIT_SECONDS", 0)
        error = _error(await _call(chat_client, "send_message", args))
        assert (error["code"], error["retryable"]) == ("idempotency_in_progress", True)
        assert "retry_after_seconds" in error
    repeat = asyncio.create_task(_call(chat_client, "send_message", args))
    await poll_until_async(lambda: len(lookups) == 3, timeout_s=20)
    assert not repeat.done()
    backend.gate.set()
    assert result_json(await first) == {"call": 1}
    assert result_json(await repeat)["idempotent_replay"] is True
    assert backend.calls == 1


async def test_one_waiting_repeat_runs_when_the_first_call_fails(
    chat_client: httpx.AsyncClient, backend: _Backend, lookups: list[str]
) -> None:
    backend.gate.clear()
    backend.outcomes = [mcp_endpoint.ToolFailure("runner is gone")]
    keyed = {**_SEND, "idempotency_key": _KEY}
    first = asyncio.create_task(_call(chat_client, "send_message", keyed))
    await backend.until_called(1)
    repeats = [asyncio.create_task(_call(chat_client, "send_message", keyed)) for _ in range(3)]
    await poll_until_async(lambda: len(lookups) == 4, timeout_s=20)
    backend.gate.set()
    assert (await first)["isError"] is True
    results = [result_json(result) for result in await asyncio.gather(*repeats)]
    assert [result["call"] for result in results] == [2, 2, 2]
    assert sum("idempotent_replay" in result for result in results) == 2
    assert backend.calls == 2


# --- through the real routes ---


@pytest.mark.parametrize(
    ("extra", "mode"),
    [({"idempotency_key": "wave1-261-coding"}, "idempotency_key"), ({}, "payload_hash")],
)
async def test_a_repeated_create_makes_one_session(
    mcp_client: httpx.AsyncClient, extra: dict[str, Any], mode: str
) -> None:
    await create_test_agent(mcp_client, name="once-agent")
    args = {"agent_name": "once-agent", "title": "once", "confirm": True, **extra}
    first, again = [
        result_json(tool_result(await tools_call(mcp_client, "create_session", args)))
        for _attempt in range(2)
    ]
    assert again["session"] == first["session"]
    assert (again["idempotent_replay"], again["dedupe_mode"]) == (True, mode)
    Draft202012Validator(OUTPUT_SCHEMAS["create_session"]).validate(again)
    listed = (await mcp_client.get("/v1/sessions")).json()["data"]
    assert [row["id"] for row in listed if row.get("title") == "once"] == [first["session"]["id"]]


async def test_a_retry_after_a_lost_connection_does_not_send_the_prompt_again(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The message is delivered, then the waiting client goes away before the turn ends."""
    session_id = await _confirmed_session(mcp_client, "retry-agent")
    sessions_module, original, runner = await _bind_scripted(session_id, "timeout")
    real_wait: Callable[..., Any] = mcp_endpoint._wait_for_client

    async def gone_after_delivery(request: Any, waiter: Any, timeout: float) -> Any:
        if getattr(request.state, "mcp_delivered", None) is not None:
            raise mcp_endpoint.ToolFailure("client disconnected")
        return await real_wait(request, waiter, timeout)

    monkeypatch.setattr(mcp_endpoint, "_wait_for_client", gone_after_delivery)
    args = {"session_id": session_id, "text": "only once", "wait": True, "confirm": True}
    try:
        lost = tool_result(await tools_call(mcp_client, "send_message", args))
        assert lost["isError"] is True
        retry = result_json(tool_result(await tools_call(mcp_client, "send_message", args)))
        assert retry["idempotent_replay"] is True
        assert retry["end_reason"] == "client_disconnected"
        assert retry["next"] == "poll get_session_items"
        Draft202012Validator(OUTPUT_SCHEMAS["send_message"]).validate(retry)
        items = await mcp_client.get(f"/v1/sessions/{session_id}/items?limit=30&order=asc")
        assert items.text.count("only once") == 1
    finally:
        await _unbind_scripted(sessions_module, original, runner)


@pytest.mark.parametrize("extra", [{}, {"idempotency_key": _KEY}])
@pytest.mark.parametrize("mode", ["send", "wait", "lost connection"])
async def test_a_message_the_policy_refused_is_checked_again(
    mcp_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    extra: dict[str, Any],
) -> None:
    session_id = await _confirmed_session(mcp_client, "denied-agent")
    checks: list[str] = []
    real_wait: Callable[..., Any] = mcp_endpoint._wait_for_client

    async def deny(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        checks.append("denied")
        return {"reason": "over budget"}

    async def gone_after_the_answer(request: Any, waiter: Any, timeout: float) -> Any:
        if mode == "lost connection" and getattr(request.state, "stream_open", False):
            raise mcp_endpoint.ToolFailure("client disconnected")
        request.state.stream_open = True
        return await real_wait(request, waiter, timeout)

    monkeypatch.setattr(routes_events, "_evaluate_input_policy", deny)
    monkeypatch.setattr(mcp_endpoint, "_wait_for_client", gone_after_the_answer)
    args = {"session_id": session_id, "text": "hi", "wait": mode != "send", **extra}
    for attempt in (1, 2):
        result = await _call(mcp_client, "send_message", {**args, "timeout_seconds": 5})
        assert "idempotent_replay" not in result["content"][0]["text"]
        assert len(checks) == attempt


async def test_a_repeated_key_makes_one_automation_and_one_run(
    automation_client: httpx.AsyncClient, agent_id: str
) -> None:
    async def twice(name: str, args: dict[str, Any]) -> dict[str, Any]:
        keyed = {**args, "idempotency_key": _KEY}
        first = result_json(await _call(automation_client, name, keyed))
        again = result_json(await _call(automation_client, name, keyed))
        assert again == {
            **first,
            "idempotent_replay": True,
            "dedupe_mode": "idempotency_key",
        }
        return first

    task = await twice("automation_create", _create_args(agent_id))
    listed = result_json(
        tool_result(await tools_call(automation_client, "automation_list", {}, user=JENS))
    )
    assert [row["id"] for row in listed["automations"]] == [task["id"]]
    run = await twice("automation_run_now", {"automation_id": task["id"]})
    runs = await tools_call(
        automation_client, "automation_runs_list", {"automation_id": task["id"]}, user=JENS
    )
    assert [row["id"] for row in result_json(tool_result(runs))["runs"]] == [run["run_id"]]
