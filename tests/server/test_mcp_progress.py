"""``notifications/progress`` over SSE while ``send_message`` waits for its turn."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from starlette.requests import Request

import omnigent.server.mcp_endpoint as mcp_endpoint
import omnigent.server.mcp_progress as mcp_progress
from omnigent.runtime import session_stream
from omnigent.server.mcp_progress import (
    TurnProgress,
    accepts_event_stream,
    requested_progress_token,
    respond_with_progress,
)
from tests._helpers.polling import poll_until_async
from tests.server.chat_testkit import result_json
from tests.server.test_mcp_endpoint import (
    _bind_scripted,
    _confirmed_session,
    _rpc_body,
    _unbind_scripted,
    mcp_app,
    mcp_client,
)

_ = (mcp_app, mcp_client)
_SSE = {"accept": "application/json, text/event-stream"}
_SECRET = "sk-secret-value"


def _request(*accept: str) -> Request:
    headers = [(b"accept", value.encode()) for value in accept]
    return Request({"type": "http", "headers": headers})


def _call(token: Any = "tok", **arguments: Any) -> dict[str, Any]:
    params: dict[str, Any] = {"name": "send_message", "arguments": {"wait": True, **arguments}}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return params


def _events(text: str) -> list[dict[str, Any]]:
    frames = [frame for frame in text.split("\n\n") if frame]
    assert all(frame.startswith("event: message\ndata: ") for frame in frames), text
    return [json.loads(frame.partition("data: ")[2]) for frame in frames]


def _progress(events: list[dict[str, Any]], token: Any = "tok") -> list[str]:
    """The messages of all events but the last, whose fields have to follow the protocol."""
    notes = events[:-1]
    assert all(note["method"] == "notifications/progress" for note in notes)
    assert all("id" not in note for note in notes)
    assert [note["params"]["progressToken"] for note in notes] == [token] * len(notes)
    counters = [note["params"]["progress"] for note in notes]
    assert counters == sorted(set(counters))
    return [note["params"]["message"].partition(" (")[0] for note in notes]


# --- opt-in ---


@pytest.mark.parametrize(
    ("accept", "expected"),
    [
        (["application/json, text/event-stream"], True),
        (["application/json", "Text/Event-Stream; q=0.5"], True),
        (["application/json"], False),
        (["*/*"], False),
        (["text/event-stream;q=0"], False),
        (["text/event-stream; q=0.0, application/json"], False),
        ([], False),
    ],
)
def test_only_an_explicit_event_stream_is_accepted(accept: list[str], expected: bool) -> None:
    assert accepts_event_stream(_request(*accept)) is expected


@pytest.mark.parametrize("token", ["tok", "", 0, 7])
def test_a_string_or_integer_token_opts_in(token: Any) -> None:
    asked = requested_progress_token(_request("text/event-stream"), "tools/call", _call(token))
    assert asked == token


@pytest.mark.parametrize("token", [None, True, 1.5, ["tok"], {"a": 1}])
def test_a_missing_or_invalid_token_does_not_opt_in(token: Any) -> None:
    request = _request("text/event-stream")
    assert requested_progress_token(request, "tools/call", _call(token)) is None


def test_only_a_waiting_send_message_opts_in() -> None:
    request = _request("text/event-stream")
    for params in (_call(wait=False), _call(wait="true"), _call() | {"name": "get_session"}):
        assert requested_progress_token(request, "tools/call", params) is None
    for params in (_call() | {"_meta": []}, _call() | {"arguments": None}):
        assert requested_progress_token(request, "tools/call", params) is None
    assert requested_progress_token(request, "tools/list", _call()) is None


# --- messages ---


def _observe(progress: TurnProgress, event: dict[str, Any], **state: Any) -> None:
    progress.observe(
        event, **({"started": True, "status": "running", "needs_input": False} | state)
    )


def _item(kind: str, call_id: str | None = None, **fields: Any) -> dict[str, Any]:
    item = {"type": kind, "call_id": call_id, **fields}
    return {"type": "response.output_item.done", "item": item}


async def _drain(progress: TurnProgress) -> list[str]:
    done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    done.set_result(None)
    messages = []
    while (message := await progress.next_message(done)) is not None:
        messages.append(message)
    return messages


async def test_a_republished_tool_call_counts_once() -> None:
    progress = TurnProgress()
    _observe(progress, _item("function_call", "a", id="fc_1", status="in_progress"))
    _observe(progress, _item("function_call", "b", id="fc_2"))
    _observe(progress, _item("function_call", "a", id="fc_3", status="completed"))
    _observe(progress, _item("function_call_output", "b", id="fco_1"))
    _observe(progress, _item("function_call_output", "a", id="fco_2"))
    _observe(progress, _item("message", id="m1"))
    _observe(progress, {"type": "response.output_text.delta", "delta": "x"}, status="idle")
    assert await _drain(progress) == [
        "tool call 1 started (0s elapsed, 1 item)",
        "turn running (0s elapsed, 1 item)",
        "tool call 2 started (0s elapsed, 2 items)",
        "tool call 2 finished (0s elapsed, 3 items)",
        "tool call 1 finished (0s elapsed, 4 items)",
        "turn finished (0s elapsed, 5 items)",
    ]


async def test_a_call_that_started_before_the_wait_has_no_number() -> None:
    progress = TurnProgress()
    _observe(progress, _item("function_call_output", "early"), started=False, status=None)
    assert await _drain(progress) == ["tool call finished (0s elapsed, 1 item)"]


async def test_messages_never_repeat_text_from_an_event() -> None:
    progress = TurnProgress()
    _observe(progress, {"type": _SECRET}, status=_SECRET)
    for kind in ("function_call", "function_call_output", "message", _SECRET):
        fields = {"name": _SECRET, "arguments": _SECRET, "output": _SECRET, "content": _SECRET}
        _observe(progress, _item(kind, _SECRET, id=_SECRET, **fields))
    _observe(progress, {"type": "response.failed", "error": _SECRET}, status="failed")
    _observe(progress, {"params": {"message": _SECRET}}, needs_input=True)
    messages = await _drain(progress)
    assert _SECRET not in " ".join(messages)
    assert messages[-1].startswith("awaiting approval (")


async def test_delivery_is_not_reported_after_the_turn_started() -> None:
    progress = TurnProgress()
    _observe(progress, {"type": "session.status"})
    progress.delivered()
    assert await _drain(progress) == ["turn running (0s elapsed, 0 items)"]


async def test_a_quiet_turn_sends_heartbeats(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mcp_progress.HEARTBEAT_SECONDS == 15
    monkeypatch.setattr(mcp_progress, "HEARTBEAT_SECONDS", 0.01)
    progress = TurnProgress()
    pending: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    _observe(progress, {"type": "session.status"})
    beats = [await progress.next_message(pending) for _ in range(3)]
    assert beats == ["turn running (0s elapsed, 0 items)"] * 3


async def test_a_slow_reader_keeps_only_the_newest_messages() -> None:
    progress = TurnProgress()
    for number in range(500):
        _observe(progress, _item("function_call", f"c{number}"))
    messages = await _drain(progress)
    assert len(messages) == 100
    assert messages[-1] == "tool call 500 started (0s elapsed, 500 items)"


# --- response ---


async def _stream_text(response: Response) -> str:
    return "".join([str(chunk) async for chunk in response.body_iterator])  # type: ignore[attr-defined]


async def test_a_call_refused_before_any_progress_keeps_its_retry_header() -> None:
    body = {"jsonrpc": "2.0", "id": 1, "result": {"text": "a\u2028b\u0085"}}

    async def refused() -> Response:
        return JSONResponse(body, headers={"Retry-After": "42"})

    response = await respond_with_progress(TurnProgress(), "tok", 1, refused())
    assert response.headers["retry-after"] == "42"
    text = await _stream_text(response)
    assert text.isascii()
    assert _events(text) == [body]


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_a_crash_raises_before_the_stream_and_is_an_event_inside_it(
    failure: type[BaseException], caplog: pytest.LogCaptureFixture
) -> None:
    progress = TurnProgress()

    async def crash() -> Response:
        raise failure(_SECRET)

    async def crash_later() -> Response:
        progress.delivered()
        await asyncio.sleep(0.01)
        raise failure(_SECRET)

    with pytest.raises(failure):
        await respond_with_progress(TurnProgress(), "tok", 1, crash())
    text = await _stream_text(await respond_with_progress(progress, "tok", 1, crash_later()))
    assert _events(text)[-1]["error"] == {"code": -32603, "message": "Internal error"}
    assert _SECRET not in text
    assert "a call failed after its progress stream started" in caplog.text


@pytest.mark.parametrize("client_left", [True, False])
async def test_a_server_stop_cancels_the_call_but_a_disconnect_does_not(client_left: bool) -> None:
    progress = TurnProgress()
    cancelled = asyncio.Event()
    listening = asyncio.Event()

    async def hang() -> Response:
        progress.delivered()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError

    async def receive() -> dict[str, Any]:
        listening.set()
        if not client_left:
            await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(_message: Any) -> None:
        return None

    response = await respond_with_progress(progress, "tok", 1, hang())
    scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
    serving = asyncio.create_task(response(scope, receive, send))
    await asyncio.wait_for(listening.wait(), 5)
    await asyncio.sleep(0.05)
    assert not cancelled.is_set()
    serving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(serving, 5)
    assert cancelled.is_set()


async def test_a_cancelled_request_cancels_a_call_that_sent_nothing() -> None:
    cancelled = asyncio.Event()

    async def hang() -> Response:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError

    request = asyncio.create_task(respond_with_progress(TurnProgress(), "tok", 1, hang()))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert cancelled.is_set()


# --- through the server ---


def _send_body(session_id: str, token: Any = "tok", **arguments: Any) -> dict[str, Any]:
    fields = {"session_id": session_id, "text": "ping from mcp", "confirm": True, **arguments}
    return _rpc_body("tools/call", _call(token, **fields))


def _frame(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event)}\n\n"


async def test_a_turn_streams_its_progress_and_then_the_result(
    mcp_client: httpx.AsyncClient,
) -> None:
    session_id = await _confirmed_session(mcp_client, "progress-agent")
    sessions_module, original, runner = await _bind_scripted(session_id, "timeout")
    secret = {"name": _SECRET, "arguments": _SECRET, "output": _SECRET, "status": "completed"}
    try:
        call = asyncio.create_task(
            mcp_client.post("/mcp", json=_send_body(session_id, 7), headers=_SSE)
        )
        await poll_until_async(lambda: _posted(runner), timeout_s=10)
        await runner._emit(
            [
                _frame(_item("function_call", "a", id="fc_1", **secret)),
                _frame(_item("function_call_output", "a", id="fco_1", **secret)),
                _frame({"type": "response.output_text.delta", "delta": "Hi", "message_id": "m"}),
                _frame({"type": "session.status", "status": "idle"}),
            ]
        )
        response = await asyncio.wait_for(call, 10)
    finally:
        await _unbind_scripted(sessions_module, original, runner)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    events = _events(response.text)
    messages = _progress(events, 7)
    assert [message for message in messages if message != "waiting for the turn to start"] == [
        "turn running",
        "tool call 1 started",
        "tool call 1 finished",
        "turn finished",
    ]
    assert _SECRET not in json.dumps(events[:-1])
    assert events[-1]["id"] == _send_body(session_id)["id"]
    outcome = result_json(events[-1]["result"])
    assert (outcome["reply"], outcome["status"]) == ("Hi", "idle")


def _posted(runner: Any) -> bool:
    return any(body and body.get("type") == "message" for _path, body in runner.posts)


async def test_an_approval_is_announced_without_its_text(mcp_client: httpx.AsyncClient) -> None:
    session_id = await _confirmed_session(mcp_client, "progress-approval")
    sessions_module, original, runner = await _bind_scripted(session_id, "elicitation")
    try:
        response = await mcp_client.post("/mcp", json=_send_body(session_id), headers=_SSE)
    finally:
        await _unbind_scripted(sessions_module, original, runner)
    events = _events(response.text)
    assert "awaiting approval" in _progress(events)
    assert "Need a choice" not in json.dumps(events[:-1])
    assert result_json(events[-1]["result"])["needs_input"]["message"] == "Need a choice"


@pytest.mark.parametrize(
    ("headers", "token"),
    [({"accept": "application/json"}, "tok"), (_SSE, None), (_SSE, True), ({}, None)],
)
async def test_without_the_opt_in_the_response_is_one_json_object(
    mcp_client: httpx.AsyncClient, headers: dict[str, str], token: Any
) -> None:
    session_id = await _confirmed_session(mcp_client, "progress-json")
    sessions_module, original, runner = await _bind_scripted(session_id, "reply")
    try:
        body = _send_body(session_id, token)
        response = await mcp_client.post("/mcp", json=body, headers=headers)
    finally:
        await _unbind_scripted(sessions_module, original, runner)
    assert response.headers["content-type"] == "application/json"
    assert "x-accel-buffering" not in response.headers
    payload = response.json()
    assert payload.keys() == {"jsonrpc", "id", "result"}
    assert result_json(payload["result"])["reply"] == "Hello from the test agent."


async def test_a_dry_run_and_a_refused_call_stream_only_their_result(
    mcp_client: httpx.AsyncClient,
) -> None:
    session_id = await _confirmed_session(mcp_client, "progress-dry")
    for arguments, refused in (({"confirm": False}, None), ({"text": ""}, True)):
        body = _send_body(session_id, **arguments)
        response = await mcp_client.post("/mcp", json=body, headers=_SSE)
        (only,) = _events(response.text)
        assert only["result"].get("isError") is refused


async def test_the_stateless_protocol_header_is_on_the_stream(
    mcp_client: httpx.AsyncClient,
) -> None:
    headers = {**_SSE, "mcp-protocol-version": "2026-07-28"}
    body = _send_body("missing", confirm=False)
    response = await mcp_client.post("/mcp", json=body, headers=headers)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["mcp-protocol-version"] == "2026-07-28"


@contextlib.asynccontextmanager
async def _socket_client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """A client over a real socket, since the in-process transport buffers the response."""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())

    try:
        await poll_until_async(lambda: server.started, timeout_s=10)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=20) as client:
            yield client
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, 10)


async def test_a_disconnect_ends_the_wait_but_not_the_turn(
    mcp_app: FastAPI, mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _confirmed_session(mcp_client, "progress-gone")
    sessions_module, original, runner = await _bind_scripted(session_id, "timeout")
    ended: list[Any] = []
    real_watch = mcp_endpoint._watch_posted

    async def watched(*args: Any) -> Any:
        try:
            return await real_watch(*args)
        except BaseException as exc:
            ended.append(exc)
            raise

    def wait_ended() -> bool:
        return bool(ended) and not session_stream._subscribers.get(session_id)

    monkeypatch.setattr(mcp_endpoint, "_watch_posted", watched)
    monkeypatch.setenv("OMNIGENT_MCP_MAX_CONCURRENT_WAITS", "1")
    body = _send_body(session_id, timeout_seconds=60)
    try:
        async with _socket_client(mcp_app) as client:
            async with client.stream("POST", "/mcp", json=body, headers=_SSE) as response:
                # The first event arrives while the turn is still running.
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        assert json.loads(line[6:])["method"] == "notifications/progress"
                        break
                assert not ended
            await poll_until_async(wait_ended, timeout_s=5)
            assert isinstance(ended[0], mcp_endpoint.ToolFailure)
            assert str(ended[0]) == "client disconnected"
            # The retry gets the delivered message, again as a stream, and sends nothing.
            retry = await client.post("/mcp", json=body, headers=_SSE)
            (only,) = _events(retry.text)
            assert result_json(only["result"])["end_reason"] == "client_disconnected"
            kinds = [sent.get("type") for _path, sent in runner.posts if isinstance(sent, dict)]
            assert "interrupt" not in kinds and "stop_session" not in kinds
            assert kinds.count("message") == 1
            # The only wait slot is free again.
            other = _send_body(session_id, text="another", timeout_seconds=0.2)
            waited = _events((await client.post("/mcp", json=other, headers=_SSE)).text)[-1]
            assert result_json(waited["result"])["end_reason"] == "timeout"
    finally:
        await _unbind_scripted(sessions_module, original, runner)
