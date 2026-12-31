"""Weekly MCP feedback digest written to the owner's "MCP Feedback" Space, no model turn."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from omnigent.server.mcp_feedback_digest import (
    SPACE_NAME,
    DeliveryTargets,
    deliver_due_digests,
)
from omnigent.stores.mcp_signal_store import (
    KIND_CALL_ERROR,
    SOURCE_MCP_HTTP,
    McpSignal,
    McpSignalStore,
)
from tests.spaces.conftest import Fixture, person

_OWNER = person(1)
_SIGNAL = McpSignal(
    kind=KIND_CALL_ERROR,
    source=SOURCE_MCP_HTTP,
    tool="send_message",
    principal_kind="agent_account",
    owner_key=_OWNER,
    account_id="acct-1",
    fingerprint="fp-1",
    created_at=1_000,
    error_code="invalid_arguments",
    error_template="<script>alert(1)</script> confirm must be a boolean",
)


def test_digest_is_published_to_one_space_reused_every_week(spaces: Fixture, db_uri: str) -> None:
    """AC-8: the job creates the Space once, publishes a revision per delivery, escapes text."""
    store = McpSignalStore(db_uri)
    store.record(_SIGNAL)
    targets = DeliveryTargets(
        space_store=spaces.store, space_access=spaces.access, spaces_available=lambda: True
    )

    assert deliver_due_digests(store, None, targets, now=2_000) == [_OWNER]
    store.record(replace(_SIGNAL, created_at=2_000 + 7 * 86_400 - 10))
    assert deliver_due_digests(store, None, targets, now=2_000 + 7 * 86_400) == [_OWNER]

    owned = spaces.service(1).list_owned()["items"]
    assert [space["name"] for space in owned] == [SPACE_NAME]
    revision = spaces.service(1).get_revision(owned[0]["id"])
    page = revision["html"]
    assert "send_message" in page and "Fix:" in page
    assert "<script>alert(1)</script>" not in page
    assert spaces.service(2).list_owned()["items"] == []


class _Inbox:
    """Refuses cards until it is repaired."""

    def __init__(self) -> None:
        self.broken = True
        self.cards: list[Any] = []

    def create(self, item: Any) -> Any:
        if self.broken:
            raise RuntimeError("inbox down")
        self.cards.append(item)
        return item


def test_a_retry_for_a_failing_inbox_publishes_no_further_revision(
    spaces: Fixture, db_uri: str
) -> None:
    """AC-8: the digest counts as delivered only with both, and the Space gets it once."""
    store = McpSignalStore(db_uri)
    store.record(_SIGNAL)
    session = SimpleNamespace(id="s-1", updated_at=0, agent_id="a-1")
    conversations = SimpleNamespace(
        list_conversations=lambda **_filters: SimpleNamespace(data=[session]),
        list_items=lambda _session_id, **_filters: SimpleNamespace(data=[]),
    )
    inbox = _Inbox()
    targets = DeliveryTargets(
        space_store=spaces.store,
        space_access=spaces.access,
        spaces_available=lambda: True,
        inbox_item_store=inbox,
        inbox_available=lambda: True,
    )

    assert deliver_due_digests(store, conversations, targets, now=2_000) == []
    (space,) = spaces.service(1).list_owned()["items"]
    published = spaces.service(1).get_revision(space["id"])["revision_id"]
    assert deliver_due_digests(store, conversations, targets, now=5_600) == []
    assert store.last_delivery(_OWNER) is None
    inbox.broken = False
    assert deliver_due_digests(store, conversations, targets, now=9_200) == [_OWNER]

    assert spaces.service(1).get_revision(space["id"])["revision_id"] == published
    assert len(inbox.cards) == 1
    assert store.last_delivery(_OWNER) == 9_200


def test_digest_skips_shared_space(spaces: Fixture, db_uri: str) -> None:
    from omnigent.spaces.access import FULL_ACCESS

    service = spaces.service(1)
    space = service.create(SPACE_NAME)
    spaces.access.share(space, 2, FULL_ACCESS)
    store = McpSignalStore(db_uri)
    store.record(_SIGNAL)
    targets = DeliveryTargets(
        space_store=spaces.store, space_access=spaces.access, spaces_available=lambda: True
    )
    assert deliver_due_digests(store, None, targets, now=2000) == []
    assert service.get(space["id"])["published_revision"] is None
