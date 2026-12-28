"""Weekly MCP feedback digest written to the owner's "MCP Feedback" Space, no model turn."""

from __future__ import annotations

from dataclasses import replace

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
