"""Agent mentions through MCP ``chat_post``: resolution, delivery, storage and warnings."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import jsonschema
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlChatMention
from omnigent.db.utils import get_or_create_engine
from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore
from tests.server.auto_approvals.testkit import Bot, World
from tests.server.chat_testkit import (
    JENS,
    channel_id,
    headers_for,
    rpc,
    tool_payload,
    tool_result,
    tools_call,
)

pytestmark = pytest.mark.asyncio

MISSING = "<@agent_account:missing-347>"


def _bare(bot: Bot) -> str:
    return f"<@agent_account:{bot.account_id}>"


def _principal(bot: Bot) -> str:
    return f"<@agent_account:agent:{bot.account_id}>"


@dataclass
class Billing:
    """Author and member share ``#billing``; outsider is subscribed but not in it."""

    world: World
    channel: str
    author: Bot
    member: Bot
    outsider: Bot

    async def post(self, body: str, **extra: Any) -> dict[str, Any]:
        arguments = {"channel": "#billing", "body": body, "confirm": True, **extra}
        return tool_payload(
            await tools_call(self.world.client, "chat_post", arguments, token=self.author.token)
        )

    async def callbacks(self, bot: Bot, posted: dict[str, Any]) -> int:
        """Count the ``chat.mention`` callbacks *bot* got for the posted message."""
        await self.world.deliver()
        assert bot.port is not None
        bodies = [
            json.loads(request.content)
            for request in self.world.receivers.events(bot.port, "chat.mention")
        ]
        message_id = posted["message"]["message_id"]
        return sum(body["data"]["message_id"] == message_id for body in bodies)

    def stored(self, posted: dict[str, Any]) -> list[tuple[str, str]]:
        with Session(get_or_create_engine(self.world.db_uri)) as session:
            rows = session.execute(
                select(SqlChatMention.target_kind, SqlChatMention.target_id).where(
                    SqlChatMention.message_id == posted["message"]["message_id"]
                )
            )
            return [(kind, target) for kind, target in rows]


@pytest_asyncio.fixture()
async def billing(world: World, events_on: None) -> Billing:
    channel = await channel_id(world.client, JENS, "billing")
    author, member, outsider = (
        world.make_bot(handle, events=("chat.mention",))
        for handle in ("author", "member", "outsider")
    )
    store = SqlAlchemyChatStore(world.db_uri)
    for bot in (author, member):
        store.add_member(channel, f"agent:{bot.account_id}")
    return Billing(world, channel, author, member, outsider)


@pytest.mark.parametrize("spell", [_bare, _principal], ids=["ac-1-bare", "ac-2-principal"])
async def test_each_spelling_delivers_one_mention(billing: Billing, spell: Any) -> None:
    body = f"{spell(billing.member)} hello"
    posted = await billing.post(body)
    assert "warnings" not in posted
    assert await billing.callbacks(billing.member, posted) == 1
    page = SqlAlchemyChatStore(billing.world.db_uri).list_messages(billing.channel)
    assert [message.body for message in page.items] == [body]


async def test_ac_3_repeated_mentions_deliver_once(billing: Billing) -> None:
    bare, principal = _bare(billing.member), _principal(billing.member)
    for body in (f"{bare} {principal}", f"{principal} {bare}", f"{bare} {bare}"):
        posted = await billing.post(body)
        assert await billing.callbacks(billing.member, posted) == 1, body


async def test_ac_4_unresolved_mentions_are_returned_as_warnings(billing: Billing) -> None:
    outsider = _principal(billing.outsider)
    posted = await billing.post(f"{_bare(billing.member)} {MISSING} {MISSING} {outsider}")
    assert posted["warnings"] == [MISSING, outsider]
    listed = await rpc(
        billing.world.client, "tools/list", token=billing.author.token, protocol="2025-11-25"
    )
    (tool,) = (t for t in tool_result(listed)["tools"] if t["name"] == "chat_post")
    jsonschema.validate(posted, tool["outputSchema"])
    assert tool["outputSchema"]["oneOf"][0]["properties"]["warnings"]["type"] == "array"


async def test_ac_5_a_mention_grants_no_channel_access(billing: Billing) -> None:
    async def assert_denied() -> None:
        # Bot tokens reach chat only through /mcp, so use the header identity of the bot.
        response = await billing.world.client.get(
            f"/v1/chat/channels/{billing.channel}/messages",
            headers=headers_for(f"agent:{billing.outsider.account_id}"),
        )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "not_a_member"

    await assert_denied()
    for spell in (_bare, _principal):
        await billing.post(f"{spell(billing.outsider)} hello")
        await assert_denied()


async def test_ac_6_the_described_template_resolves(billing: Billing) -> None:
    listed = await rpc(
        billing.world.client, "tools/list", token=billing.author.token, protocol="2025-11-25"
    )
    (tool,) = (t for t in tool_result(listed)["tools"] if t["name"] == "chat_post")
    template = re.search(r"<@agent_account:(\w+)>", tool["description"])
    assert template is not None, tool["description"]
    posted = await billing.post(template[0].replace(template[1], billing.member.account_id))
    assert await billing.callbacks(billing.member, posted) == 1


async def test_ac_7_only_the_canonical_readable_target_is_stored(billing: Billing) -> None:
    member = billing.member
    expected = [("agent_account", f"agent:{member.account_id}")]
    mixed = f"{_bare(member)} {_principal(member)} {_principal(billing.outsider)} {MISSING}"
    assert billing.stored(await billing.post(mixed)) == expected
    assert billing.stored(await billing.post(_bare(member))) == expected


@pytest.mark.parametrize("spell", [_bare, _principal])
async def test_ac_8_an_account_without_access_gets_no_callback(
    billing: Billing, spell: Any
) -> None:
    posted = await billing.post(f"{spell(billing.outsider)} {_principal(billing.member)}")
    assert await billing.callbacks(billing.member, posted) == 1
    assert await billing.callbacks(billing.outsider, posted) == 0


async def test_a_revoked_account_is_unresolved_like_a_missing_one(billing: Billing) -> None:
    SqlAlchemyChatStore(billing.world.db_uri).revoke_agent_account(billing.member.account_id, JENS)
    posted = await billing.post(f"{_bare(billing.member)} {MISSING}")
    assert posted["warnings"] == [_bare(billing.member), MISSING]
    assert billing.stored(posted) == []
    assert await billing.callbacks(billing.member, posted) == 0


async def test_self_mentions_notify_nobody_and_do_not_warn(billing: Billing) -> None:
    posted = await billing.post(f"{_bare(billing.author)} {_principal(billing.author)}")
    assert "warnings" not in posted
    assert await billing.callbacks(billing.author, posted) == 0


async def test_malformed_tokens_are_plain_text(billing: Billing) -> None:
    posted = await billing.post("<@agent_account:> <@agent_account:unfinished")
    assert "warnings" not in posted
    assert billing.stored(posted) == []


async def test_a_replay_repeats_the_warning_but_not_the_mention(billing: Billing) -> None:
    body = f"{_bare(billing.member)} {MISSING}"
    first = await billing.post(body, client_id="replay-1")
    second = await billing.post(body, client_id="replay-1")
    assert second == {**first, "deduplicated": True}
    assert second["warnings"] == [MISSING]
    assert await billing.callbacks(billing.member, first) == 1
