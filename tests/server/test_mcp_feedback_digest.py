"""MCP feedback: scrubbing, dry-run detection, digest ranking, sys_* mining, weekly delivery."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.harnesses.claude_native.bridge import read_transcript_items_since
from omnigent.harnesses.opencode_native.forwarder import opencode_tool_content_text
from omnigent.inner.executor import ToolCallComplete, ToolCallStatus
from omnigent.runtime.harnesses import _executor_adapter
from omnigent.server import mcp_feedback
from omnigent.server import mcp_feedback_digest as digest_module
from omnigent.server.mcp_feedback import (
    DryRunTracker,
    SignalCaller,
    WriteThrottle,
    argument_names,
    dry_run_tracker,
    flush_dry_runs,
    observe_call,
    sys_tool_name,
    with_intent,
)
from omnigent.server.mcp_feedback_digest import (
    UNCLASSIFIED,
    DeliveryTargets,
    build_digest,
    deliver_due_digests,
    digest_html,
    digest_markdown,
    mine_sys_tool_errors,
    owner_digest,
    sys_error_signal,
)
from omnigent.server.mcp_feedback_scrub import scrub_text
from omnigent.stores.mcp_signal_store import (
    KIND_CALL_ERROR,
    KIND_DRY_RUN_ONLY,
    KIND_FEEDBACK,
    SOURCE_MCP_HTTP,
    McpSignal,
    McpSignalStore,
)

_OWNER = "owner@example.com"
_CALLER = SignalCaller("agent_account", _OWNER, "acct-1")
_SIGNAL = McpSignal(
    kind=KIND_CALL_ERROR,
    source=SOURCE_MCP_HTTP,
    tool="get_session",
    principal_kind="agent_account",
    owner_key=_OWNER,
    account_id="acct-1",
    fingerprint="fp-not-found",
    created_at=1_000,
    error_code="not_found",
    error_template="session <id> not found",
)


@pytest.mark.parametrize(
    ("raw", "planted"),
    [
        ("Authorization: Bearer ogc_abcDEF123456789xyz failed", "ogc_abcDEF123456789xyz"),
        ("api_key=sk-live1234567890abcdef rejected", "sk-live1234567890abcdef"),
        ("mail jens.doe@example.com about it", "jens.doe@example.com"),
        ("wrote /Users/someone/private/notes.txt", "/Users/someone/private"),
        ("GET https://example.com/cb?token=s3cr3t&x=1", "s3cr3t"),
        ("session 9f1c2b3a-4d5e-4f60-8a7b-1c2d3e4f5a6b gone", "9f1c2b3a-4d5e"),
        ("order 123456789 failed", "123456789"),
    ],
)
def test_scrub_text_removes_secrets_ids_and_personal_data(raw: str, planted: str) -> None:
    scrubbed = scrub_text(raw, 300)
    assert scrubbed is not None
    assert planted not in scrubbed


@pytest.mark.parametrize("at", ["@", "%40"])
@pytest.mark.parametrize(
    "domain",
    [
        "a" * 40 + ".example.com",
        "mail." + "a1" * 20 + ".example.com",
        "0123456789abcdef" * 3 + ".example.com",
        "a-b_" * 12 + "x.example.com",
        "MailServerDepartmentGermanyBerlin01.example.com",
        "sk-marketing-department-germany-berlin.example.com",
        "2024-marketing-department-germany-berlin.example.com",
        "eu." + "a" * 40 + "." + "b" * 40 + ".example.com",
    ],
)
def test_scrub_text_removes_an_email_with_a_long_domain_label(domain: str, at: str) -> None:
    scrubbed = scrub_text(f"Mail an max.muster{at}{domain} bitte", 300)
    assert scrubbed == "Mail an <email> bitte"


@pytest.mark.parametrize("at", ["@", "%40"])
@pytest.mark.parametrize("local", ["petra." + "m" * 40, '"petra falke"'])
def test_scrub_text_removes_an_email_with_an_unusual_local_part(local: str, at: str) -> None:
    scrubbed = scrub_text(f"Mail an {local}{at}{'a' * 40}.example.com bitte", 300)
    assert scrubbed == "Mail an <email> bitte"


def test_scrub_text_caps_length_and_drops_non_strings() -> None:
    assert scrub_text(None, 10) is None
    assert scrub_text(42, 10) is None
    capped = scrub_text("word " * 100, 20)
    assert capped is not None and len(capped) == 20 and capped.endswith("…")


def test_argument_names_keep_names_only_and_skip_intent() -> None:
    declared = frozenset({"title", "confirm"})
    assert argument_names({"title": "secret title", "confirm": True, "intent": "x"}, declared) == (
        "confirm,title"
    )
    assert argument_names({"title": "x", "made-up": 1}, declared) == "<unknown>,title"
    assert argument_names({"title": "x"}, None) == "<unknown>"
    assert argument_names({}, declared) is None


def test_with_intent_adds_the_optional_field_without_touching_the_input() -> None:
    tools = [{"name": "t", "inputSchema": {"type": "object", "properties": {"a": {}}}}]
    updated = with_intent(tools)
    assert set(updated[0]["inputSchema"]["properties"]) == {"a", "intent"}
    assert "intent" not in tools[0]["inputSchema"]["properties"]
    assert "intent" not in updated[0]["inputSchema"].get("required", [])


def test_dry_run_tracker_expires_unconfirmed_and_clears_confirmed() -> None:
    tracker = DryRunTracker(window_s=600)
    pending = replace(_SIGNAL, kind=KIND_DRY_RUN_ONLY, tool="create_session")
    tracker.note(_CALLER, "create_session", pending)
    tracker.note(_CALLER, "send_message", replace(pending, tool="send_message"))
    tracker.confirm(_CALLER, "send_message", 1_000 + 10)

    assert tracker.expired(1_000 + 599) == []
    assert [signal.tool for signal in tracker.expired(1_000 + 600)] == ["create_session"]
    assert tracker.expired(10_000) == []


@pytest.mark.asyncio
async def test_observe_call_writes_errors_and_expired_dry_runs(db_uri: str) -> None:
    """AC-3, AC-4: a failed call writes a row; a dry run without confirm writes one later."""
    state = SimpleNamespace(mcp_signal_store=McpSignalStore(db_uri))

    async def observe(tool: str, outcome: str, confirm: bool, now: int, **extra: Any) -> None:
        await observe_call(
            state,
            _CALLER,
            tool=tool,
            args={"session_id": "abc", "title": "private words", **extra},
            intent="look up the session private  words",
            outcome=outcome,
            error_code="not_found" if outcome == "error" else None,
            error_message="session abc not found" if outcome == "error" else None,
            confirm=confirm,
            declared_args=(
                frozenset({"session_id", "title", "confirm"})
                if tool in {"create_session", "send_message"}
                else frozenset({"session_id", "title"})
            ),
            now=now,
        )

    await observe("get_session", "error", False, 1_000)
    await observe("health", "ok", False, 1_000)
    await observe("create_session", "ok", False, 1_000)
    await observe("send_message", "ok", False, 1_000)
    await observe("send_message", "ok", True, 1_100)
    assert [row.kind for row in state.mcp_signal_store.list_since(_OWNER, 0)] == [KIND_CALL_ERROR]

    await observe("get_session", "ok", False, 1_000 + 601)
    rows = state.mcp_signal_store.list_since(_OWNER, 0)

    assert sorted((row.kind, row.tool) for row in rows) == [
        (KIND_CALL_ERROR, "get_session"),
        (KIND_DRY_RUN_ONLY, "create_session"),
    ]
    error = next(row for row in rows if row.kind == KIND_CALL_ERROR)
    assert error.intent == "look up the session <value>"
    assert error.arg_keys == "session_id,title"
    assert error.error_code == "not_found"
    assert "private words" not in json.dumps([row.__dict__ for row in rows])


async def _repeat_dry_run(state: Any, count: int, every: int, confirm_at: int | None) -> int:
    """Dry runs from second 0 on, then maybe a confirm; returns the time of the last call."""
    times = [(second * every, False) for second in range(count)]
    if confirm_at is not None:
        times.append((confirm_at, True))
    for now, confirm in times:
        await observe_call(
            state,
            _CALLER,
            tool="stop_session",
            args={},
            intent=None,
            outcome="ok",
            error_code=None,
            error_message=None,
            confirm=confirm,
            declared_args=frozenset({"confirm"}),
            now=now,
        )
    return times[-1][0]


@pytest.mark.asyncio
async def test_a_loop_of_dry_runs_is_stored_while_it_runs(db_uri: str) -> None:
    """AC-4: a repeated dry run does not restart the 10 minutes of the earlier ones."""
    state = SimpleNamespace(mcp_signal_store=McpSignalStore(db_uri))
    last = await _repeat_dry_run(state, count=20, every=540, confirm_at=None)

    stored = [row.created_at for row in state.mcp_signal_store.list_since(_OWNER, 0)]
    # All but the last two, whose 10 minutes are not over.
    assert sorted(stored) == [540 * index for index in range(18)]
    await flush_dry_runs(state, now=last + 600)
    assert len(state.mcp_signal_store.list_since(_OWNER, 0)) == 20


@pytest.mark.asyncio
async def test_a_late_confirm_clears_only_dry_runs_of_the_last_ten_minutes(db_uri: str) -> None:
    """AC-4: 20 dry runs, one every 5 minutes, and a confirm one minute after the last."""
    state = SimpleNamespace(mcp_signal_store=McpSignalStore(db_uri))
    last = await _repeat_dry_run(state, count=20, every=300, confirm_at=19 * 300 + 60)

    await flush_dry_runs(state, now=last + 10_000)
    stored = sorted(row.created_at for row in state.mcp_signal_store.list_since(_OWNER, 0))
    assert stored == [300 * index for index in range(18)]


class _FlakyStore:
    """Refuses inserts of one tool, or all while ``down``."""

    def __init__(self) -> None:
        self.refused = "bad_tool"
        self.down = False
        self.tools: list[str] = []

    def record(self, signal: McpSignal) -> str:
        if self.down or signal.tool == self.refused:
            raise RuntimeError("insert failed")
        self.tools.append(signal.tool)
        return "id"


@pytest.mark.asyncio
async def test_a_failed_insert_loses_no_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FlakyStore()
    state = SimpleNamespace(mcp_signal_store=store)
    tracker = dry_run_tracker(state)
    for tool in ("bad_tool", "first", "second"):
        tracker.note(_CALLER, tool, replace(_SIGNAL, tool=tool, created_at=0))

    await flush_dry_runs(state, now=600)
    assert store.tools == []
    tracker.confirm(_CALLER, "first", 601)  # too late, also after a failed insert
    await flush_dry_runs(state, now=602)
    assert store.tools == ["first", "second"]
    store.refused = ""
    await flush_dry_runs(state, now=603)
    assert store.tools == ["first", "second", "bad_tool"]

    monkeypatch.setattr(mcp_feedback, "MAX_PENDING_DRY_RUNS", 3)
    store.down = True
    for second in range(10):
        tracker.note(_CALLER, "stop_session", replace(_SIGNAL, created_at=second))
        await flush_dry_runs(state, now=10_000)
    assert len(tracker.expired(20_000)) == 3  # bounded while the database is gone


@pytest.mark.asyncio
async def test_observe_call_never_raises_when_the_store_fails() -> None:
    class Broken:
        def record(self, signal: McpSignal) -> str:
            raise RuntimeError("database is gone")

    state = SimpleNamespace(mcp_signal_store=Broken())
    await observe_call(
        state,
        _CALLER,
        tool="get_session",
        args={},
        intent=None,
        outcome="error",
        error_code="internal",
        error_message="RuntimeError",
        confirm=False,
        declared_args=frozenset(),
    )


def test_build_digest_ranks_by_weight_and_hints_each_group() -> None:
    """AC-6: grouped by fingerprint, weighted, sampled, with a fix hint per group."""
    signals = [
        *(replace(_SIGNAL, created_at=1_000 + n) for n in range(3)),
        replace(
            _SIGNAL,
            kind=KIND_FEEDBACK,
            tool="create_session",
            fingerprint="fp-feedback",
            error_code=None,
            error_template=None,
            severity="blocker",
            tried="seed a session",
            happened="message never ran",
        ),
        replace(
            _SIGNAL,
            kind=KIND_DRY_RUN_ONLY,
            tool="stop_session",
            fingerprint="fp-dry",
            error_code="dry_run_only",
            account_id="acct-2",
        ),
        replace(_SIGNAL, tool="list_hosts", fingerprint="fp-odd", error_code="weird"),
    ]

    digest = build_digest(signals, now=9_999, days=7)

    assert digest["total_signals"] == 6
    assert [group["tool"] for group in digest["groups"]] == [
        "create_session",
        "get_session",
        "stop_session",
        "list_hosts",
    ]
    top = digest["groups"][0]
    assert top["rule"] == "create_session_seed_message"
    assert "send_message" in top["fix_hint"]
    not_found = digest["groups"][1]
    assert not_found["count"] == 3
    assert not_found["weight"] == 3
    assert not_found["first_seen"] == 1_000 and not_found["last_seen"] == 1_002
    assert len(not_found["samples"]) == 2
    assert not_found["rule"] == "not_found"
    assert digest["groups"][2]["rule"] == "dry_run_only"
    assert "confirm" in digest["groups"][2]["fix_hint"]
    assert digest["groups"][3]["fix_hint"] == UNCLASSIFIED


@pytest.mark.parametrize(
    ("code", "rule"),
    [
        ("unknown_tool", "unknown_tool"),
        ("toolset_not_enabled", "tool_not_allowed"),
        ("read_only_mode", "tool_not_allowed"),
        ("turn_failed", "turn_failed"),
        ("rate_limited", "rate_limited"),
        ("internal", "internal"),
    ],
)
def test_error_codes_of_the_endpoint_have_a_hint(code: str, rule: str) -> None:
    signal = replace(_SIGNAL, error_code=code, error_template=None)
    (group,) = build_digest([signal], now=9_999, days=7)["groups"]
    assert group["rule"] == rule
    assert group["fix_hint"] != UNCLASSIFIED


def test_build_digest_keeps_the_top_groups_only() -> None:
    signals = [replace(_SIGNAL, fingerprint=f"fp-{n}", tool=f"tool_{n}") for n in range(15)]
    assert len(build_digest(signals, now=0, days=7)["groups"]) == 10


@dataclass
class _Page:
    data: list[Any]


@dataclass
class _FakeConversations:
    """Two sessions: one with a sys_* error, one too old to read."""

    conversations: list[Any] = field(default_factory=list)
    items: dict[tuple[str, str], list[Any]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def list_conversations(self, **kwargs: Any) -> _Page:
        self.calls.append(f"list:{kwargs['owned_by']}:{kwargs['sort_by']}")
        return _Page(self.conversations)

    def list_items(self, conversation_id: str, **kwargs: Any) -> _Page:
        return _Page(self.items.get((conversation_id, kwargs["type"]), []))


def _item(created_at: int, **data: Any) -> Any:
    return SimpleNamespace(created_at=created_at, data=SimpleNamespace(**data))


def test_mine_sys_tool_errors_reads_error_outputs_of_owned_sessions() -> None:
    """AC-5: stored {"error": ...} outputs of sys_* tools become call_error signals."""
    store = _FakeConversations(
        conversations=[
            SimpleNamespace(id="s-new", updated_at=5_000, agent_id="a-1"),
            SimpleNamespace(id="s-old", updated_at=100, agent_id="a-1"),
        ],
        items={
            ("s-new", "function_call"): [
                _item(4_000, call_id="c1", name="sys_session_send"),
                _item(4_000, call_id="c2", name="sys_session_list"),
                _item(4_000, call_id="c3", name="web_search"),
            ],
            ("s-new", "function_call_output"): [
                _item(
                    4_001,
                    call_id="c1",
                    output=json.dumps({"error": "session sk-abc1234567890xyz buffered"}),
                ),
                _item(4_001, call_id="c2", output=json.dumps({"data": []})),
                _item(4_001, call_id="c3", output=json.dumps({"error": "not ours"})),
            ],
            ("s-old", "function_call"): [_item(50, call_id="c9", name="sys_session_send")],
            ("s-old", "function_call_output"): [
                _item(50, call_id="c9", output=json.dumps({"error": "old"}))
            ],
        },
    )

    mined = mine_sys_tool_errors(store, _OWNER, since=1_000)

    assert store.calls == [f"list:{_OWNER}:updated_at"]
    assert [(signal.tool, signal.session_id) for signal in mined] == [
        ("sys_session_send", "s-new")
    ]
    assert mined[0].error_template is not None
    assert "sk-abc1234567890xyz" not in mined[0].error_template
    assert build_digest(mined, now=5_000, days=7)["groups"][0]["rule"] == "buffered_send"


@pytest.mark.parametrize(
    "age,with_intent,expected", [(-1, True, 2), (45, True, 2), (300, True, 3), (0, False, 3)]
)
def test_a_failure_recorded_with_its_intent_is_counted_once(
    db_uri: str, age: int, with_intent: bool, expected: int
) -> None:
    """A stored failure replaces its mined twin; the others of that kind still count."""
    now = int(time.time())
    arguments = {"title": "x", "intent": "rename 'x' now"}
    if not with_intent:
        arguments.pop("intent")
    names = ("c1", "c2")
    conversations = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=now, agent_id="a-1")],
        items={
            ("s-1", "function_call"): [
                _item(
                    now - 60,
                    call_id=call,
                    name="sys_session_rename",
                    arguments=json.dumps(arguments),
                )
                for call in names
            ],
            ("s-1", "function_call_output"): [
                _item(now, call_id=call, output=json.dumps({"error": "title x is taken"}))
                for call in names
            ],
        },
    )
    store = McpSignalStore(db_uri)
    store.record(
        sys_error_signal(
            tool="sys_session_rename",
            error="title x is taken",
            argument_values=["x"],
            owner_key=_OWNER,
            session_id="s-1",
            agent_id="a-1",
            created_at=now - age,
            intent="name it after the ticket",
        )
    )

    digest = owner_digest(store, conversations, _OWNER, days=7, now=now + 1)

    (group,) = digest["groups"]
    assert (group["count"], group["source"], group["agents"]) == (expected, "sys_tool", ["a-1"])
    assert group["last_seen"] == max(now, now - age)
    if age <= 0:
        assert any(
            sample.get("intent") == "name it after the ticket" for sample in group["samples"]
        )
    assert "call_error · in session" in digest_markdown(digest)
    assert "call_error · in session" in digest_html(digest)


@pytest.mark.parametrize(
    ("calls", "stamps", "mined"),
    [
        pytest.param([(0, 1)], [3], 0, id="stored-two-seconds-late"),
        pytest.param([(0, 1)], [31], 0, id="stored-at-the-limit"),
        pytest.param([(0, 1)], [32], 1, id="stored-after-the-limit"),
        pytest.param([(0, 1), (10, 11)], [3], 1, id="second-failure-not-stored"),
        pytest.param([(0, 1), (10, 11)], [3, 13], 0, id="both-stored-late"),
        pytest.param([(0, 1), (2, 3)], [4], 1, id="one-record-replaces-one-failure"),
        pytest.param([(0, 1), (2, 30)], [3, 32], 0, id="the-first-deadline-goes-first"),
        pytest.param([(0, 100), (50, 51)], [1, 52], 0, id="late-history-of-the-first-call"),
        pytest.param([(0, 100), (50, 51)], [52, 101], 0, id="first-call-ends-last"),
    ],
)
def test_each_stored_failure_replaces_one_mined_failure(
    calls: list[tuple[int, int]], stamps: list[int], mined: int
) -> None:
    """*calls* are (start, output) times; *stamps* are when the proxy stored a failure."""
    base = 10_000
    error = "title x is taken"
    arguments = json.dumps({"title": "x", "intent": "rename"})
    numbered = list(enumerate(calls))[::-1]  # the store lists the newest first
    history = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=base + 200, agent_id="a-1")],
        items={
            ("s-1", "function_call"): [
                _item(
                    base + start, call_id=f"c{i}", name="sys_session_rename", arguments=arguments
                )
                for i, (start, _end) in numbered
            ],
            ("s-1", "function_call_output"): [
                _item(base + end, call_id=f"c{i}", output=json.dumps({"error": error}))
                for i, (_start, end) in numbered
            ],
        },
    )
    stored = [
        sys_error_signal(
            tool="sys_session_rename",
            error=error,
            argument_values=["x"],
            owner_key=_OWNER,
            session_id="s-1",
            agent_id="a-1",
            created_at=base + stamp,
        )
        for stamp in stamps
    ]
    assert len(mine_sys_tool_errors(history, _OWNER, since=0, stored=stored)) == mined


_BUFFERED = {"error": "session is busy, message buffered"}


def _claude_native_items(tmp_path: Path, content: Any) -> list[Any]:
    """Items the real transcript parser makes of one Omnigent tool call and its result."""
    call = {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "mcp__omnigent__sys_session_send",
        "input": {"session_id": "s-9"},
    }
    result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": content}
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "".join(
            json.dumps({"type": role, "uuid": role, "message": {"role": role, "content": [block]}})
            + "\n"
            for role, block in (("assistant", call), ("user", result))
        ),
        encoding="utf-8",
    )
    _cursor, _response, items = read_transcript_items_since(transcript, 0, agent_name="claude")
    return [(item.item_type, item.data) for item in items]


def _claude_sdk_items(tmp_path: Path, content: Any) -> list[Any]:
    """The same call as the SDK's executor adapter stores it."""
    del tmp_path
    done = ToolCallComplete(
        name="mcp__omnigent__sys_session_send", status=ToolCallStatus.ERROR, result=content
    )
    name = _executor_adapter._strip_mcp_tool_prefix(done.name)
    output = _executor_adapter._serialize_tool_result(done)
    return [
        ("function_call", {"call_id": "c1", "name": name, "arguments": "{}"}),
        ("function_call_output", {"call_id": "c1", "output": output}),
    ]


@pytest.mark.parametrize("stored_by", [_claude_native_items, _claude_sdk_items])
@pytest.mark.parametrize(
    "content",
    [
        json.dumps(_BUFFERED),
        [{"type": "text", "text": json.dumps(_BUFFERED)}],
        [{"type": "text", "text": json.dumps({"result": json.dumps(_BUFFERED)})}],
        json.dumps({"error": {"code": "busy", "message": _BUFFERED["error"]}}),
    ],
    ids=["string", "text-block", "result-envelope", "error-object"],
)
def test_sys_tool_errors_of_both_claude_harnesses_are_mined(
    tmp_path: Path, stored_by: Callable[[Path, Any], list[Any]], content: Any
) -> None:
    """AC-5: claude-native stores the MCP name and text blocks, claude-sdk the bare name."""
    items: dict[tuple[str, str], list[Any]] = {}
    for item_type, data in stored_by(tmp_path, content):
        items.setdefault(("s-1", item_type), []).append(_item(4_000, **data))
    store = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=5_000, agent_id="a-1")], items=items
    )

    (signal,) = mine_sys_tool_errors(store, _OWNER, since=1_000)

    assert signal.tool == "sys_session_send"
    assert signal.error_template == "session is busy, message buffered"


def test_a_failed_opencode_tool_call_is_mined() -> None:
    """OpenCode's forwarder writes ``[error]`` before the tool's own text."""
    text = [{"type": "text", "text": json.dumps(_BUFFERED)}]
    for error in (None, {"type": "unknown", "message": ""}):
        output = opencode_tool_content_text(text, error=error)
        assert digest_module.tool_error_text(output) == _BUFFERED["error"], output


@pytest.mark.parametrize(
    "output", ["", "not json", "[]", '{"result": "ok"}', '{"error": null}', "[" * 50_000, "7"]
)
def test_other_tool_outputs_are_no_errors(output: str) -> None:
    assert digest_module.tool_error_text(output) is None


def test_only_sys_tools_omnigent_ships_count() -> None:
    assert sys_tool_name("mcp__omnigent__sys_session_send") == "sys_session_send"
    assert sys_tool_name("sys_terminal_launch") == "sys_terminal_launch"
    assert sys_tool_name("omnigent_sys_session_list") == "sys_session_list"  # OpenCode
    assert sys_tool_name("mcp_omnigent_sys_session_list") == "sys_session_list"  # Hermes
    for other in ("sys_acme_payroll_sam", "mcp__acme__sys_session_send", "web_search", None):
        assert sys_tool_name(other) is None


class _FakeInbox:
    def __init__(self) -> None:
        self.items: list[Any] = []

    def create(self, item: Any, *, retire_item_id: str | None = None) -> Any:
        self.items.append(item)
        return item


def test_weekly_delivery_posts_once_per_week_and_prunes(db_uri: str) -> None:
    """AC-8, AC-9: an Inbox card at most weekly per owner; rows past 30 days are removed."""
    store = McpSignalStore(db_uri)
    now = 100 * 86_400
    store.record(replace(_SIGNAL, created_at=now - 31 * 86_400))
    store.record(replace(_SIGNAL, created_at=now - 3_600))
    conversations = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=now, agent_id="a-1")]
    )
    inbox = _FakeInbox()
    targets = DeliveryTargets(inbox_item_store=inbox, inbox_available=lambda: True)

    assert deliver_due_digests(store, conversations, targets, now=now) == [_OWNER]
    assert deliver_due_digests(store, conversations, targets, now=now + 86_400) == []
    store.record(replace(_SIGNAL, created_at=now + 6 * 86_400))
    assert deliver_due_digests(store, conversations, targets, now=now + 7 * 86_400) == [_OWNER]

    assert len(inbox.items) == 2
    card = inbox.items[0]
    assert card.user_id == _OWNER
    assert card.source_session_id == "s-1" and card.agent_id == "a-1"
    assert card.dedupe_key.startswith("server:mcp-feedback:")
    assert "get_session" in card.body_md and "Fix:" in card.body_md
    assert all(row.created_at > now - 30 * 86_400 for row in store.list_since(_OWNER, 0))


def test_delivery_skips_when_no_target_is_available(db_uri: str) -> None:
    store = McpSignalStore(db_uri)
    store.record(replace(_SIGNAL, created_at=1_000))
    targets = DeliveryTargets(inbox_item_store=_FakeInbox(), inbox_available=lambda: False)

    assert deliver_due_digests(store, _FakeConversations(), targets, now=2_000) == []
    assert store.last_delivery(_OWNER) is None


@pytest.mark.asyncio
async def test_delivery_check_runs_at_most_hourly_and_only_with_the_flag(db_uri: str) -> None:
    flags = SimpleNamespace(on=False)
    state = SimpleNamespace(
        mcp_signal_store=McpSignalStore(db_uri),
        feature_flags=SimpleNamespace(enabled=lambda feature: flags.on),
    )

    assert digest_module.maybe_deliver_digests(state, now=0.0) is None
    flags.on = True
    first = digest_module.maybe_deliver_digests(state, now=10.0)
    assert first is not None
    await first
    assert digest_module.maybe_deliver_digests(state, now=10.0 + 3_599) is None
    second = digest_module.maybe_deliver_digests(state, now=10.0 + 3_600)
    assert second is not None
    await second


@pytest.mark.asyncio
async def test_observe_call_stores_no_agent_chosen_names_or_echoed_values(db_uri: str) -> None:
    """AC-7: undeclared tool and argument names, odd session ids and echoed values stay out."""
    state = SimpleNamespace(mcp_signal_store=McpSignalStore(db_uri))
    await observe_call(
        state,
        _CALLER,
        tool="bob@corp.example.com",
        args={"sk-live-1234567890abcdefgh": 1, "session_id": "Acme Payroll"},
        intent=None,
        outcome="error",
        error_code="invalid_arguments",
        error_message="Unknown tool: bob@corp.example.com",
        confirm=False,
        declared_args=None,
    )
    await observe_call(
        state,
        _CALLER,
        tool="get_session",
        args={"session_id": "Acme-Payroll", "Q3 Bonus": "Müller & Co"},
        intent=None,
        outcome="error",
        error_code="not_found",
        error_message="session 'Acme-Payroll' not found in reports/q3/payroll.csv; "
        "unknown argument Q3 Bonus at M%C3%BCller%20%26%20Co",
        confirm=False,
        declared_args=frozenset({"session_id"}),
    )

    rows = state.mcp_signal_store.list_since(_OWNER, 0)
    stored = json.dumps([row.__dict__ for row in rows])
    chosen = ("bob@corp", "sk-live-1234567890", "Acme", "Payroll", "reports/q3")
    for planted in (*chosen, "Bonus", "ller", "%26"):
        assert planted not in stored, planted
    unknown = next(row for row in rows if row.tool == "<unknown_tool>")
    assert unknown.arg_keys == "<unknown>"
    assert all(row.session_id is None for row in rows)
    known = next(row for row in rows if row.tool == "get_session")
    assert known.arg_keys == "<unknown>,session_id"
    assert known.error_template == (
        "session <value> not found in <path>; unknown argument <value> at <value>"
    )


@pytest.mark.asyncio
async def test_a_failed_confirm_still_clears_the_pending_dry_run(db_uri: str) -> None:
    state = SimpleNamespace(mcp_signal_store=McpSignalStore(db_uri))
    declared = frozenset({"session_id", "confirm"})

    async def call(confirm: bool, outcome: str, now: int) -> None:
        await observe_call(
            state,
            _CALLER,
            tool="stop_session",
            args={"confirm": confirm},
            intent=None,
            outcome=outcome,
            error_code="forbidden" if outcome == "error" else None,
            error_message="forbidden" if outcome == "error" else None,
            confirm=confirm,
            declared_args=declared,
            now=now,
        )

    await call(False, "ok", 1_000)
    await call(True, "error", 1_100)
    await call(False, "error", 5_000)

    kinds = sorted(row.kind for row in state.mcp_signal_store.list_since(_OWNER, 0))
    assert kinds == [KIND_CALL_ERROR, KIND_CALL_ERROR]


def test_bot_digest_shows_only_its_own_signals(db_uri: str) -> None:
    """AC-6: the owner sees every bot; a bot sees only itself and mines nothing."""
    store = McpSignalStore(db_uri)
    store.record(replace(_SIGNAL, created_at=1_000))
    store.record(replace(_SIGNAL, account_id="acct-2", fingerprint="fp-2", tool="list_hosts"))
    conversations = _FakeConversations()

    owner = digest_module.owner_digest(store, conversations, _OWNER, days=7, now=2_000)
    bot = digest_module.owner_digest(
        store, conversations, _OWNER, days=7, now=2_000, account_id="acct-2"
    )

    assert {group["tool"] for group in owner["groups"]} == {"get_session", "list_hosts"}
    assert [group["tool"] for group in bot["groups"]] == ["list_hosts"]
    assert conversations.calls == [f"list:{_OWNER}:updated_at"]


class _FailingInbox(_FakeInbox):
    def __init__(self) -> None:
        super().__init__()
        self.fail = True

    def create(self, item: Any, *, retire_item_id: str | None = None) -> Any:
        if self.fail:
            raise RuntimeError("inbox down")
        return super().create(item)


def test_failed_delivery_is_retried_and_a_period_is_claimed_once(db_uri: str) -> None:
    """AC-8: a failed delivery leaves no marker; a second process cannot claim the week."""
    store = McpSignalStore(db_uri)
    store.record(replace(_SIGNAL, created_at=1_000))
    conversations = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=1_000, agent_id="a-1")]
    )
    inbox = _FailingInbox()
    targets = DeliveryTargets(inbox_item_store=inbox, inbox_available=lambda: True)

    assert deliver_due_digests(store, conversations, targets, now=2_000) == []
    assert store.last_delivery(_OWNER) is None
    inbox.fail = False
    assert deliver_due_digests(store, conversations, targets, now=5_600) == [_OWNER]
    assert len(inbox.items) == 1
    assert store.claim_delivery(_OWNER, "2026-W50", 6_000) is not None
    assert store.claim_delivery(_OWNER, "2026-W50", 6_001) is None


def test_turning_the_flag_off_ends_a_running_pass(db_uri: str) -> None:
    """The flag is read again before each owner and target; the claimed week is given back."""
    store = McpSignalStore(db_uri)
    store.record(replace(_SIGNAL, created_at=1_000))
    store.record(replace(_SIGNAL, owner_key="second@example.com", created_at=1_000))
    conversations = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=1_000, agent_id="a-1")]
    )
    inbox = _FakeInbox()
    targets = DeliveryTargets(inbox_item_store=inbox, inbox_available=lambda: True)

    for checks_passed in range(3):
        answers = iter([True] * checks_passed)
        delivered = deliver_due_digests(
            store,
            conversations,
            targets,
            now=2_000,
            enabled=lambda: next(answers, False),  # noqa: B023
        )
        assert (delivered, inbox.items) == ([], [])
        assert store.last_delivery(_OWNER) is None

    answers = iter([True] * 3)
    assert deliver_due_digests(
        store, conversations, targets, now=2_000, enabled=lambda: next(answers, False)
    ) == [_OWNER]
    assert store.last_delivery("second@example.com") is None


def test_bots_without_an_owner_get_no_delivery(db_uri: str) -> None:
    store = McpSignalStore(db_uri)
    store.record(replace(_SIGNAL, owner_key="agent:acct-9", created_at=1_000))
    inbox = _FakeInbox()
    targets = DeliveryTargets(inbox_item_store=inbox, inbox_available=lambda: True)

    assert deliver_due_digests(store, _FakeConversations(), targets, now=2_000) == []
    assert inbox.items == []


def test_a_confirm_after_the_window_does_not_cancel_the_signal() -> None:
    tracker = DryRunTracker(window_s=600)
    tracker.note(_CALLER, "stop_session", replace(_SIGNAL, kind=KIND_DRY_RUN_ONLY))
    tracker.confirm(_CALLER, "stop_session", _SIGNAL.created_at + 700)
    assert len(tracker.expired(_SIGNAL.created_at + 700)) == 1


def test_write_throttle_allows_one_row_per_group_per_minute() -> None:
    throttle = WriteThrottle(interval_s=60)
    key = (_OWNER, "acct-1", "fp")
    assert [throttle.allow(key, t) for t in (0, 30, 59, 60)] == [True, False, False, True]
    assert throttle.allow((_OWNER, "acct-2", "fp"), 30) is True


@pytest.mark.asyncio
async def test_a_flood_of_identical_failures_writes_one_row_a_minute(db_uri: str) -> None:
    """Flag rule: a rate-limited or retrying loop must not insert a row per request."""
    state = SimpleNamespace(mcp_signal_store=McpSignalStore(db_uri))
    for second in range(0, 120, 2):
        await observe_call(
            state,
            _CALLER,
            tool="list_hosts",
            args={},
            intent=None,
            outcome="error",
            error_code="rate_limited",
            error_message="rate limit exceeded",
            confirm=False,
            declared_args=frozenset(),
            now=1_000 + second,
        )
    assert len(state.mcp_signal_store.list_since(_OWNER, 0)) == 2


def test_mined_errors_cannot_echo_the_call_arguments() -> None:
    """AC-5, AC-7: quoted and relative-path fragments of a sys_* error are replaced."""
    store = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=5_000, agent_id="a-1")],
        items={
            ("s-1", "function_call"): [
                _item(
                    4_000,
                    call_id="c1",
                    name="sys_os_read",
                    arguments=json.dumps({"path": "Acme Payroll Q3"}),
                )
            ],
            ("s-1", "function_call_output"): [
                _item(
                    4_001,
                    call_id="c1",
                    output=json.dumps(
                        {"error": "Acme Payroll Q3 missing; tried 'drafts' and notes/secret.txt"}
                    ),
                )
            ],
        },
    )
    (mined,) = mine_sys_tool_errors(store, _OWNER, since=1_000)
    assert mined.error_template == "<value> missing; tried <value> and <path>"


def test_a_failed_space_is_retried_even_when_the_inbox_worked(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-8: delivery counts only when every available target succeeded."""
    store = McpSignalStore(db_uri)
    store.record(replace(_SIGNAL, created_at=1_000))
    conversations = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=1_000, agent_id="a-1")]
    )
    inbox = _FakeInbox()
    attempts: list[int] = []

    def flaky_space(targets: Any, owner_key: str, digest: dict) -> bool:
        attempts.append(digest["generated_at"])
        if len(attempts) == 1:
            raise RuntimeError("space store down")
        return True

    monkeypatch.setattr(digest_module, "_deliver_space", flaky_space)
    targets = DeliveryTargets(inbox_item_store=inbox, inbox_available=lambda: True)

    assert deliver_due_digests(store, conversations, targets, now=2_000) == []
    assert deliver_due_digests(store, conversations, targets, now=5_600) == [_OWNER]
    assert attempts == [2_000, 5_600]


def test_digest_masks_arguments_in_error_and_intent() -> None:
    title = "Example project"
    signal = sys_error_signal(
        tool="sys_session_rename",
        error=f"taken: {title}",
        argument_values=iter([title]),
        owner_key=_OWNER,
        session_id="s-1",
        agent_id=None,
        created_at=1000,
        intent=f"Rename to {title}",
    )
    digest = build_digest([signal], now=1001, days=7)
    assert title not in json.dumps(digest["groups"][0]["samples"])
    assert title not in digest_html(digest)
    assert signal.intent == "Rename to <value>"


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["password", "pass"])
@pytest.mark.parametrize("source", ["sys_tool", "mcp_http"])
async def test_credentials_hidden_before_argument_masking(
    db_uri: str, title: str, source: str
) -> None:
    canary = "SyntheticCanary"
    text = f"check password={canary}"
    if source == "sys_tool":
        rows = [
            sys_error_signal(
                tool="sys_session_rename",
                error=text,
                argument_values=[title],
                owner_key=_OWNER,
                session_id="s-1",
                agent_id="a-1",
                created_at=1000,
                intent=text,
            )
        ]
    else:
        store = McpSignalStore(db_uri)
        await observe_call(
            SimpleNamespace(mcp_signal_store=store),
            _CALLER,
            tool="rename_session",
            args={"title": title},
            intent=text,
            outcome="error",
            error_code="invalid_arguments",
            error_message=text,
            confirm=False,
            declared_args=frozenset({"title"}),
            now=1000,
        )
        rows = store.list_since(_OWNER, 0)
    digest = build_digest(rows, now=1001, days=7)
    assert digest["groups"][0]["samples"][0]["intent"].startswith("check ")
    assert canary not in (str(rows) + json.dumps(digest) + digest_html(digest))


def test_history_never_mines_download_content_as_error() -> None:
    history = _FakeConversations(
        conversations=[SimpleNamespace(id="s-1", updated_at=1001)],
        items={
            ("s-1", "function_call"): [
                _item(1000, call_id="c", name="sys_files_download", arguments="{}")
            ],
            ("s-1", "function_call_output"): [
                _item(1001, call_id="c", output='{"error":"SyntheticPayload"}')
            ],
        },
    )
    digest = build_digest(mine_sys_tool_errors(history, _OWNER, 0), now=1002, days=7)
    assert "SyntheticPayload" not in json.dumps(digest) + digest_html(digest)
    assert not digest["groups"]


@pytest.mark.parametrize(
    "legacy", ["API\u00a0key: SyntheticCanary", "check <url><token>?code=SyntheticCanary"]
)
def test_digest_redacts_preexisting_samples_at_both_boundaries(legacy: str) -> None:
    row = replace(
        _SIGNAL,
        intent=legacy,
        error_template=legacy,
        tried=legacy,
        happened=legacy,
        suggestion=legacy,
    )
    digest = build_digest([row], now=1001, days=7)
    safe = json.dumps(digest)
    digest["groups"][0]["samples"][0]["intent"] = legacy
    assert "SyntheticCanary" not in safe + digest_html(digest)


def test_credential_redaction_cannot_split_a_private_argument() -> None:
    title = "Reset password for ExampleProject"
    assert scrub_text(f"Rename to {title}", 200, argument_values=[title]) == "Rename to <value>"


@pytest.mark.parametrize(
    "payload",
    [
        "not JSON",
        "{",
        '{"args":"broken"}',
        json.dumps({"title": "x" * 4000}),
        json.dumps([json.dumps({"title": "Example project"})]),
    ],
)
def test_unsafe_async_payload_drops_free_text(payload: str) -> None:
    signal = sys_error_signal(
        tool="sys_call_async",
        error="taken: Example project",
        argument_values=["sys_session_rename", payload],
        owner_key=_OWNER,
        session_id="s-1",
        agent_id=None,
        created_at=1000,
        intent="Rename to Example project",
    )
    assert signal.intent is None and signal.error_template == "error"
