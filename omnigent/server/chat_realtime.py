"""Fan-out of team-chat frames to each member's updates stream.

Frames flow through the existing ``WS /v1/sessions/updates`` push: the
route publishes a ``chat`` event to each eligible principal's
:mod:`omnigent.runtime.user_session_stream` channel, and the websocket
loop forwards it to the browser. A frame never carries a message body
(NFR-014) — the client fetches content over REST after receiving the
frame.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping

from omnigent.errors import OmnigentError
from omnigent.runtime import user_session_stream
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes._sessions.helpers import _discovery_key
from omnigent.stores.chat_store import ChatChannel, ChatMessage, ChatStore

_logger = logging.getLogger("omnigent.chat")


def publish_chat(principals: Iterable[str], frame: Mapping[str, object]) -> None:
    """Publish one chat frame to each principal's updates stream.

    :param principals: Principal ids the frame is delivered to. Members
        with no open stream simply drop the event.
    :param frame: Frame fields without ``type``; ``"chat"`` is added here.
    """
    payload = dict(frame)
    payload["type"] = "chat"
    for principal in principals:
        # The reserved local principal listens under the shared single-user
        # key or its own "local" key depending on the auth provider, so
        # publish to both; only one key has subscribers on a given server.
        if principal == RESERVED_USER_LOCAL:
            user_session_stream.publish(_discovery_key(RESERVED_USER_LOCAL), payload)
            user_session_stream.publish(_discovery_key(None), payload)
        else:
            user_session_stream.publish(_discovery_key(principal), payload)


def publish_read_updated(
    principal_id: str,
    *,
    channel_id: str,
    thread_root_id: str,
    created_at: int,
    message_id: str,
) -> None:
    """Tell the same principal that their read cursor moved (FR-009).

    The frame has no message body. Other principals are not recipients.
    """
    publish_chat(
        [principal_id],
        {
            "kind": "read.updated",
            "channel_id": channel_id,
            "thread_root_id": thread_root_id,
            "created_at": created_at,
            "id": message_id,
        },
    )


def publish_message_created(
    store: ChatStore,
    channel: ChatChannel,
    message: ChatMessage,
    *,
    agent_mentions: Collection[str] | None = None,
) -> None:
    """Announce a stored message to every member of its channel.

    The frame carries ``channel_id``, ``message_id``, ``thread_root_id``,
    ``created_at`` and ``author_id`` and no body (FR-014).

    :param agent_mentions: The mentioned agent principals when the store already
        resolved them; ``None`` resolves them from the body.
    """
    members = [member.principal_id for member in store.list_members(channel.id)]
    publish_chat(
        members,
        {
            "kind": "message.created",
            "channel_id": channel.id,
            "message_id": message.id,
            "thread_root_id": message.thread_root_id,
            "created_at": message.created_at,
            "author_id": message.author_id,
        },
    )
    _publish_mentions(store, channel, message, agent_mentions)


def _publish_mentions(
    store: ChatStore,
    channel: ChatChannel,
    message: ChatMessage,
    agent_mentions: Collection[str] | None,
) -> None:
    """Offer each mentioned person or bot that can read the channel a ``chat.mention``."""
    from omnigent.server import bot_push, mcp_events
    from omnigent.server.chat_access import require_read, resolve_agent_mentions
    from omnigent.server.chat_mentions import parse_mentions

    if not mcp_events.enabled():
        return
    tokens = parse_mentions(message.body)
    if agent_mentions is None:
        agent_mentions = resolve_agent_mentions(store, channel, tokens).principal_ids
    users = {token.target_id for token in tokens if token.kind == "user"}
    for principal_id in sorted({*users, *agent_mentions} - {message.author_id}):
        try:
            if principal_id not in agent_mentions:
                require_read(store, channel, principal_id)
            bot_push.publish(
                event_type=bot_push.CHAT_MENTION,
                project_id=None,
                session_id=None,
                data={
                    "message_id": message.id,
                    "channel_id": channel.id,
                    "thread_root_id": message.thread_root_id,
                    "author_kind": message.author_kind,
                },
                dedupe_key=f"mention:{message.id}",
                message=message.id,
                location=getattr(store, "storage_location", None),
                principal_id=principal_id,
            )
        except OmnigentError:
            continue  # not a member
        except Exception:  # the message is stored; the event is extra
            _logger.exception("Mention event for message %s failed", message.id)
