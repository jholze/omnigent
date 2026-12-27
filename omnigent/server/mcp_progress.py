"""Sends ``notifications/progress`` while a ``send_message`` call waits for its turn.

A client opts in with ``Accept: text/event-stream`` and ``params._meta.progressToken``.
The messages are built here from fixed phrases and counters only, so no text of the
agent, a tool, or an error can reach them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Coroutine, Mapping
from typing import Any

from fastapi import Request
from fastapi.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

_logger = logging.getLogger(__name__)

ProgressToken = str | int

HEARTBEAT_SECONDS = 15.0
# Messages kept for a client that reads slowly; the oldest are dropped first.
_MAX_UNSENT = 100

_SENDING = "sending the message"
_STATUS_PHRASES = {
    "launching": "session launching",
    "running": "turn running",
    "waiting": "waiting for background work",
    "idle": "turn finished",
    "failed": "turn failed",
}
_ZERO_QUALITY = re.compile(r"q\s*=\s*0(\.0*)?")


def accepts_event_stream(request: Request) -> bool:
    """Whether ``Accept`` names ``text/event-stream``. A wildcard does not count."""
    for entry in ",".join(request.headers.getlist("accept")).lower().split(","):
        media_type, *parameters = (part.strip() for part in entry.split(";"))
        if media_type == "text/event-stream":
            return not any(_ZERO_QUALITY.fullmatch(parameter) for parameter in parameters)
    return False


def requested_progress_token(
    request: Request, method: str, params: Mapping[str, Any]
) -> ProgressToken | None:
    """The token of a waiting ``send_message`` call that asked for progress, else ``None``."""
    if method != "tools/call" or params.get("name") != "send_message":
        return None
    args = params.get("arguments")
    if not isinstance(args, dict) or args.get("wait") is not True:
        return None
    meta = params.get("_meta")
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    if isinstance(token, bool) or not isinstance(token, str | int):
        return None
    return token if accepts_event_stream(request) else None


class TurnProgress:
    """Turns the live events of one watched turn into short progress messages."""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._phrase = _SENDING
        self._items: set[str] = set()
        self._tool_calls: dict[str, int] = {}
        self._finished_calls: set[str] = set()
        self._unsent: deque[str] = deque(maxlen=_MAX_UNSENT)
        self._changed = asyncio.Event()

    def _text(self, phrase: str) -> str:
        count = len(self._items)
        elapsed = int(time.monotonic() - self._started)
        return f"{phrase} ({elapsed}s elapsed, {count} item{'' if count == 1 else 's'})"

    def _add(self, phrase: str) -> None:
        self._unsent.append(self._text(phrase))
        self._changed.set()

    def _enter(self, phrase: str) -> None:
        if phrase != self._phrase:
            self._phrase = phrase
            self._add(phrase)

    def delivered(self) -> None:
        """The session accepted the message. Live events can arrive before this."""
        if self._phrase == _SENDING:
            self._enter("waiting for the turn to start")

    def observe(
        self, event: Mapping[str, Any], *, started: bool, status: str | None, needs_input: bool
    ) -> None:
        """Note one live event, with the turn's state after it."""
        if event.get("type") == "response.output_item.done":
            self._observe_item(event.get("item"))
        if needs_input:
            self._enter("awaiting approval")
        elif status in _STATUS_PHRASES:
            self._enter(_STATUS_PHRASES[status])
        elif started:
            self._enter(_STATUS_PHRASES["running"])

    def _observe_item(self, item: Any) -> None:
        if not isinstance(item, dict):
            return
        kind = item.get("type")
        call_id = item.get("call_id")
        if kind not in {"function_call", "function_call_output"} or not isinstance(call_id, str):
            self._items.add(str(item.get("id") or f"unnamed-{len(self._items)}"))
            return
        # A call is published again when it completes, so its call_id counts once.
        self._items.add(f"{kind}:{call_id}")
        if kind == "function_call" and call_id not in self._tool_calls:
            self._tool_calls[call_id] = len(self._tool_calls) + 1
            self._add(f"tool call {self._tool_calls[call_id]} started")
        elif kind == "function_call_output" and call_id not in self._finished_calls:
            self._finished_calls.add(call_id)
            number = self._tool_calls.get(call_id)
            self._add(f"tool call {number} finished" if number else "tool call finished")

    def wake(self) -> None:
        """Make :meth:`next_message` look at the call again."""
        self._changed.set()

    async def next_message(self, call: asyncio.Future[Any]) -> str | None:
        """The next message, a heartbeat after a quiet interval, or ``None`` once *call* ended."""
        while not self._unsent:
            if call.done():
                return None
            self._changed.clear()
            try:
                async with asyncio.timeout(HEARTBEAT_SECONDS):
                    await self._changed.wait()
            except TimeoutError:
                return self._text(self._phrase)
        return self._unsent.popleft()


def _sse(message: Mapping[str, Any]) -> str:
    # ASCII only: some clients also split lines at U+0085 or U+2028.
    return f"event: message\ndata: {json.dumps(message, separators=(',', ':'))}\n\n"


async def _settle(call: asyncio.Task[Response]) -> None:
    """Wait until *call* ended. A server stop cancels the waiting task, and so the call too."""
    try:
        await asyncio.wait({call})
    except asyncio.CancelledError:
        call.cancel()
        await asyncio.wait({call})
        raise


class _CallStreamResponse(StreamingResponse):
    """Ends only after the call did, so its slot, subscription, and audit row are settled."""

    def __init__(self, content: AsyncIterator[str], call: asyncio.Task[Response]) -> None:
        super().__init__(
            content,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self._call = call

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except asyncio.CancelledError:
            self._call.cancel()
            raise
        finally:
            # After a disconnect the call notices it on its own, as without a stream.
            # Cancelling it then could cut off a message that is being delivered.
            await _settle(self._call)


async def respond_with_progress(
    progress: TurnProgress,
    token: ProgressToken,
    rpc_id: Any,
    answer: Coroutine[Any, Any, Response],
) -> Response:
    """Run *answer* and stream its progress messages, then its JSON-RPC response.

    The response starts with the first message. A call that ends before it, such as a
    refused one, still sets ``Retry-After`` and raises like a plain call.
    """
    call = asyncio.create_task(answer)

    def ended(done: asyncio.Task[Response]) -> None:
        if not done.cancelled():
            done.exception()  # retrieved here, since a gone client leaves nobody to read it
        progress.wake()

    call.add_done_callback(ended)
    try:
        first = await progress.next_message(call)
    except asyncio.CancelledError:
        call.cancel()
        await _settle(call)
        raise
    early = call.result() if first is None else None

    async def events() -> AsyncIterator[str]:
        message = first
        count = 0
        while message is not None:
            count += 1
            params = {"progressToken": token, "progress": count, "message": message}
            yield _sse({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})
            message = await progress.next_message(call)
        try:
            body = json.loads(bytes(call.result().body))
        except (Exception, asyncio.CancelledError):
            # The status is sent, so only an event can report it.
            _logger.exception("mcp: a call failed after its progress stream started")
            error = {"code": -32603, "message": "Internal error"}
            body = {"jsonrpc": "2.0", "id": rpc_id, "error": error}
        yield _sse(body)

    response = _CallStreamResponse(events(), call)
    if early is not None and "retry-after" in early.headers:
        response.headers["Retry-After"] = early.headers["retry-after"]
    return response
