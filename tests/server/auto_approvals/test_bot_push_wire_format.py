"""Exact bytes of the two existing callback formats, with MCP Events off and on."""

from __future__ import annotations

import hashlib
import hmac

import httpx
import pytest

from omnigent.server import bot_push
from omnigent.server.agent_account_tokens import encrypt_callback_auth
from tests.server.auto_approvals.testkit import Bot, World

pytestmark = pytest.mark.asyncio

NOW = 1_765_100_000
# Headers httpx adds to every request; the rest is ours.
_TRANSPORT_HEADERS = {"host", "accept", "accept-encoding", "connection", "user-agent"}


def _own_headers(request: httpx.Request) -> dict[str, str]:
    return {
        key.decode(): value.decode()
        for key, value in request.headers.raw
        if key.decode().lower() not in _TRANSPORT_HEADERS
    }


async def _deliver_one(world: World, bot: Bot, event_type: str) -> httpx.Request:
    (event_id,) = bot_push.publish(
        event_type=event_type,
        project_id=world.project_id,
        session_id=world.session_id,
        data={"session_id": world.session_id, "elicitation_id": "elicit_1", "tool_name": "Bash"},
        dedupe_key="wire-1",
        message="elicit_1",
        location=world.db_uri,
    )
    assert event_id == bot_push.event_id_for("wire-1", event_type, bot.account_id)
    await world.deliver()
    (request,) = world.receivers.requests[bot.port or 0]
    return request


@pytest.fixture(autouse=True, params=["events-off", "events-on"])
def _mcp_events(request: pytest.FixtureRequest) -> None:
    if request.param == "events-on":
        request.getfixturevalue("events_on")


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_push.time, "time", lambda: float(NOW))
    monkeypatch.setenv("OMNIGENT_PUBLIC_BASE_URL", "https://omnigent.example.com")


@pytest.mark.parametrize("event_type", bot_push.EVENT_TYPES)
async def test_omnigent_signed_delivery_is_byte_identical(world: World, event_type: str) -> None:
    bot = world.make_bot("wire-signed")
    request = await _deliver_one(world, bot, event_type)

    event_id = bot_push.event_id_for("wire-1", event_type, bot.account_id)
    body = (
        f'{{"event_id":"{event_id}","event_type":"{event_type}","event_version":1,'
        f'"project_id":"{world.project_id}","session_id":"{world.session_id}",'
        f'"occurred_at":{NOW},"data":{{"session_id":"{world.session_id}",'
        '"elicitation_id":"elicit_1","tool_name":"Bash"}}'
    ).encode()
    signature = hmac.new(
        world.secret(bot).encode(), f"{NOW}.".encode() + body, hashlib.sha256
    ).hexdigest()
    assert request.content == body
    assert _own_headers(request) == {
        "Content-Type": "application/json",
        "X-Omnigent-Event-Id": event_id,
        "X-Omnigent-Event-Type": event_type,
        "X-Omnigent-Delivery-Attempt": "1",
        "X-Omnigent-Timestamp": str(NOW),
        "X-Omnigent-Signature": f"v1={signature}",
        "Content-Length": str(len(body)),
    }


@pytest.mark.parametrize(
    ("event_type", "ticket"),
    [
        ("approval.requested", "approval"),
        ("approval.resolved", "approval_resolved"),
        ("session.awaiting_decision", "awaiting_decision"),
        ("session.completed", "completed"),
        ("session.failed", "failed"),
        ("session.result_ready", "result_ready"),
        ("ci.run_finished", "ci.run_finished"),
    ],
)
async def test_grokbot_routine_delivery_is_byte_identical(
    world: World, event_type: str, ticket: str
) -> None:
    bot = world.make_bot("wire-routine", callback=False)
    bot.port = 9150
    url = "https://127.0.0.1:9150/hook"
    assert world.push_store.set_callback(
        bot.account_id,
        webhook_url=url,
        callback_type=bot_push.GROKBOT_ROUTINE,
        callback_auth=encrypt_callback_auth(bot.account_id, "routine-key", callback_url=url),
        push_events=None,
    )
    request = await _deliver_one(world, bot, event_type)

    event_id = bot_push.event_id_for("wire-1", event_type, bot.account_id)
    body = (
        f'{{"session":"{world.session_id}","ticket":"{ticket}","message":"elicit_1",'
        f'"event_id":"{event_id}","event_type":"{event_type}",'
        f'"project_id":"{world.project_id}",'
        f'"link":"https://omnigent.example.com/approve/{world.session_id}/elicit_1"}}'
    ).encode()
    assert request.content == body
    assert _own_headers(request) == {
        "Content-Type": "application/json",
        "Authorization": "Bearer routine-key",
        "X-Omnigent-Event-Id": event_id,
        "Content-Length": str(len(body)),
    }
