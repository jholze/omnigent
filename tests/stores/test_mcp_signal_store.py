"""mcp_tool_signals store: record, read per owner, daily feedback count, delivery, prune."""

from __future__ import annotations

from dataclasses import replace

from omnigent.stores.mcp_signal_store import (
    KIND_CALL_ERROR,
    KIND_DIGEST_DELIVERED,
    KIND_FEEDBACK,
    PART_SPACE,
    SOURCE_MCP_HTTP,
    SOURCE_SERVER,
    McpSignal,
    McpSignalStore,
)

_BASE = McpSignal(
    kind=KIND_CALL_ERROR,
    source=SOURCE_MCP_HTTP,
    tool="get_session",
    principal_kind="agent_account",
    owner_key="owner@example.com",
    account_id="acct-1",
    fingerprint="fp-1",
    created_at=1_000,
    error_code="not_found",
)


def test_records_and_lists_an_owner_signals_newest_first(db_uri: str) -> None:
    store = McpSignalStore(db_uri)
    store.record(_BASE)
    store.record(replace(_BASE, created_at=2_000, tool="send_message"))
    store.record(replace(_BASE, owner_key="other@example.com"))
    store.record(
        replace(_BASE, kind=KIND_DIGEST_DELIVERED, source=SOURCE_SERVER, created_at=3_000)
    )

    rows = store.list_since("owner@example.com", 0)

    assert [row.tool for row in rows] == ["send_message", "get_session"]
    assert rows[0].id
    assert store.list_since("owner@example.com", 1_500)[0].tool == "send_message"
    assert store.owners_since(0) == ["other@example.com", "owner@example.com"]


def test_counts_feedback_per_principal_since_a_time(db_uri: str) -> None:
    store = McpSignalStore(db_uri)
    feedback = replace(_BASE, kind=KIND_FEEDBACK, severity="high")
    store.record(feedback)
    store.record(replace(feedback, created_at=5_000))
    store.record(replace(feedback, account_id="acct-2", created_at=5_000))
    store.record(replace(feedback, principal_kind="user", account_id=None, created_at=5_000))

    assert store.count_feedback_since("agent_account", "owner@example.com", "acct-1", 0) == 2
    assert store.count_feedback_since("agent_account", "owner@example.com", "acct-1", 4_000) == 1
    assert store.count_feedback_since("user", "owner@example.com", None, 0) == 1


def test_last_delivery_and_prune(db_uri: str) -> None:
    store = McpSignalStore(db_uri)
    assert store.last_delivery("owner@example.com") is None
    store.record(_BASE)
    assert store.claim_delivery("owner@example.com", "2026-W50", 7_000) is not None
    # One finished target is not yet a delivery.
    assert not store.has_delivery("owner@example.com", "2026-W51", PART_SPACE)
    store.claim_delivery("owner@example.com", "2026-W51", 7_500, part=PART_SPACE)
    assert store.has_delivery("owner@example.com", "2026-W51", PART_SPACE)
    store.record(replace(_BASE, created_at=9_000))

    assert store.last_delivery("owner@example.com") == 7_000
    assert store.prune(8_000) == 3
    assert [row.created_at for row in store.list_since("owner@example.com", 0)] == [9_000]
    assert store.last_delivery("owner@example.com") is None
