"""The MCP Events extension on ``/mcp``: switch, catalog, polling, and rights."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlChatAgentOutbox, SqlMcpEventSubscription
from omnigent.db.utils import get_or_create_engine
from omnigent.server import bot_push, mcp_events, session_outbox
from omnigent.server.event_catalog import EVENT_DEFINITIONS, OPT_IN_EVENTS
from omnigent.stores.mcp_event_store import RETENTION_US
from tests.server.auto_approvals.mcp_events_kit import EVENTS_META, Events, completed
from tests.server.auto_approvals.testkit import World
from tests.server.chat_testkit import ANNA

pytestmark = pytest.mark.asyncio


# ── AC-EV-01: off ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "method",
    ["server/discover", "events/list", "events/poll", "events/subscribe", "events/stream"],
)
async def test_off_the_methods_do_not_exist(world: World, method: str) -> None:
    response = await Events(world).post(method, {"name": "session.completed"})
    assert response.status_code == 200
    assert response.json()["error"] == {"code": -32601, "message": f"Method not found: {method}"}


async def test_off_results_and_storage_are_unchanged(world: World) -> None:
    events = Events(world)
    listed = (await events.post("tools/list")).json()["result"]
    assert set(listed) == {"tools"}
    started = await events.post(
        "initialize",
        {
            "protocolVersion": "2026-07-28",
            "capabilities": {"extensions": {mcp_events.EXTENSION: {}}},
        },
    )
    assert "extensions" not in started.json()["result"]["capabilities"]

    completed(world, "turn-1")
    with Session(get_or_create_engine(world.db_uri)) as session:
        assert session.scalar(select(func.count()).select_from(SqlChatAgentOutbox)) == 0
        assert session.scalar(select(func.count()).select_from(SqlMcpEventSubscription)) == 0


@pytest.mark.parametrize(
    "version", ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28"]
)
async def test_off_no_protocol_version_offers_events(world: World, version: str) -> None:
    meta = {**EVENTS_META, "io.modelcontextprotocol/protocolVersion": version}
    events = Events(world, meta=meta)
    headers: dict[str, str | None] = {"MCP-Protocol-Version": version}
    started = await events.post(
        "initialize",
        {
            "protocolVersion": version,
            "capabilities": {"extensions": {mcp_events.EXTENSION: {}}},
        },
        headers=headers,
    )
    result = started.json()["result"]
    assert result["protocolVersion"] == version
    assert "extensions" not in result["capabilities"]
    for method in (
        "server/discover",
        "events/list",
        "events/poll",
        "events/subscribe",
        "events/unsubscribe",
        "events/stream",
    ):
        response = await events.post(method, {"name": "session.completed"}, headers=headers)
        assert response.status_code == 200
        assert response.json()["error"]["code"] == -32601
    listed = await events.post("tools/list", headers=headers)
    assert set(listed.json()["result"]) == {"tools"}


# ── AC-EV-02: catalog and capability ─────────────────────────────────


async def test_list_describes_every_catalog_event(world: World, events_on: None) -> None:
    result = await Events(world).result("events/list")
    assert result["resultType"] == "complete"
    assert [event["name"] for event in result["events"]] == [
        "approval.requested",
        "approval.resolved",
        "session.awaiting_decision",
        "session.completed",
        "session.failed",
        "session.result_ready",
        "ci.run_finished",
        "provider.failover",
        "chat.mention",
        "ci.pr_checks_settled",
        "onboarding.approved",
        "onboarding.rework",
    ]
    for event in result["events"]:
        assert event["delivery"] == ["poll", "webhook"]
        assert event["inputSchema"]["type"] == event["payloadSchema"]["type"] == "object"
        assert set(event["inputSchema"]["properties"]) == {"project_id", "session_id"}


async def test_discover_advertises_the_extension(world: World, events_on: None) -> None:
    result = await Events(world).result("server/discover")
    assert result["capabilities"]["extensions"] == {"io.modelcontextprotocol/events": {}}
    assert "2026-07-28" in result["supportedVersions"]
    assert result["resultType"] == "complete"
    assert result["cacheScope"] == "private" and result["ttlMs"] > 0
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "omnigent"
    listed = await Events(world).result("tools/list")
    assert listed["resultType"] == "complete" and listed["cacheScope"] == "private"


@pytest.mark.parametrize(
    "meta",
    [
        None,
        {"io.modelcontextprotocol/protocolVersion": "2026-07-28"},
        {**EVENTS_META, "io.modelcontextprotocol/protocolVersion": "2025-11-25"},
    ],
    ids=["no-meta", "no-capability", "older-protocol"],
)
async def test_a_client_without_the_capability_sees_no_change(
    world: World, events_on: None, meta: dict[str, Any] | None
) -> None:
    events = Events(world, meta=meta)
    for method in ("events/list", "events/poll", "events/subscribe", "server/discover"):
        response = await events.post(method, {"name": "session.completed"})
        assert response.status_code == 200
        assert response.json()["error"]["code"] == -32601
    assert set((await events.post("tools/list")).json()["result"]) == {"tools"}


async def test_the_switch_works_without_a_restart(
    world: World, events_on: None, config_file: Path
) -> None:
    events = Events(world)
    await events.result("events/list")
    config_file.write_text("mcp_events:\n  enabled: false\n")
    mcp_events._enabled_cache = None
    assert (await events.post("events/list")).json()["error"]["code"] == -32601


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Mcp-Name": "session.failed"}, 400),
        ({"Mcp-Name": None}, 400),
        ({"Mcp-Method": "events/list"}, 400),
        ({"Mcp-Name": "=?base64?c2Vzc2lvbi5jb21wbGV0ZWQ=?="}, 200),
        ({"Mcp-Name": "=?base64?%%%?="}, 400),
    ],
)
async def test_routing_headers_must_match_the_body(
    world: World, events_on: None, headers: dict[str, str | None], status: int
) -> None:
    response = await Events(world).post(
        "events/poll", {"name": "session.completed"}, headers=headers
    )
    assert response.status_code == status
    if status == 400:
        assert response.json()["error"]["code"] == -32020


async def test_unknown_methods_and_the_stream_mode(world: World, events_on: None) -> None:
    unknown = await Events(world).post("foo/bar")
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == -32601
    stream = await Events(world).error("events/stream", {"name": "session.completed"})
    assert stream == {
        "code": -32026,
        "message": "Delivery mode push is not supported",
        "data": {"feature": "deliveryMode", "value": "push"},
    }


# ── AC-EV-03: polling ────────────────────────────────────────────────


async def test_poll_returns_each_occurrence_once(world: World, events_on: None) -> None:
    events = Events(world)
    completed(world, "before")
    start = await events.poll()
    assert start["events"] == [] and start["truncated"] is False

    completed(world, "turn-1")
    completed(world, "turn-1")
    page = await events.poll(start["cursor"])
    (event,) = page["events"]
    assert event["name"] == "session.completed"
    assert event["data"] == {
        "project_id": world.project_id,
        "session_id": world.session_id,
        "response_id": "turn-1",
    }
    assert page["truncated"] is False and page["hasMore"] is False
    # The same cursor gives the same id; the new cursor does not repeat the event.
    assert (await events.poll(start["cursor"]))["events"][0]["eventId"] == event["eventId"]
    assert (await events.poll(page["cursor"]))["events"] == []


async def test_poll_pages_without_loss(world: World, events_on: None) -> None:
    events = Events(world)
    cursor = (await events.poll())["cursor"]
    for index in range(5):
        completed(world, f"turn-{index}")
    seen: list[str] = []
    more = True
    while more:
        page = await events.poll(cursor, maxEvents=2)
        seen += [event["data"]["response_id"] for event in page["events"]]
        cursor, more = page["cursor"], page["hasMore"]
        assert len(page["events"]) <= 2
    assert seen == [f"turn-{index}" for index in range(5)]


async def test_concurrent_writers_get_distinct_positions(world: World, events_on: None) -> None:
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        # Every event is written twice, as two replicas would.
        list(pool.map(lambda index: completed(world, f"turn-{index % 20}"), range(40)))
    page = await Events(world).poll("0")
    assert len(page["events"]) == 20 and page["cursor"] == "20"
    assert len({event["eventId"] for event in page["events"]}) == 20


async def test_a_lost_cursor_is_truncated_not_an_error(world: World, events_on: None) -> None:
    events = Events(world)
    cursor = (await events.poll())["cursor"]
    completed(world, "old")
    with Session(get_or_create_engine(world.db_uri)) as session:
        session.execute(
            update(SqlChatAgentOutbox)
            .where(SqlChatAgentOutbox.event_type == "session.completed")
            .values(next_attempt_at=SqlChatAgentOutbox.next_attempt_at - RETENTION_US - 1)
        )
        session.commit()
    for index in range(100):
        completed(world, f"turn-{index}")
    page = await events.poll(cursor)
    assert page["truncated"] is True
    assert "old" not in [event["data"]["response_id"] for event in page["events"]]
    for lost in ("999999", "not-a-cursor", "", "9" * 40):
        page = await events.poll(lost)
        assert page["events"] == [] and page["truncated"] is True
        assert (await events.poll(page["cursor"]))["truncated"] is False


async def test_max_age_skips_old_events(world: World, events_on: None) -> None:
    events = Events(world)
    cursor = (await events.poll())["cursor"]
    completed(world, "old")
    with Session(get_or_create_engine(world.db_uri)) as session:
        session.execute(
            update(SqlChatAgentOutbox).values(
                created_at=SqlChatAgentOutbox.created_at - 60_000_000
            )
        )
        session.commit()
    completed(world, "new")
    page = await events.poll(cursor, maxAgeMs=30_000)
    assert [event["data"]["response_id"] for event in page["events"]] == ["new"]
    assert page["truncated"] is True
    assert (await events.poll(cursor, maxAgeMs=3_600_000))["truncated"] is False


async def test_events_missed_while_off_are_reported(
    world: World, events_on: None, config_file: Path
) -> None:
    events = Events(world)
    cursor = (await events.poll())["cursor"]
    for enabled, turn in (("false", "missed"), ("true", "after")):
        config_file.write_text(f"mcp_events:\n  enabled: {enabled}\n")
        mcp_events._enabled_cache = None
        completed(world, turn)
    page = await events.poll(cursor)
    assert [event["data"]["response_id"] for event in page["events"]] == ["after"]
    assert page["truncated"] is True
    assert (await events.poll(page["cursor"]))["truncated"] is False


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"name": "no.such.event"}, -32023),
        ({"name": "session.completed", "cursor": 5}, -32602),
        ({"name": "session.completed", "maxAgeMs": -1}, -32602),
        ({"name": "session.completed", "maxEvents": 0}, -32602),
        ({"name": "session.completed", "arguments": {"other": "x"}}, -32602),
        ({"name": "session.completed", "arguments": {"project_id": "nope"}}, -32602),
    ],
)
async def test_invalid_poll_parameters(
    world: World, events_on: None, params: dict[str, Any], code: int
) -> None:
    assert (await Events(world).error("events/poll", params))["code"] == code


# ── AC-EV-04: rights ─────────────────────────────────────────────────


async def test_a_scoped_bot_sees_only_its_project(world: World, events_on: None) -> None:
    bot = world.make_bot("scoped", callback=False)
    owner, scoped = Events(world), Events(world, token=bot.token)
    elsewhere = world.new_session(project_id=None)
    cursor = (await owner.poll())["cursor"]
    completed(world, "inside")
    completed(world, "outside", session_id=elsewhere)

    def turns(page: dict[str, Any]) -> list[str]:
        return [event["data"]["response_id"] for event in page["events"]]

    assert turns(await owner.poll(cursor)) == ["inside", "outside"]
    assert turns(await scoped.poll(cursor)) == ["inside"]
    named = {"project_id": world.project_id, "session_id": world.session_id}
    assert turns(await scoped.poll(cursor, arguments=named)) == ["inside"]


@pytest.mark.parametrize("method", ["events/poll", "events/subscribe"])
async def test_a_foreign_project_or_session_is_refused(
    world: World, events_on: None, method: str
) -> None:
    bot = world.make_bot("scoped", callback=False)
    foreign = world.new_session(project_id=None)
    for caller, arguments in (
        (Events(world, token=bot.token), {"project_id": uuid.uuid4().hex}),
        (Events(world, token=bot.token), {"session_id": foreign}),
        (Events(world, user=ANNA), {"project_id": world.project_id}),
        (Events(world, user=ANNA), {"session_id": world.session_id}),
        (Events(world, user=ANNA), {"session_id": uuid.uuid4().hex}),
    ):
        params = {"name": "session.completed", "arguments": arguments}
        if method == "events/subscribe":
            params["delivery"] = caller.webhook(9180)
        assert (await caller.error(method, params))["code"] == -32024
    assert world.receivers.requests[9180] == []


async def test_another_user_sees_nothing(world: World, events_on: None) -> None:
    anna = Events(world, user=ANNA)
    cursor = (await anna.poll())["cursor"]
    completed(world, "turn-1")
    assert (await anna.poll(cursor))["events"] == []


# ── New event types ──────────────────────────────────────────────────


async def test_provider_failover_is_recorded_when_applied(world: World, events_on: None) -> None:
    decision = {
        "router_source": "fallback",
        "applied": True,
        "from_target": "openai/model-a",
        "would_switch_to": "anthropic/model-b",
        "reason": "quota",
        "chain_id": "default",
        "decision_id": "decision-1",
    }
    events = Events(world)
    cursor = (await events.poll(name="provider.failover"))["cursor"]
    session_outbox.record_provider_failover(world.session_id, {**decision, "applied": False})
    session_outbox.record_provider_failover(world.session_id, {**decision, "router_source": "ai"})
    session_outbox.record_provider_failover(world.session_id, decision)
    (event,) = (await events.poll(cursor, name="provider.failover"))["events"]
    assert event["data"] == {
        "project_id": world.project_id,
        "session_id": world.session_id,
        "from_target": "openai/model-a",
        "to_target": "anthropic/model-b",
        "reason": "quota",
        "chain_id": "default",
    }


async def test_both_failover_paths_announce_the_move_once(
    world: World, events_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.fallback import parse_fallback
    from omnigent.runtime import get_caps
    from omnigent.server.model_availability import ProviderMonitor
    from omnigent.server.routes._sessions import helpers, orchestration
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    chain = [{"provider": "primary", "model": "small"}, {"provider": "reserve", "model": "large"}]
    config = {"enabled": True, "chains": {"economy": chain}}
    monitor = ProviderMonitor(parse_fallback(config, {"primary": set(), "reserve": set()}))
    monkeypatch.setattr(get_caps(), "provider_monitor", monitor)
    store = SqlAlchemyConversationStore(world.db_uri)
    moved = {
        "router_source": "fallback",
        "applied": True,
        "from_target": "primary/small",
        "would_switch_to": "reserve/large",
        "reason": "credit",
        "chain_id": "economy",
    }
    # The executor moved during the turn; the relay hands over its decision.
    orchestration._record_fallback_decision(
        store, world.session_id, {**moved, "decision_id": "relayed"}
    )
    # The server moved before the turn. The copy for a parent session is not a second move.
    for agent in (None, "worker"):
        await helpers._emit_server_routing_decision(
            world.session_id, store, "large", {**moved, "rationale": "r"}, agent=agent
        )
    page = await Events(world).poll("0", name="provider.failover")
    assert [event["data"]["to_target"] for event in page["events"]] == ["reserve/large"] * 2


async def test_new_types_reach_a_callback_only_when_named(world: World, events_on: None) -> None:
    default = world.make_bot("default-events")
    named = world.make_bot("named-events", events=("provider.failover",))
    session_outbox.record_provider_failover(
        world.session_id, {"router_source": "fallback", "applied": True, "decision_id": "d"}
    )
    assert world.deliveries(default) == []
    assert [row.event_type for row in world.deliveries(named)] == ["provider.failover"]
    assert set(OPT_IN_EVENTS).isdisjoint(bot_push.EVENT_TYPES)
    assert bot_push.CALLBACK_GUIDE["events"] == list(bot_push.EVENT_TYPES)


# ── AC-EV-07: redaction ──────────────────────────────────────────────


@pytest.mark.parametrize("definition", EVENT_DEFINITIONS, ids=lambda item: item.name)
async def test_payloads_hold_declared_fields_without_secrets(
    world: World, events_on: None, definition: Any
) -> None:
    secret = "sk-ant-api03-" + "a" * 40
    events = Events(world)
    cursor = (await events.poll(name=definition.name))["cursor"]
    data: dict[str, Any] = {
        key: {**dict.fromkeys(schema["properties"], f"token {secret}"), "message": "model text"}
        if "properties" in schema
        else f"token {secret}"
        for key, schema in definition.fields.items()
    }
    data |= {"text": "model text", "args_summary": {"command": secret}, "prompt": secret}
    data |= {"account_id": None} if "account_id" in definition.fields else {}
    mcp_events.record(
        event_type=definition.name,
        project_id=world.project_id,
        session_id=None if definition.name == "chat.mention" else world.session_id,
        data=data,
        dedupe_key="redaction",
        location=world.db_uri,
    )
    store = mcp_events.store_for(world.db_uri)
    assert store is not None
    page = store.read(definition.name, after=int(cursor), max_age_us=None, now_us=0, limit=5)
    (event,) = page.events
    allowed = set(definition.payload_schema()["properties"])
    assert set(event.data) <= allowed
    assert secret not in json.dumps(event.data)
    assert "model text" not in json.dumps(event.data)


async def test_observer_and_read_only_callers_may_poll_but_not_subscribe(
    world: World, events_on: None
) -> None:
    events = Events(world, path="/mcp?read_only=true")
    assert (await events.poll())["events"] == []
    listed = await events.result("events/list")
    assert {tuple(event["delivery"]) for event in listed["events"]} == {("poll",)}
    params = {"name": "session.completed", "delivery": events.webhook(9181)}
    assert (await events.error("events/subscribe", params))["code"] == -32024


async def test_the_endpoint_still_needs_a_valid_token(world: World, events_on: None) -> None:
    response = await Events(world, token="ogc_" + "x" * 40).post("events/list")
    assert response.status_code == 401
