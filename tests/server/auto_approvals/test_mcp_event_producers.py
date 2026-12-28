"""``chat.mention`` and ``ci.pr_checks_settled``, from their source to the log."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from omnigent.server import pull_request_checks
from omnigent.server.chat_realtime import publish_message_created
from omnigent.server.pull_request_checks import PullRequestChecks
from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore
from tests.server.auto_approvals.mcp_events_kit import Events
from tests.server.auto_approvals.testkit import Bot, World
from tests.server.chat_testkit import ANNA, JENS

pytestmark = pytest.mark.asyncio

URL = "https://github.com/example/one/pull/42"


def _mention(world: World, body: str, *bots: Bot) -> str:
    """Post *body* as Jens in a DM with *bots*."""
    store = SqlAlchemyChatStore(world.db_uri)
    channel = store.get_or_create_dm([JENS, *(f"agent:{bot.account_id}" for bot in bots)]).channel
    assert channel is not None
    message = store.post_message(channel.id, JENS, body, author_kind="user").message
    assert message is not None
    publish_message_created(store, channel, message)
    return message.id


async def test_a_mention_is_only_for_the_mentioned_principal(
    world: World, events_on: None
) -> None:
    named = world.make_bot("named", events=("chat.mention",))
    default = world.make_bot("default")
    message_id = _mention(
        world,
        f"<@agent_account:agent:{named.account_id}> <@user:{ANNA}> please look: secret text",
        named,
        default,
    )
    (event,) = (await Events(world, token=named.token).poll("0", name="chat.mention"))["events"]
    assert event["data"]["message_id"] == message_id
    assert "secret text" not in str(event)
    for other in (Events(world, token=default.token), Events(world), Events(world, user=ANNA)):
        assert (await other.poll("0", name="chat.mention"))["events"] == []
    assert [row.event_type for row in world.deliveries(named)] == ["chat.mention"]
    assert world.deliveries(default) == []


def _info(head: str = "a" * 40, *, state: str = "OPEN", **checks: int) -> dict[str, Any]:
    counts = {"passing": 0, "failing": 0, "pending": 0, "cancelled": 0, "skipped": 0, **checks}
    return {
        "selected_pr_url": URL,
        "pr": {
            "number": 42,
            "state": state,
            "head_sha": head,
            "checks_supported": True,
            "checks": {**counts, "total": sum(counts.values()), "runs": []},
        },
    }


async def _settled(world: World) -> list[dict[str, Any]]:
    page = await Events(world).poll("0", name="ci.pr_checks_settled")
    return [event["data"] for event in page["events"]]


async def test_pending_checks_are_read_again_until_final(
    world: World, events_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pull_request_checks, "_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(pull_request_checks, "_CONFIRM_SECONDS", 0.005)
    reads = [
        _info(passing=1, pending=2),
        _info(passing=1),  # the others are not registered for a moment
        _info(passing=2, pending=1),
        _info(passing=2, skipped=1, failing=1),
        _info(passing=2, skipped=1, failing=1),
    ]
    done = asyncio.Event()

    async def refresh(session_id: str) -> None:
        await watcher.observe(session_id, reads.pop(0))
        if not reads:
            done.set()

    watcher = PullRequestChecks(refresh)
    await refresh(world.session_id)
    await asyncio.wait_for(done.wait(), 20)
    (event,) = await _settled(world)
    assert event["conclusion"] == "failure" and event["head_sha"] == "a" * 40
    assert (event["passing"], event["failing"], event["total"]) == (2, 1, 4)
    assert event["pull_request_url"] == URL
    # Looking at the same result again starts no work.
    await watcher.observe(world.session_id, _info(passing=2, skipped=1, failing=1))
    assert not watcher._watches
    await watcher.aclose()


@pytest.mark.parametrize(
    "info",
    [
        _info(state="MERGED", passing=1),
        {"selected_pr_url": URL, "pr": None},
        {**_info(passing=1), "pr": {**_info(passing=1)["pr"], "checks_supported": False}},
    ],
    ids=["merged", "no-pull-request", "checks-unsupported"],
)
async def test_reads_without_open_checks_are_ignored(
    world: World, events_on: None, info: dict[str, Any]
) -> None:
    async def refresh(_session_id: str) -> None:
        raise AssertionError("nothing to read again")

    watcher = PullRequestChecks(refresh)
    await watcher.observe(world.session_id, info)
    assert not watcher._watches and not watcher._tasks


async def test_nothing_is_watched_while_off(world: World) -> None:
    async def refresh(_session_id: str) -> None:
        raise AssertionError("off")

    watcher = PullRequestChecks(refresh)
    await watcher.observe(world.session_id, _info(pending=1))
    assert not watcher._watches and not watcher._tasks
