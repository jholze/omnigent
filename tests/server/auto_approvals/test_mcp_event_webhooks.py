"""``events/subscribe``: endpoint check, signatures, retries, lifetime, and rights."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import (
    SqlChatAgentAccount,
    SqlChatAgentOutbox,
    SqlMcpEventSubscription,
    SqlUser,
)
from omnigent.db.utils import get_or_create_engine, now_epoch_us
from omnigent.server import bot_push, mcp_event_webhooks, mcp_events
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.stores import mcp_event_store
from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore, encode_project_ids
from tests.server.auto_approvals.mcp_events_kit import (
    SECRET,
    Events,
    completed,
    connect_receivers,
    deliver_events,
    event_store,
)
from tests.server.auto_approvals.testkit import Bot, World
from tests.server.chat_testkit import JENS

pytestmark = pytest.mark.asyncio

PORT = 9200
ROTATED = "whsec_" + base64.b64encode(b"n" * 32).decode()


@pytest.fixture(autouse=True)
def _receivers(world: World, events_on: None) -> None:
    connect_receivers(world)


async def subscribe(events: Events, port: int = PORT, **params: Any) -> dict[str, Any]:
    params.setdefault("delivery", events.webhook(port))
    return await events.result("events/subscribe", {"name": "session.completed", **params})


def sent(world: World, port: int = PORT) -> list[httpx.Request]:
    """Requests after the endpoint check."""
    return [
        request
        for request in world.receivers.requests[port]
        if json.loads(request.content).get("type") != "verification"
    ]


def standard_signatures(request: httpx.Request, *keys: bytes) -> str:
    """What a Standard Webhooks library computes for *request*."""
    content = (
        f"{request.headers['webhook-id']}.{request.headers['webhook-timestamp']}.".encode()
        + request.content
    )
    return " ".join(
        "v1," + base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode()
        for key in keys
    )


def make_due(world: World) -> None:
    with Session(get_or_create_engine(world.db_uri)) as session:
        session.execute(
            update(SqlChatAgentOutbox)
            .where(SqlChatAgentOutbox.status == "mcp_pending")
            .values(next_attempt_at=0)
        )
        session.commit()


def count(world: World, model: Any, *where: Any) -> int:
    with Session(get_or_create_engine(world.db_uri)) as session:
        return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


# ── AC-EV-05 ─────────────────────────────────────────────────────────


async def test_a_delivery_is_signed_in_both_formats(world: World) -> None:
    result = await subscribe(Events(world), arguments={"project_id": world.project_id})
    assert result["resultType"] == "complete" and result["truncated"] is False
    (check,) = world.receivers.requests[PORT]
    assert check.headers["webhook-id"].startswith("msg_verification_")
    assert check.headers["webhook-signature"] == standard_signatures(check, b"k" * 32)
    assert check.headers["x-mcp-subscription-id"] == result["id"]

    completed(world, "turn-1")
    assert await deliver_events(world) == 1
    (request,) = sent(world)
    body = json.loads(request.content)
    headers = request.headers
    assert headers["webhook-signature"] == standard_signatures(request, b"k" * 32)
    assert headers["webhook-id"].startswith("msg_")
    assert body["eventId"] not in headers["webhook-id"]
    assert headers["x-mcp-subscription-id"] == result["id"]
    assert headers["x-omnigent-event-id"] == body["eventId"]
    assert headers["x-omnigent-event-type"] == body["name"] == "session.completed"
    assert headers["x-omnigent-delivery-attempt"] == "1"
    assert bot_push.verify_signature(
        secrets=[SECRET],
        timestamp=headers["x-omnigent-timestamp"],
        signature_header=headers["x-omnigent-signature"],
        body=request.content,
    )
    assert body["data"]["response_id"] == "turn-1"
    # Polling from the delivered cursor continues after this event.
    page = await Events(world).poll(body["cursor"])
    assert page["events"] == [] and page["truncated"] is False
    earlier = await Events(world).poll(result["cursor"])
    assert [event["eventId"] for event in earlier["events"]] == [body["eventId"]]


async def test_a_retry_keeps_its_ids(world: World) -> None:
    await subscribe(Events(world))
    world.receivers.status[PORT] = 500
    completed(world, "turn-1")
    await deliver_events(world)
    assert await deliver_events(world) == 0  # backs off
    world.receivers.status[PORT] = 200
    make_due(world)
    await deliver_events(world)
    first, second = sent(world)
    for name in ("webhook-id", "x-omnigent-event-id"):
        assert first.headers[name] == second.headers[name]
    for request in (first, second):
        headers = request.headers
        assert headers["x-omnigent-event-id"] == json.loads(request.content)["eventId"]
        assert headers["webhook-signature"] == standard_signatures(request, b"k" * 32)
        assert bot_push.verify_signature(
            secrets=[SECRET],
            timestamp=headers["x-omnigent-timestamp"],
            signature_header=headers["x-omnigent-signature"],
            body=request.content,
        )
    assert second.headers["x-omnigent-delivery-attempt"] == "2"
    completed(world, "turn-1")  # recorded again: no second occurrence
    assert await deliver_events(world) == 0


@pytest.mark.parametrize(
    "url",
    [
        "http://bot.example.com/hook",
        "https://10.0.0.1/hook",
        "https://169.254.169.254/latest",
        "https://127.0.0.1:9200/hook",
        "https://[::1]/hook",
        "https://user:pw@10.0.0.1/hook",
        "not a url",
    ],
)
async def test_unsafe_callbacks_are_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.delenv(bot_push.ALLOW_LOCALHOST_ENV)
    events = Events(world)
    params = {"name": "session.completed", "delivery": {**events.webhook(PORT), "url": url}}
    assert (await events.error("events/subscribe", params))["code"] == -32602
    assert not world.receivers.requests


@pytest.mark.parametrize(
    "secret",
    ["", "plain", "whsec_c2hvcnQ=", "whsec_" + "!" * 40, "whsec_" + "A" * 87, None, SECRET + "\n"],
)
async def test_malformed_secrets_are_refused(world: World, secret: Any) -> None:
    events = Events(world)
    params = {"name": "session.completed", "delivery": {**events.webhook(PORT), "secret": secret}}
    assert (await events.error("events/subscribe", params))["code"] == -32602


@pytest.mark.parametrize(
    ("status", "reason"),
    [(404, "http_4xx"), (302, "http_4xx"), (503, "http_5xx"), (200, "challenge_failed")],
)
async def test_an_unverified_endpoint_gets_no_subscription(
    world: World, status: int, reason: str
) -> None:
    world.receivers.status[PORT] = status
    world.receivers.wrong_challenge.add(PORT)
    events = Events(world)
    error = await events.error(
        "events/subscribe", {"name": "session.completed", "delivery": events.webhook(PORT)}
    )
    assert error["code"] == -32027 and error["data"] == {"reason": reason}
    assert count(world, SqlMcpEventSubscription) == 0


# ── Lifetime ─────────────────────────────────────────────────────────


async def test_refresh_keeps_the_subscription_and_rotates_the_secret(world: World) -> None:
    events = Events(world)
    first = await subscribe(events, ttlMs=60_000)
    completed(world, "turn-1")
    second = await subscribe(events, delivery=events.webhook(PORT, ROTATED), ttlMs=None)
    assert second["id"] == first["id"] and second["refreshBefore"] > first["refreshBefore"]
    # The open delivery holds the cursor back; no second endpoint check was sent.
    assert second["cursor"] == first["cursor"]
    assert len(world.receivers.requests[PORT]) == 1
    assert await deliver_events(world) == 1
    (request,) = sent(world)
    assert request.headers["webhook-signature"] == standard_signatures(
        request, b"n" * 32, b"k" * 32
    )
    with Session(get_or_create_engine(world.db_uri)) as session:
        row = session.execute(select(SqlMcpEventSubscription)).scalar_one()
        assert SECRET not in row.secret + (row.previous_secret or "")
        row.secret_rotated_at = 1
        session.commit()
    completed(world, "turn-2")
    await deliver_events(world)
    assert sent(world)[-1].headers["webhook-signature"] == standard_signatures(
        sent(world)[-1], b"n" * 32
    )


async def test_an_expired_subscription_gets_nothing_and_can_catch_up(world: World) -> None:
    events = Events(world)
    first = await subscribe(events)
    with Session(get_or_create_engine(world.db_uri)) as session:
        session.execute(update(SqlMcpEventSubscription).values(refresh_before=1))
        session.commit()
    completed(world, "turn-1")
    assert await deliver_events(world) == 0
    again = await subscribe(events, cursor=first["cursor"])
    assert again["id"] == first["id"] and again["truncated"] is False
    assert await deliver_events(world) == 1
    assert json.loads(sent(world)[0].content)["data"]["response_id"] == "turn-1"


async def test_unsubscribe_drops_open_deliveries(world: World) -> None:
    events = Events(world)
    await subscribe(events)
    completed(world, "turn-1")
    params = {"name": "session.completed", "delivery": {"url": events.webhook(PORT)["url"]}}
    assert await events.result("events/unsubscribe", params) == {"resultType": "complete"}
    assert await deliver_events(world) == 0
    error = await events.error("events/unsubscribe", params)
    assert error["code"] == -32023 and error["data"] == {"kind": "subscription"}


async def test_the_number_of_subscriptions_is_limited(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_event_webhooks, "MAX_SUBSCRIPTIONS", 1)
    events = Events(world)
    await subscribe(events)
    await subscribe(events)  # a refresh does not count
    params = {"name": "session.failed", "delivery": events.webhook(PORT)}
    error = await events.error("events/subscribe", params)
    assert error["code"] == -32025 and error["data"] == {"limit": "subscriptions", "max": 1}


async def test_delivery_gives_up(world: World) -> None:
    await subscribe(Events(world))
    world.receivers.status[PORT] = 410
    completed(world, "gone")
    await deliver_events(world)
    assert len(sent(world)) == 1
    world.receivers.status[PORT] = 500
    completed(world, "failing")
    for _ in range(8):
        make_due(world)
        await deliver_events(world)
    assert len(sent(world)) == 1 + mcp_event_webhooks.MAX_ATTEMPTS
    assert count(world, SqlChatAgentOutbox, SqlChatAgentOutbox.status == "mcp_pending") == 0


async def test_a_hanging_endpoint_does_not_hold_up_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    hanging_ports = range(9301, 9301 + mcp_event_webhooks._PER_PRINCIPAL + 2)
    slow = Events(world, token=world.make_bot("slow", callback=False).token)
    for port in hanging_ports:
        await subscribe(slow, port)
    await subscribe(Events(world))
    release, hanging = asyncio.Event(), set()

    async def _handle(request: httpx.Request) -> httpx.Response:
        if request.url.port in hanging_ports:
            hanging.add(request.url.port)
            await release.wait()
        return world.receivers.handle(request)

    bot_push.set_transport_for_tests(httpx.MockTransport(_handle))
    monkeypatch.setattr(mcp_event_webhooks, "_TIMEOUT_SECONDS", 60.0)
    turns = [f"turn-{number}" for number in range(24)]
    for turn in turns:
        completed(world, turn)
    bot_push.configure(world.db_uri)
    mcp_event_webhooks.supervise()
    try:
        async with asyncio.timeout(30):
            while len(sent(world)) < len(turns):
                await asyncio.sleep(0.02)
        assert len(hanging) == mcp_event_webhooks._PER_PRINCIPAL
        # One at a time per endpoint, so its events arrive in order.
        assert [json.loads(r.content)["data"]["response_id"] for r in sent(world)] == turns
    finally:
        release.set()
        await mcp_event_webhooks.stop()


async def test_an_unreachable_endpoint_gets_one_gap_notice(world: World) -> None:
    result = await subscribe(Events(world))
    reachable = False
    tries: list[str] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        if not reachable:
            tries.append(request.headers["webhook-id"])
            raise httpx.ConnectTimeout("unreachable")
        return world.receivers.handle(request)

    bot_push.set_transport_for_tests(httpx.MockTransport(_handle))
    completed(world, "turn-1")
    await deliver_events(world)
    completed(world, "turn-2")
    # The later event waits for the next try instead of timing out as well.
    assert await deliver_events(world) == 0
    for _ in range(mcp_event_webhooks.MAX_ATTEMPTS - 2):
        make_due(world)
        assert await mcp_event_webhooks.run_once(event_store(world)) == 1
    assert len(tries) == mcp_event_webhooks.MAX_ATTEMPTS - 1 and len(set(tries)) == 1
    make_due(world)
    await mcp_event_webhooks.run_once(event_store(world))
    reachable = True
    assert await deliver_events(world) == 1
    (notice,) = [json.loads(request.content) for request in sent(world)]
    assert notice["type"] == "gap" and int(notice["cursor"]) >= int(result["cursor"])
    page = await Events(world).poll(notice["cursor"])
    assert [event["data"]["response_id"] for event in page["events"]] == ["turn-1", "turn-2"]


async def test_a_gap_notice_is_kept_until_it_arrives(world: World) -> None:
    result = await subscribe(Events(world))
    failure: int | None = None

    def _handle(request: httpx.Request) -> httpx.Response:
        if failure is None:
            raise httpx.ConnectTimeout("unreachable")
        return httpx.Response(failure) if failure != 200 else world.receivers.handle(request)

    bot_push.set_transport_for_tests(httpx.MockTransport(_handle))
    completed(world, "turn-1")
    # Unreachable for three rounds of tries, then failing for one more.
    for failure in (None, None, None, 503):
        for _ in range(mcp_event_webhooks.MAX_ATTEMPTS):
            make_due(world)
            assert await mcp_event_webhooks.run_once(event_store(world)) == 1
    failure = 200
    make_due(world)
    await deliver_events(world)
    (notice,) = [json.loads(request.content) for request in sent(world)]
    assert notice["type"] == "gap" and notice["cursor"] == result["cursor"]
    page = await Events(world).poll(notice["cursor"])
    assert [event["data"]["response_id"] for event in page["events"]] == ["turn-1"]


async def test_a_try_that_missed_the_endpoint_ends_in_a_gap_notice(world: World) -> None:
    result = await subscribe(Events(world))
    answers: list[int | None] = [500, None, 503, 503, 503]

    def _handle(request: httpx.Request) -> httpx.Response:
        answer = answers.pop(0) if answers else 200
        if answer is None:
            raise httpx.ConnectTimeout("unreachable")
        return httpx.Response(answer) if answer != 200 else world.receivers.handle(request)

    bot_push.set_transport_for_tests(httpx.MockTransport(_handle))
    completed(world, "turn-1")
    for _ in range(mcp_event_webhooks.MAX_ATTEMPTS):
        make_due(world)
        assert await mcp_event_webhooks.run_once(event_store(world)) == 1
    assert answers == []
    await deliver_events(world)
    (notice,) = [json.loads(request.content) for request in sent(world)]
    assert notice["type"] == "gap" and notice["cursor"] == result["cursor"]


async def test_no_cursor_points_before_the_start_of_the_log(world: World) -> None:
    result = await subscribe(Events(world))
    assert result["cursor"] == "0"
    status: int | None = None

    def _handle(request: httpx.Request) -> httpx.Response:
        if status is None:
            raise httpx.ConnectTimeout("unreachable")
        if json.loads(request.content).get("type") == "gap":
            return httpx.Response(status)
        return world.receivers.handle(request)

    bot_push.set_transport_for_tests(httpx.MockTransport(_handle))
    completed(world, "turn-1")
    for _ in range(mcp_event_webhooks.MAX_ATTEMPTS):
        make_due(world)
        assert await mcp_event_webhooks.run_once(event_store(world)) == 1
    # The notice for the first event waits for its next try while a later event arrives.
    status = 503
    completed(world, "turn-2")
    await deliver_events(world)
    (body,) = [json.loads(request.content) for request in sent(world)]
    assert body["data"]["response_id"] == "turn-2"
    refreshed = await subscribe(Events(world))
    assert body["cursor"] == refreshed["cursor"] == "0"
    page = await Events(world).poll(body["cursor"])
    assert page["truncated"] is False
    assert [event["data"]["response_id"] for event in page["events"]] == ["turn-1", "turn-2"]


async def test_too_many_waiting_events_become_a_gap_notice(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_event_store, "MAX_WAITING", 2)
    await subscribe(Events(world))
    for turn in ("turn-1", "turn-2", "turn-3"):
        completed(world, turn)
    assert await deliver_events(world) == 1
    (notice,) = [json.loads(request.content) for request in sent(world)]
    page = await Events(world).poll(notice["cursor"])
    assert notice["type"] == "gap" and len(page["events"]) == 3


# ── Rights at delivery ───────────────────────────────────────────────


def _change_account(world: World, bot: Bot, **values: Any) -> None:
    with Session(get_or_create_engine(world.db_uri)) as session:
        session.execute(
            update(SqlChatAgentAccount)
            .where(SqlChatAgentAccount.id == bot.account_id)
            .values(**values)
        )
        session.commit()


async def test_a_scoped_subscriber_gets_only_its_projects(world: World) -> None:
    bot = world.make_bot("subscriber", callback=False)
    await subscribe(Events(world, token=bot.token))
    completed(world, "outside", session_id=world.new_session(project_id=None))
    completed(world, "inside")
    await deliver_events(world)
    assert [json.loads(r.content)["data"]["response_id"] for r in sent(world)] == ["inside"]
    completed(world, "later")
    _change_account(world, bot, project_ids=encode_project_ids(()))
    await deliver_events(world)
    assert len(sent(world)) == 1


async def test_a_revoked_subscriber_is_terminated(world: World) -> None:
    bot = world.make_bot("revoked", callback=False)
    await subscribe(Events(world, token=bot.token))
    completed(world, "turn-1")
    _change_account(world, bot, revoked_at=now_epoch_us())
    await deliver_events(world)
    (request,) = sent(world)
    body = json.loads(request.content)
    assert body["type"] == "terminated" and body["error"]["code"] == -32024
    assert request.headers["webhook-signature"] == standard_signatures(request, b"k" * 32)
    assert count(world, SqlMcpEventSubscription) == 0


async def test_a_new_account_generation_ends_the_subscription(world: World) -> None:
    await subscribe(Events(world))
    completed(world, "turn-1")
    with Session(get_or_create_engine(world.db_uri)) as session:
        session.execute(update(SqlUser).where(SqlUser.id == JENS).values(account_generation="new"))
        session.commit()
    await deliver_events(world)
    assert [json.loads(request.content)["type"] for request in sent(world)] == ["terminated"]
    assert count(world, SqlMcpEventSubscription) == 0


async def test_a_rotated_token_ends_the_subscription(world: World) -> None:
    bot = world.make_bot("rotated", callback=False)
    await subscribe(Events(world, token=bot.token))
    accounts = SqlAlchemyChatStore(world.db_uri)
    issued = accounts.rotate_agent_token(bot.account_id, JENS)
    assert issued.issue is not None
    completed(world, "turn-1")
    await deliver_events(world)
    assert [json.loads(request.content)["type"] for request in sent(world)] == ["terminated"]
    assert count(world, SqlMcpEventSubscription) == 0

    await subscribe(Events(world, token=issued.issue.token))
    completed(world, "turn-2")
    await deliver_events(world)
    assert json.loads(sent(world)[-1].content)["data"]["response_id"] == "turn-2"


async def test_a_subscription_ends_when_the_owner_account_is_replaced(world: World) -> None:
    bot = world.make_bot("owned", callback=False)
    await subscribe(Events(world, token=bot.token))
    completed(world, "turn-1")
    users = SqlAlchemyAccountStore(world.db_uri)
    assert users.delete_user(JENS)
    users.create_user_with_password(JENS, "another-password-hash")
    await deliver_events(world)
    assert [json.loads(request.content)["type"] for request in sent(world)] == ["terminated"]
    assert count(world, SqlMcpEventSubscription) == 0


async def test_credentials_replaced_during_a_request_cannot_subscribe(world: World) -> None:
    bot = world.make_bot("late", callback=False)
    app = world.client._transport.app  # type: ignore[attr-defined]
    wanted = mcp_events.EventFilter("session.completed", None, None)
    with Session(get_or_create_engine(world.db_uri)) as session:
        principal_id = session.scalar(
            select(SqlChatAgentAccount.principal_id).where(
                SqlChatAgentAccount.id == bot.account_id
            )
        )
    caller = mcp_events.EventsCaller(app, principal_id, False, token_version=1)
    mcp_events.authorize(caller, wanted)
    _change_account(world, bot, secret_version=2)
    with pytest.raises(mcp_events.EventsError, match="replaced"):
        mcp_events.authorize(caller, wanted)
    with (
        account_authority_scope(JENS, "before-the-reset"),
        pytest.raises(mcp_events.EventsError, match="replaced"),
    ):
        mcp_events.authorize(mcp_events.EventsCaller(app, JENS, False), wanted)


async def test_an_account_that_becomes_an_observer_is_terminated(world: World) -> None:
    bot = world.make_bot("observer", callback=False)
    await subscribe(Events(world, token=bot.token))
    completed(world, "turn-1")
    _change_account(world, bot, mcp_preset="observer")
    await deliver_events(world)
    assert [json.loads(request.content)["type"] for request in sent(world)] == ["terminated"]


# ── Switch and the other dispatcher ──────────────────────────────────


async def test_the_bot_push_dispatcher_never_touches_these_rows(world: World) -> None:
    await subscribe(Events(world))
    completed(world, "turn-1")
    future = now_epoch_us() + 10**12
    assert world.push_store.claim_batch(limit=25, now_us=future, lease_us=1) == []
    assert world.push_store.list_deliveries(account_ids=None) == []


async def test_the_delivery_task_follows_the_switch(
    world: World, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_event_webhooks, "_IDLE_SECONDS", 0.02)
    monkeypatch.setattr(mcp_events, "_SETTINGS_TTL_SECONDS", 0.0)
    events = Events(world)
    result = await subscribe(events)
    bot_push.configure(world.db_uri)
    mcp_event_webhooks.supervise()
    task = mcp_event_webhooks._task
    assert task is not None
    completed(world, "turn-1")
    async with asyncio.timeout(20):
        while not sent(world):
            await asyncio.sleep(0.02)
        config_file.write_text("mcp_events:\n  enabled: false\n")
        await task
    mcp_event_webhooks.supervise()
    assert mcp_event_webhooks._task is task
    completed(world, "missed")
    assert await mcp_event_webhooks.run_once(event_store(world)) == 0

    config_file.write_text("mcp_events:\n  enabled: true\n")
    completed(world, "turn-2")
    await deliver_events(world)
    bodies = [json.loads(request.content) for request in sent(world)[1:]]
    assert bodies[0]["type"] == "gap" and int(bodies[0]["cursor"]) > int(result["cursor"])
    assert [body["data"]["response_id"] for body in bodies[1:]] == ["turn-2"]
    await mcp_event_webhooks.stop()
