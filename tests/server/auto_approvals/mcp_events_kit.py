"""An MCP client that declares the Events extension, for the shared ``World``."""

from __future__ import annotations

import base64
from typing import Any

import httpx

from omnigent.server import bot_push, mcp_event_webhooks, mcp_events, session_outbox
from omnigent.server.mcp_events import EXTENSION
from omnigent.stores.mcp_event_store import McpEventStore
from tests.server.auto_approvals.testkit import World
from tests.server.chat_testkit import JENS, headers_for

EVENTS_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {"extensions": {EXTENSION: {}}},
}
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()


def completed(world: World, turn: str, *, session_id: str | None = None) -> None:
    """Record a finished turn the way the session relay does."""
    session_outbox.record_session_completed(
        session_id=session_id or world.session_id, response_id=turn
    )


def event_store(world: World) -> McpEventStore:
    store = mcp_events.store_for(world.db_uri)
    assert store is not None
    return store


def connect_receivers(world: World) -> None:
    """Send callbacks to the mock receivers and check rights against this app."""
    bot_push.set_transport_for_tests(httpx.MockTransport(world.receivers.handle))
    mcp_event_webhooks.bind_app(world.client._transport.app)  # type: ignore[attr-defined]


async def deliver_events(world: World) -> int:
    """Run the MCP delivery until nothing is due."""
    total = 0
    while claimed := await mcp_event_webhooks.run_once(event_store(world)):
        total += claimed
    return total


class Events:
    """Sends ``events/*`` requests as one user or bot."""

    def __init__(
        self,
        world: World,
        *,
        user: str = JENS,
        token: str | None = None,
        meta: dict[str, Any] | None = EVENTS_META,
        path: str = "/mcp",
    ) -> None:
        self._world = world
        self._auth = headers_for(token=token) if token else headers_for(user)
        self._meta = meta
        self._path = path

    async def post(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        headers: dict[str, str | None] | None = None,
    ) -> httpx.Response:
        body = dict(params or {})
        if self._meta is not None:
            body["_meta"] = self._meta
        sent: dict[str, str | None] = {**self._auth, "Mcp-Method": method}
        if "name" in body:
            sent["Mcp-Name"] = body["name"]
        sent |= headers or {}
        return await self._world.client.post(
            self._path,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": body},
            headers={key: value for key, value in sent.items() if value is not None},
        )

    async def result(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = await self.post(method, params)
        assert "result" in response.json(), response.text
        return response.json()["result"]

    async def error(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = await self.post(method, params)
        assert "error" in response.json(), response.text
        return response.json()["error"]

    async def poll(
        self, cursor: str | None = None, *, name: str = "session.completed", **params: Any
    ) -> dict[str, Any]:
        return await self.result("events/poll", {"name": name, "cursor": cursor, **params})

    @staticmethod
    def webhook(port: int, secret: str = SECRET) -> dict[str, str]:
        return {"mode": "webhook", "url": f"https://127.0.0.1:{port}/events", "secret": secret}
