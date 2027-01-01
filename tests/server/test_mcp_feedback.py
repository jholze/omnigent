"""MCP feedback loop over ``POST /mcp``: send_feedback, intent, failed-call capture, digest."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlMcpToolSignal
from omnigent.db.utils import get_or_create_engine
from omnigent.server import mcp_endpoint, mcp_feedback
from omnigent.server.chat_rate_limit import reset_chat_rate_limits
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.server.mcp_feedback_digest import build_digest, digest_html
from omnigent.server.mcp_output_schemas import OUTPUT_SCHEMAS
from omnigent.stores.mcp_signal_store import (
    KIND_CALL_ERROR,
    KIND_DRY_RUN_ONLY,
    KIND_FEEDBACK,
    McpSignalStore,
)
from tests.server.chat_testkit import (
    AGENT_SECRET,
    JENS,
    build_chat_app,
    create_account,
    ensure_live_user,
    headers_for,
    result_json,
    rpc,
    tool_result,
    tools_call,
)

_SECRET = "sk-live1234567890abcdefXYZ"


async def _client(db_uri: str, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    reset_chat_rate_limits()
    transport = httpx.ASGITransport(app=build_chat_app(db_uri, tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    reset_chat_rate_limits()


@pytest_asyncio.fixture()
async def feedback_client(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """``/mcp`` with team chat and mcp_feedback on."""
    del runtime_init
    monkeypatch.setenv(FEATURES_ENV_VAR, "team_chat,mcp_feedback")
    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", AGENT_SECRET)
    async for client in _client(db_uri, tmp_path):
        yield client


@pytest_asyncio.fixture()
async def plain_client(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """``/mcp`` with team chat on and mcp_feedback off."""
    del runtime_init
    monkeypatch.setenv(FEATURES_ENV_VAR, "team_chat")
    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", AGENT_SECRET)
    async for client in _client(db_uri, tmp_path):
        yield client


def _rows(db_uri: str) -> list[SqlMcpToolSignal]:
    with Session(get_or_create_engine(db_uri)) as session:
        rows = list(session.execute(select(SqlMcpToolSignal)).scalars())
        for row in rows:
            session.expunge(row)
        return rows


def _dump(rows: list[SqlMcpToolSignal]) -> str:
    return json.dumps(
        [
            {key: value for key, value in vars(row).items() if not key.startswith("_")}
            for row in rows
        ],
        default=str,
    )


async def _tool_names(client: httpx.AsyncClient, **who: str) -> dict[str, dict]:
    listed = await rpc(client, "tools/list", protocol="2025-11-25", **who)
    return {tool["name"]: tool for tool in tool_result(listed)["tools"]}


async def test_ac1_send_feedback_records_without_confirm_and_fills_identity(
    feedback_client: httpx.AsyncClient, db_uri: str
) -> None:
    created = await create_account(feedback_client, JENS, "grok-jens")
    account = created.json()["account"]
    token = created.json()["token"]
    assert "send_feedback" in await _tool_names(feedback_client, token=token)

    called = await tools_call(
        feedback_client,
        "send_feedback",
        {
            "tool": "create_session",
            "tried": "seed a session with message",
            "happened": "the message was stored but no turn ran",
            "severity": "high",
            "suggestion": "dispatch the seed message",
            "session_id": "conv_not_mine",
            "intent": "seed a review session",
        },
        token=token,
    )

    payload = json.loads(tool_result(called)["content"][0]["text"])
    assert payload["recorded"] is True and payload["id"]
    (row,) = _rows(db_uri)
    assert row.kind == KIND_FEEDBACK
    assert row.tool == "create_session"
    assert row.severity == "high"
    assert row.intent == "seed a review session"
    assert row.principal_kind == "agent_account"
    assert row.account_id == account["id"]
    assert row.owner_key == JENS
    assert row.session_id is None  # unreadable session ids are dropped


async def test_ac1_send_feedback_is_capped_per_day(
    feedback_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_feedback, "FEEDBACK_PER_DAY", 2)
    ensure_live_user(_db(feedback_client), JENS)
    arguments = {"tool": "general", "tried": "x", "happened": "y"}
    results = [
        tool_result(await tools_call(feedback_client, "send_feedback", arguments, user=JENS))
        for _ in range(3)
    ]
    assert [result.get("isError") is True for result in results] == [False, False, True]
    assert "rate_limited" in json.dumps(results[2])
    rows = sorted((row.kind, row.error_code or "") for row in _rows(_db(feedback_client)))
    # The refused report is a failed call like any other.
    assert rows == [
        (KIND_CALL_ERROR, "rate_limited"),
        (KIND_FEEDBACK, ""),
        (KIND_FEEDBACK, ""),
    ]


async def test_ac2_intent_is_advertised_accepted_and_never_forwarded(
    feedback_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensure_live_user(_db(feedback_client), JENS)
    tools = await _tool_names(feedback_client, user=JENS)
    assert all("intent" in tool["inputSchema"]["properties"] for tool in tools.values())
    assert tools["health"]["inputSchema"]["additionalProperties"] is False

    forwarded: list[dict] = []
    real = mcp_endpoint._call_tool

    async def spy(request, auth_provider, name, args):  # type: ignore[no-untyped-def]
        forwarded.append(dict(args))
        return await real(request, auth_provider, name, args)

    monkeypatch.setattr(mcp_endpoint, "_call_tool", spy)
    called = await tools_call(
        feedback_client, "health", {"intent": "check the server is up"}, user=JENS
    )

    assert tool_result(called).get("isError") is not True
    assert forwarded == [{}]


async def test_ac3_failed_calls_write_one_row_and_successes_none(
    feedback_client: httpx.AsyncClient, db_uri: str
) -> None:
    ensure_live_user(db_uri, JENS)
    ok = await tools_call(feedback_client, "health", {}, user=JENS)
    assert tool_result(ok).get("isError") is not True
    assert _rows(db_uri) == []

    failed = await tools_call(
        feedback_client,
        "get_session",
        {"session_id": "conv_missing", "intent": "read my last session"},
        user=JENS,
    )

    assert tool_result(failed).get("isError") is True
    (row,) = _rows(db_uri)
    assert row.kind == KIND_CALL_ERROR
    assert row.tool == "get_session"
    assert row.error_code
    assert row.intent == "read my last session"
    assert row.arg_keys == "session_id"
    assert row.owner_key == JENS and row.principal_kind == "user"


@pytest.mark.parametrize("feature_on", [False, True])
async def test_ac3_unexpected_exception_is_audited_as_internal_error(
    feature_on: bool,
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: an exception other than ToolFailure was audited as outcome=ok."""
    del runtime_init
    monkeypatch.setenv(FEATURES_ENV_VAR, "team_chat,mcp_feedback" if feature_on else "team_chat")
    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", AGENT_SECRET)
    ensure_live_user(db_uri, JENS)
    seen: list[dict] = []
    real_audit = mcp_endpoint.add_audit_attrs

    def spy(**attrs: object) -> None:
        seen.append(dict(attrs))
        real_audit(**attrs)

    async def explode(request, auth_provider, name, args):  # type: ignore[no-untyped-def]
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp_endpoint, "add_audit_attrs", spy)
    monkeypatch.setattr(mcp_endpoint, "_call_tool", explode)
    async for client in _client(db_uri, tmp_path):
        response = await tools_call(client, "health", {}, user=JENS)

    assert response.json()["error"]["message"] == "Internal error"
    attrs = next(row for row in seen if row.get("action") == "mcp.tools_call")
    assert attrs["outcome"] == "error"
    assert attrs["error_code"] == "internal_error"
    rows = _rows(db_uri)
    if feature_on:
        assert [(row.kind, row.error_code, row.error_template) for row in rows] == [
            (KIND_CALL_ERROR, "internal", "RuntimeError")
        ]
    else:
        assert rows == []


async def test_ac4_dry_run_without_confirm_becomes_a_signal(
    feedback_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensure_live_user(db_uri, JENS)
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(mcp_feedback.time, "time", lambda: clock["now"])
    preview = await tools_call(
        feedback_client, "interrupt_turn", {"session_id": "conv_1"}, user=JENS
    )
    assert tool_result(preview).get("isError") is not True
    assert _rows(db_uri) == []

    clock["now"] += mcp_feedback.DRY_RUN_CONFIRM_WINDOW_S
    await tools_call(feedback_client, "health", {}, user=JENS)

    (row,) = _rows(db_uri)
    assert (row.kind, row.tool, row.arg_keys) == (
        KIND_DRY_RUN_ONLY,
        "interrupt_turn",
        "session_id",
    )


async def test_ac4_every_unconfirmed_dry_run_is_stored_and_a_digest_shows_the_last(
    feedback_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeated dry run must not replace an expired one before that is stored."""
    ensure_live_user(db_uri, JENS)
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(mcp_feedback.time, "time", lambda: clock["now"])
    for _ in range(5):
        await tools_call(feedback_client, "interrupt_turn", {"session_id": "conv_1"}, user=JENS)
        clock["now"] += 3_600
    assert [row.kind for row in _rows(db_uri)] == [KIND_DRY_RUN_ONLY] * 4

    called = await tools_call(feedback_client, "feedback_digest", {}, user=JENS)
    (group,) = result_json(tool_result(called))["groups"]
    assert (group["tool"], group["count"]) == ("interrupt_turn", 5)

    await tools_call(feedback_client, "interrupt_turn", {"session_id": "conv_1"}, user=JENS)
    clock["now"] += 3_600
    route = await feedback_client.get("/v1/mcp-feedback/digest", headers=headers_for(JENS))
    assert route.json()["groups"][0]["count"] == 6


async def test_ac6_digest_tool_and_route_show_the_owner_top_groups(
    feedback_client: httpx.AsyncClient, db_uri: str
) -> None:
    created = await create_account(feedback_client, JENS, "grok-jens")
    token = created.json()["token"]
    for _ in range(2):
        await tools_call(feedback_client, "get_session", {"session_id": "conv_gone"}, token=token)

    via_tool = await tools_call(feedback_client, "feedback_digest", {"days": 7}, token=token)
    result = tool_result(via_tool)
    # Agents wrote the samples, so the text is fenced like any other untrusted read.
    assert result["content"][0]["text"].endswith("</untrusted_content>")
    digest = result_json(result)
    Draft202012Validator(OUTPUT_SCHEMAS["feedback_digest"]).validate(result["structuredContent"])
    assert result["structuredContent"]["groups"] == digest["groups"]
    via_route = await feedback_client.get(
        "/v1/mcp-feedback/digest", params={"days": 7}, headers=headers_for(JENS)
    )

    assert via_route.status_code == 200, via_route.text
    assert via_route.json()["groups"] == digest["groups"]
    (group,) = digest["groups"]
    # Identical failures within a minute are stored once.
    assert (group["tool"], group["count"], len(group["agents"])) == ("get_session", 1, 1)
    assert group["fix_hint"]
    other = await feedback_client.get(
        "/v1/mcp-feedback/digest", headers=headers_for("other@example.com")
    )
    assert other.json()["groups"] == []


async def test_ac7_no_stored_field_holds_secrets_or_argument_values(
    feedback_client: httpx.AsyncClient, db_uri: str
) -> None:
    ensure_live_user(db_uri, JENS)
    planted = {
        "token": "ogc_abcdefABCDEF0123456789",
        "key": _SECRET,
        "email": "someone.private@example.com",
        "path": "/Users/someone/private/notes.txt",
        "title": "MY-PRIVATE-TITLE",
        "windows": r"C:\Users\someone\payroll.xlsx",
        "home": "~/payroll.txt",
        "relative": "reports/q3/payroll.csv",
        "aws": "AKIAIOSFODNN7EXAMPLE",
        "gitlab": "glpat-abcdefghij1234567890",
    }
    more = " and ".join(list(planted.values())[5:])
    await tools_call(
        feedback_client,
        "interrupt_turn",
        {"session_id": "conv_1", "intent": f"use {planted['token']} as {planted['email']}"},
        user=JENS,
    )
    await tools_call(
        feedback_client,
        "list_sessions",
        {"visibility": planted["title"], "intent": f"key {planted['key']}"},
        user=JENS,
    )
    await tools_call(
        feedback_client,
        "send_feedback",
        {
            "tool": planted["email"],
            "tried": f"Authorization: Bearer {planted['token']} at {planted['path']} {more}",
            "happened": f"api_key={planted['key']} mailed {planted['email']} {more}",
            "suggestion": f"{planted['path']} {more}",
            "intent": more,
        },
        user=JENS,
    )

    stored = _dump(_rows(db_uri))
    assert len(_rows(db_uri)) == 2
    for value in planted.values():
        assert value not in stored, value


async def test_feature_off_records_nothing_and_hides_tools(
    plain_client: httpx.AsyncClient, db_uri: str
) -> None:
    ensure_live_user(db_uri, JENS)
    tools = await _tool_names(plain_client, user=JENS)
    assert "send_feedback" not in tools and "feedback_digest" not in tools
    assert "intent" not in tools["health"]["inputSchema"]["properties"]

    await tools_call(plain_client, "get_session", {"session_id": "conv_missing"}, user=JENS)
    hidden = await tools_call(
        plain_client, "send_feedback", {"tool": "x", "tried": "y", "happened": "z"}, user=JENS
    )
    route = await plain_client.get("/v1/mcp-feedback/digest", headers=headers_for(JENS))

    with_intent = await tools_call(plain_client, "health", {"intent": "why"}, user=JENS)
    assert hidden.json()["error"] == {"code": -32602, "message": "Unknown tool: send_feedback"}
    assert "unknown argument intent" in json.dumps(tool_result(with_intent))
    assert route.status_code == 404
    assert _rows(db_uri) == []


def _db(client: httpx.AsyncClient) -> str:
    from tests.server.chat_testkit import _client_db_uri

    uri = _client_db_uri(client)
    assert uri is not None
    return uri


async def test_ac6_a_bot_digest_shows_only_that_bot(
    feedback_client: httpx.AsyncClient, db_uri: str
) -> None:
    first = (await create_account(feedback_client, JENS, "grok-one")).json()
    second = (await create_account(feedback_client, JENS, "grok-two")).json()
    await tools_call(
        feedback_client, "get_session", {"session_id": "conv_gone"}, token=first["token"]
    )
    await tools_call(feedback_client, "list_hosts", {"bogus": 1}, token=second["token"])

    async def groups(**who: str) -> list[dict]:
        called = await tools_call(feedback_client, "feedback_digest", {}, **who)
        return result_json(tool_result(called))["groups"]

    assert [group["tool"] for group in await groups(token=first["token"])] == ["get_session"]
    assert [group["tool"] for group in await groups(token=second["token"])] == ["list_hosts"]
    assert {group["tool"] for group in await groups(user=JENS)} == {"get_session", "list_hosts"}


@pytest.mark.parametrize(
    ("tool", "stored"),
    [
        ("ogc_abcdefABCDEF0123456789", "general"),
        ("made_up_tool", "general"),
        ("ExampleProject", "general"),
        ("mcp__omnigent__general", "general"),
        ("create_session", "create_session"),
        ("sys_session_send", "sys_session_send"),
        ("mcp__omnigent__sys_session_send", "sys_session_send"),
        ("sys_acme_payroll_sam", "general"),
        ("mcp__acme__sys_session_send", "general"),
    ],
)
async def test_ac7_send_feedback_stores_only_known_tool_names(
    feedback_client: httpx.AsyncClient, db_uri: str, tool: str, stored: str
) -> None:
    ensure_live_user(db_uri, JENS)
    await tools_call(
        feedback_client,
        "send_feedback",
        {"tool": tool, "tried": "read", "happened": "failed", "intent": f"Report {tool}"},
        user=JENS,
    )

    (row,) = McpSignalStore(db_uri).list_since(JENS, 0)
    assert row.tool == stored
    digest = build_digest([row], now=row.created_at, days=7)
    samples = digest["groups"][0]["samples"]
    assert samples
    if stored == "general":
        assert (json.dumps(samples).count(tool), digest_html(digest).count(tool)) == (0, 0)
    else:
        assert row.intent == f"Report {tool}"


async def test_general_feedback_preserves_quoted_diagnostics(
    feedback_client: httpx.AsyncClient, db_uri: str
) -> None:
    ensure_live_user(db_uri, JENS)
    diagnosis = 'The tool returned "permission denied" instead of "not found"'
    await tools_call(
        feedback_client,
        "send_feedback",
        {"tool": "general", "tried": "read", "happened": diagnosis},
        user=JENS,
    )
    (row,) = McpSignalStore(db_uri).list_since(JENS, 0)
    assert (row.tool, row.happened) == ("general", diagnosis)
    digest = build_digest([row], now=row.created_at, days=7)
    assert digest["groups"][0]["samples"][0]["happened"] == diagnosis


@pytest.mark.parametrize(
    "intent",
    [7, "x" * 201, "Notes for Example project. " * 9],
    ids=["number", "over-limit", "prose"],
)
async def test_ac2_intent_must_be_a_short_string(
    feedback_client: httpx.AsyncClient, db_uri: str, intent: object
) -> None:
    ensure_live_user(db_uri, JENS)
    called = await tools_call(feedback_client, "health", {"intent": intent}, user=JENS)
    result = tool_result(called)
    assert result.get("isError") is True
    assert "intent must be a string" in json.dumps(result)
    (row,) = McpSignalStore(db_uri).list_since(JENS, 0)
    assert (row.kind, row.error_code, row.intent) == (KIND_CALL_ERROR, "invalid_arguments", None)
    digest = build_digest([row], now=row.created_at, days=7)
    (sample,) = digest["groups"][0]["samples"]
    assert "intent" not in sample
    assert "Example project" not in json.dumps(sample)
    assert "Example project" not in digest_html(digest)


async def test_ac2_a_huge_refused_intent_does_not_block_the_server(
    feedback_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused call is still recorded, and its text may not cost quadratic time."""
    ensure_live_user(db_uri, JENS)
    from omnigent.server import mcp_feedback_scrub

    lengths: list[int] = []
    normalize = mcp_feedback_scrub._storable

    def checked_normalize(text: str) -> str:
        lengths.append(len(text))
        return normalize(text)

    monkeypatch.setattr(mcp_feedback_scrub, "_storable", checked_normalize)
    huge = "a." * 200_000
    mcp_feedback_scrub.scrub_text(huge, 200)
    assert lengths == [mcp_feedback_scrub.SCRUB_INPUT_MAX_CHARS]
    lengths.clear()
    request = asyncio.create_task(
        tools_call(feedback_client, "health", {"intent": huge}, user=JENS)
    )
    loop = asyncio.get_running_loop()
    gaps = []
    while not request.done():
        start = loop.time()
        await asyncio.sleep(0.01)
        gaps.append(loop.time() - start)
    called = await request
    # Bound individual stalls, independent of how long asynchronous database work takes.
    assert max(gaps) < 1
    assert lengths and max(lengths) <= mcp_feedback_scrub.SCRUB_INPUT_MAX_CHARS
    assert "intent must be a string" in json.dumps(tool_result(called))
    (row,) = _rows(db_uri)
    assert (row.kind, row.error_code) == (KIND_CALL_ERROR, "invalid_arguments")
    assert row.intent is None


async def test_ac3_an_unknown_tool_is_recorded_without_its_name(
    feedback_client: httpx.AsyncClient, db_uri: str
) -> None:
    """An unknown tool answers with a JSON-RPC error, not ``isError``, and still counts."""
    ensure_live_user(db_uri, JENS)
    called = await tools_call(feedback_client, "acme_payroll_sync", {"secret_arg": 1}, user=JENS)
    assert called.json()["error"]["code"] == -32602

    (row,) = _rows(db_uri)
    assert (row.tool, row.error_code, row.arg_keys) == (
        "<unknown_tool>",
        "unknown_tool",
        "<unknown>",
    )
    assert "acme" not in _dump([row]) and "secret_arg" not in _dump([row])


async def test_ac3_a_failed_watched_turn_is_recorded(
    feedback_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensure_live_user(db_uri, JENS)

    async def failed_turn(request, auth_provider, name, args):  # type: ignore[no-untyped-def]
        return {"status": "failed", "_mcp_is_error": True}

    monkeypatch.setattr(mcp_endpoint, "_call_tool", failed_turn)
    arguments = {"session_id": "a" * 32, "text": "hi", "confirm": True}
    called = await tools_call(feedback_client, "send_message", arguments, user=JENS)

    assert tool_result(called)["isError"] is True
    (row,) = _rows(db_uri)
    assert (row.kind, row.tool, row.error_code) == (KIND_CALL_ERROR, "send_message", "turn_failed")


async def test_ac4_a_read_through_a_hidden_alias_is_no_dry_run(
    feedback_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``project`` declares ``confirm`` for its writes; its ``order`` read never needs one."""
    ensure_live_user(db_uri, JENS)
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(mcp_feedback.time, "time", lambda: clock["now"])

    async def answer(request, auth_provider, name, args):  # type: ignore[no-untyped-def]
        return {"data": []}

    monkeypatch.setattr(mcp_endpoint, "_call_tool", answer)
    for arguments in ({"action": "order"}, {"action": "create", "name": "Alpha"}):
        called = await tools_call(feedback_client, "project", arguments, user=JENS)
        assert tool_result(called).get("isError") is not True
        clock["now"] += mcp_feedback.DRY_RUN_CONFIRM_WINDOW_S
        await tools_call(feedback_client, "health", {}, user=JENS)

    assert [(row.kind, row.arg_keys) for row in _rows(db_uri)] == [
        (KIND_DRY_RUN_ONLY, "action,name")
    ]


async def test_presets_and_read_only_requests(
    feedback_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A lead may report friction; an observer reads its digest and stores nothing."""
    tokens = {}
    for preset in ("lead", "observer"):
        created = await feedback_client.post(
            "/v1/agent-accounts",
            json={"display_name": preset, "handle": preset, "mcp_preset": preset},
            headers=headers_for(JENS),
        )
        assert created.status_code == 201, created.text
        tokens[preset] = created.json()["token"]
    report = {"tool": "general", "tried": "x", "happened": "y"}

    observer = tokens["observer"]
    assert "send_feedback" not in await _tool_names(feedback_client, token=observer)
    for name, arguments in (("send_feedback", report), ("get_session", {"session_id": "gone"})):
        refused = await tools_call(feedback_client, name, arguments, token=observer)
        assert tool_result(refused)["isError"] is True
    digest = await tools_call(feedback_client, "feedback_digest", {}, token=observer)
    assert result_json(tool_result(digest))["groups"] == []
    assert _rows(db_uri) == []

    sent = await tools_call(feedback_client, "send_feedback", report, token=tokens["lead"])
    assert result_json(tool_result(sent))["recorded"] is True
    assert [row.kind for row in _rows(db_uri)] == [KIND_FEEDBACK]


async def test_rate_limited_intent_before_validation(
    feedback_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await create_account(feedback_client, JENS, "example-agent")
    monkeypatch.setattr("omnigent.server.mcp_endpoint.consume_mcp_request", lambda _: 1)
    called = await tools_call(
        feedback_client, "health", {"intent": "look up work"}, token=created.json()["token"]
    )
    assert "rate_limited" in json.dumps(called.json())
    (row,) = _rows(db_uri)
    assert (row.error_code, row.intent) == ("rate_limited", "look up work")


@pytest.mark.parametrize("echo", ["ExampleProject", "mcp__omnigent__ExampleProject"])
async def test_rate_limited_feedback_masks_tool_echo(
    feedback_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch, echo: str
) -> None:
    created = await create_account(feedback_client, JENS, "example-agent")
    monkeypatch.setattr("omnigent.server.mcp_endpoint.consume_mcp_request", lambda _: 1)
    report = {
        "tool": "mcp__omnigent__ExampleProject",
        "tried": "read",
        "happened": "failed",
        "intent": f"Report {echo}",
    }
    await tools_call(feedback_client, "send_feedback", report, token=created.json()["token"])
    (row,) = _rows(db_uri)
    assert row.error_code == "rate_limited"
    digest = build_digest([row], now=row.created_at, days=7)
    samples = digest["groups"][0]["samples"]
    assert samples
    assert (
        json.dumps(samples).count("ExampleProject"),
        digest_html(digest).count("ExampleProject"),
    ) == (0, 0)
    assert row.intent == "Report <value>"
