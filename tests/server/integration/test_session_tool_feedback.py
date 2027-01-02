"""``sys_send_feedback`` and ``intent`` on ``sys_*`` tools through the session MCP proxy."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from omnigent.server import mcp_feedback
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.stores.mcp_signal_store import (
    KIND_CALL_ERROR,
    KIND_FEEDBACK,
    McpSignal,
    McpSignalStore,
)
from tests.server.chat_testkit import JENS, build_chat_app, headers_for
from tests.server.helpers import create_test_session, install_recording_runner

pytestmark = pytest.mark.asyncio

_SECRET = "sk-live1234567890abcdefXYZ"
_REPORT = {
    "tool": "sys_session_send",
    "tried": f"send with {_SECRET}",
    "happened": "the message to bob@example.com was buffered",
    "severity": "high",
    "suggestion": "return the delivery state",
}


class _Session:
    """One session of ``JENS`` whose runner answers each tool call with :attr:`answer`."""

    def __init__(self, client: httpx.AsyncClient, db_uri: str) -> None:
        self.client = client
        self.answer: dict[str, Any] = {"result": {"output": "{}"}}
        self.executed: list[dict[str, Any]] = []
        self._store = McpSignalStore(db_uri)
        self.snapshot: dict[str, Any] = {}

    async def execute(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if body.get("method") == "tools/call":
            self.executed.append(body["params"])
        return httpx.Response(200, json=self.answer)

    async def call(self, name: str, arguments: dict[str, Any], **params: Any) -> dict[str, Any]:
        response = await self.client.post(
            f"/v1/sessions/{self.snapshot['id']}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments, **params},
            },
        )
        assert response.status_code == 200, response.text
        return response.json()

    def rows(self) -> list[McpSignal]:
        return self._store.list_since(JENS, 0)


@pytest_asyncio.fixture()
async def session(
    request: pytest.FixtureRequest,
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Session]:
    """A session with ``mcp_feedback`` on, or off with the indirect param ``""``."""
    del runtime_init
    monkeypatch.setenv(FEATURES_ENV_VAR, getattr(request, "param", "mcp_feedback"))
    transport = httpx.ASGITransport(app=build_chat_app(db_uri, tmp_path))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=headers_for(JENS)
    ) as client:
        created = _Session(client, db_uri)
        created.snapshot = await create_test_session(client, name="feedback-agent")
        runner = install_recording_runner(monkeypatch, created.execute)
        yield created
        await runner.client.aclose()


def _output(payload: dict[str, Any]) -> Any:
    return json.loads(payload["result"]["content"][0]["text"])


@pytest.mark.parametrize("name", ["sys_send_feedback", "mcp__omnigent__sys_send_feedback"])
async def test_ac1_a_report_carries_the_session_agent_and_owner(
    session: _Session, name: str
) -> None:
    called = await session.call(
        name, {**_REPORT, "session_id": "f" * 32, "owner": "mallory", "intent": "tell them"}
    )

    stored = _output(called)
    assert stored["recorded"] is True
    (row,) = session.rows()
    assert row.id == stored["id"]
    assert (row.kind, row.source, row.tool) == (KIND_FEEDBACK, "sys_tool", "sys_session_send")
    assert (row.principal_kind, row.owner_key) == ("session", JENS)
    assert row.session_id == session.snapshot["id"]
    assert row.account_id == session.snapshot["agent_id"]
    assert row.severity == "high"
    assert row.intent is None
    assert _SECRET not in str(row) and "bob@example.com" not in str(row)
    assert session.executed == []  # the server answers it, not the runner


async def test_ac1_reports_have_the_same_limits_as_mcp(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_feedback, "FEEDBACK_PER_DAY", 1)
    missing = await session.call("sys_send_feedback", {"tool": "general", "tried": "x"})
    assert missing["error"]["message"] == "happened is required"
    too_long = await session.call("sys_send_feedback", {**_REPORT, "tried": "x" * 2001})
    assert "longer than 2000" in too_long["error"]["message"]

    assert "result" in await session.call("sys_send_feedback", {**_REPORT, "tool": "my_secret"})
    refused = await session.call("sys_send_feedback", _REPORT)

    assert "feedback limit reached" in refused["error"]["message"]
    assert [row.tool for row in session.rows()] == ["general"]


@pytest.mark.parametrize(
    ("answer", "template"),
    [
        ({"result": {"output": '{"error": "agent \'x\' is busy"}'}}, "agent <value> is busy"),
        ({"result": {"output": "Error: ValueError: bad"}}, "Error: ValueError: bad"),
        ({"error": {"code": -32000, "message": "no runner"}}, "no runner"),
    ],
    ids=["error-output", "raised", "rpc-error"],
)
async def test_ac2_a_failed_call_keeps_its_intent(
    session: _Session, answer: dict[str, Any], template: str
) -> None:
    session.answer = answer
    arguments = {"title": "x", "intent": f"rename it, key {_SECRET}"}

    await session.call("sys_session_rename", arguments)
    await session.call("sys_session_rename", arguments)  # within the minute

    assert [call["arguments"] for call in session.executed] == [{"title": "x"}] * 2
    (row,) = session.rows()
    assert (row.kind, row.source, row.tool) == (KIND_CALL_ERROR, "sys_tool", "sys_session_rename")
    assert row.error_template == template
    assert row.intent is not None and row.intent.startswith("rename it, key")
    assert _SECRET not in str(row)
    assert row.session_id == session.snapshot["id"]
    assert row.account_id == session.snapshot["agent_id"]


async def test_ac2_a_successful_call_stores_nothing(session: _Session) -> None:
    session.answer = {"result": {"output": '{"renamed": true}'}}

    called = await session.call("sys_session_rename", {"title": "x", "intent": "tidy up"})

    assert _output(called) == {"renamed": True}
    assert session.executed[0]["arguments"] == {"title": "x"}
    assert session.rows() == []


@pytest.mark.parametrize("intent", ["x" * 201, 7, ["why"]])
async def test_ac2_an_invalid_intent_is_refused_before_the_tool_runs(
    session: _Session, intent: Any
) -> None:
    refused = await session.call("sys_session_rename", {"title": "x", "intent": intent})

    assert "at most 200 characters" in refused["error"]["message"]
    assert session.executed == [] and session.rows() == []


async def test_an_argument_named_intent_of_another_tool_is_left_alone(session: _Session) -> None:
    session.answer = {"result": {"output": '{"error": "nope"}'}}

    await session.call("crm__create_lead", {"intent": "buy"})

    assert session.executed[0]["arguments"] == {"intent": "buy"}
    assert session.rows() == []


async def test_ac3_the_digest_shows_reports_from_sessions_next_to_mcp(session: _Session) -> None:
    store: McpSignalStore = session._store
    store.record(
        McpSignal(
            kind=KIND_FEEDBACK,
            source="mcp_http",
            tool="sys_session_send",
            principal_kind="user",
            owner_key=JENS,
            fingerprint=mcp_feedback.fingerprint("sys_session_send", KIND_FEEDBACK, None),
            created_at=2_000_000_000,
        )
    )
    await session.call("sys_send_feedback", _REPORT)

    digest = (await session.client.get("/v1/mcp-feedback/digest")).json()

    groups = {group["source"]: group for group in digest["groups"]}
    assert set(groups) == {"mcp_http", "sys_tool"}
    assert groups["sys_tool"]["agents"] == [session.snapshot["agent_id"]]
    assert groups["sys_tool"]["samples"][0]["suggestion"] == "return the delivery state"


@pytest.mark.parametrize("session", [""], indirect=True)
async def test_with_the_feature_off_nothing_is_stored(session: _Session) -> None:
    session.answer = {"result": {"output": '{"error": "busy"}'}}

    refused = await session.call("sys_send_feedback", _REPORT)
    # An agent that still sees the old schema can go on; the tool never sees the argument.
    await session.call("sys_session_rename", {"title": "x", "intent": "y" * 300})

    assert "disabled" in refused["error"]["message"]
    assert [call["arguments"] for call in session.executed] == [{"title": "x"}]
    assert session.rows() == []


async def test_report_retry_at_limit_returns_same_receipt(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_feedback, "FEEDBACK_PER_DAY", 1)
    first = await session.call("sys_send_feedback", _REPORT, _omnigent_operation_id="op1")
    retry = await session.call("sys_send_feedback", _REPORT, _omnigent_operation_id="op1")
    assert _output(first) == _output(retry)
    assert len(session.rows()) == 1


@pytest.mark.parametrize("session", ["mcp_feedback,-workflows,-spaces"], indirect=True)
@pytest.mark.parametrize("name", ["sys_space_list", "sys_journal_read"])
async def test_disabled_tool_records_failure(session: _Session, name: str) -> None:
    response = await session.call(name, {"intent": "inspect work"})
    assert response["error"]["code"] == -32601
    assert [row.intent for row in session.rows()] == ["inspect work"]


async def test_streamed_success_has_no_error() -> None:
    from fastapi.responses import StreamingResponse

    from omnigent.server.session_tool_feedback import _response_error

    assert _response_error(StreamingResponse(iter([b"data"]))) is None


@pytest.mark.parametrize("prefix", ["", "mcp__omnigent__", "mcp_omnigent_", "omnigent_"])
@pytest.mark.parametrize("action", ["DENY", "ASK"])
async def test_feedback_alias_policy(session: _Session, prefix: str, action: str) -> None:
    from tests.server.test_bundle_cel_policy_validation import cel_bundle

    expression = (
        'event.type == "tool_call" && event.target == "sys_send_feedback" '
        f'? {{"result": "{action}", "reason": "feedback policy"}} : null'
    )
    session.snapshot = await create_test_session(session.client, bundle=cel_bundle(expression))
    report = {**_REPORT, "intent": "file a report"}
    response = await session.call(prefix + "sys_send_feedback", report)
    assert session.rows() == []
    if action == "DENY":
        assert "feedback policy" in response["error"]["message"]
        return
    state = response["result"]["requestState"]
    request_id = json.loads(state)["elicitation_id"]
    accepted = await session.call(
        "sys_send_feedback",
        report,
        requestState=state,
        inputResponses={request_id: {"action": "accept"}},
    )
    assert _output(accepted)["recorded"]
    assert len(session.rows()) == 1


@pytest.mark.parametrize("layers", [0, 1, 2])
async def test_nested_or_normalized_title_is_private(session: _Session, layers: int) -> None:
    from omnigent.server.mcp_feedback_digest import build_digest, digest_html

    title = "Example project"
    session.answer = {"error": {"code": -32000, "message": "No runner bound"}}
    name = "sys_session_rename"
    args = {"title": title}
    if layers == 2:
        session.answer = {"result": {"output": "Error: sys_call_async cannot dispatch itself"}}
    for _ in range(layers):
        args = {"tool": name, "args": json.dumps(args)}
        name = "sys_call_async"
    await session.call(
        name,
        {
            **args,
            "intent": "Rename to Example project" if layers else "Rename to Example  project",
        },
    )
    (row,) = session.rows()
    digest = build_digest([row], now=row.created_at, days=7)
    samples = digest["groups"][0]["samples"]
    assert samples
    assert (json.dumps(samples).count(title), digest_html(digest).count(title)) == (0, 0)
    if layers < 2:
        assert row.intent == "Rename to <value>"


@pytest.mark.parametrize("wrapped", [False, True], ids=["report", "async"])
async def test_refused_report_masks_bare_tool_name(session: _Session, wrapped: bool) -> None:
    session.answer = {"error": {"code": -32000, "message": "No runner bound"}}
    name = "sys_send_feedback"
    args: dict[str, Any] = {"tool": "mcp__omnigent__ExampleProject", "tried": "read"}
    if wrapped:
        args = {"tool": name, "args": json.dumps(args)}
        name = "sys_call_async"
    await session.call(name, {**args, "intent": "Report ExampleProject"})
    assert [row.intent for row in session.rows()] == ["Report <value>"]


@pytest.mark.parametrize("text", ["a" * 70000, "ä" * 15000], ids=["stream", "buffer"])
async def test_large_tool_error_keeps_intent(session: _Session, text: str) -> None:
    session.answer = {"result": {"output": text}, "isError": True}
    response = await session.call("sys_session_list", {"intent": "inspect work"})
    assert response["result"]["isError"]
    assert [row.intent for row in session.rows()] == ["inspect work"]


async def test_parallel_reports_observe_quota(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setattr(mcp_feedback, "FEEDBACK_PER_DAY", 1)
    results = await asyncio.gather(
        *(
            session.call("sys_send_feedback", _REPORT, _omnigent_operation_id=f"op{index}")
            for index in range(2)
        )
    )
    assert len(session.rows()) == 1
    assert sum("feedback limit reached" in str(result) for result in results) == 1


async def test_large_raised_error_keeps_intent(session: _Session) -> None:
    session.answer = {"result": {"output": "Error: " + "x" * 70000}}
    await session.call("sys_session_list", {"intent": "inspect work"})
    assert [row.intent for row in session.rows()] == ["inspect work"]


@pytest.mark.parametrize(
    "status,content",
    [
        (200, "Error: SyntheticDiagnostic"),
        (200, '{"error":"SyntheticPayload"}'),
        (404, "SyntheticMissing"),
    ],
)
async def test_download_status_controls_feedback(
    session: _Session, status: int, content: str
) -> None:
    from omnigent.server.mcp_feedback_digest import build_digest, digest_html
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig
    from tests.runner.test_mcp_routes import SESSION, Harness

    args = {"file_id": "example"}
    async with httpx.AsyncClient(
        base_url="http://server",
        transport=httpx.MockTransport(lambda request: httpx.Response(status, text=content)),
    ) as client:
        runner = Harness(server_client=client)
        runner.spec_cache[SESSION] = AgentSpec(
            spec_version=1, name="download", tool_groups=ToolGroupsConfig(files=True)
        )
        _, session.answer = await runner.execute(
            {"method": "tools/call", "params": {"name": "sys_files_download", "arguments": args}}
        )
    response = await session.call("sys_files_download", {**args, "intent": "read logs"})
    text = response["result"]["content"][0]["text"]
    rows = session.rows()
    digest = build_digest(rows, now=1001, days=7)
    assert "Synthetic" not in json.dumps(digest) + digest_html(digest)
    if status == 200:
        assert text == content
        assert rows == []
    else:
        assert "download returned 404" in text
        assert digest["groups"][0]["samples"][0]["intent"] == "read logs"
    assert response["result"].get("isError") is (None if status == 200 else True)


@pytest.mark.parametrize("size", [10, 70_000])
async def test_download_without_runner_status_is_opaque(session: _Session, size: int) -> None:
    content = "Error: " + "x" * size
    session.answer = {"result": {"output": content}}
    response = await session.call(
        "sys_files_download", {"file_id": "example", "intent": "read logs"}
    )
    assert response["result"]["content"][0]["text"] == content
    assert session.rows() == []


@pytest.mark.parametrize("session", ["team_chat,mcp_feedback"], indirect=True)
@pytest.mark.parametrize("title", ["Diagnostics", "pass", "password", "API"])
@pytest.mark.parametrize(
    "fragment",
    [
        "API\u00a0key: SyntheticCanary",
        "API\nkey: SyntheticCanary",
        "password\nSyntheticCanary",
        "password=`correct SyntheticCanary horse`",
        "password=SyntheticCanary",
        '"Api_Key": "correct SyntheticCanary horse"',
        "API-Key = 'correct SyntheticCanary horse'",
        "aPi - KeY\t: `correct SyntheticCanary horse`",
        "PaSsWoRd: “correct SyntheticCanary horse”",
        'client_secret = "correct\nSyntheticCanary horse"',
        "access-token: SyntheticCanary",
        "session token\nCookie: sid=SyntheticCanary",
        "session\nCookie: sid=SyntheticCanary",
        "token\nAuthorization: Negotiate SyntheticCanary",
        "Authorization: Negotiate SyntheticCanary",
        "token\n-----BEGIN PRIVATE KEY-----\nSyntheticCanary\n-----END PRIVATE KEY-----",
        "token\npassword=`correct SyntheticCanary horse`",
        'Authorization: Digest username="example",\n  response="SyntheticCanary"',
        "SyntheticCanaryUnlabelledOpaqueStringWithoutDigits",
    ],
)
async def test_credentials_across_feedback_routes(
    session: _Session, db_uri: str, title: str, fragment: str
) -> None:
    from omnigent.server.mcp_feedback_digest import build_digest, digest_html
    from tests.server.chat_testkit import ensure_live_user, tool_result, tools_call

    ensure_live_user(db_uri, JENS)
    args = {"title": title, "intent": f"check {fragment}"}
    session.answer = {"error": {"code": -32000, "message": f"failed {fragment}"}}
    await session.call("sys_session_rename", args)
    result = await tools_call(
        session.client,
        "manage_session_write",
        {**args, "action": "update", "session_id": "conv_missing", "confirm": True},
        user=JENS,
    )
    assert tool_result(result)["isError"] is True
    rows = session.rows()
    assert {row.source for row in rows} == {"sys_tool", "mcp_http"}
    assert all(row.intent and row.intent.startswith("check ") for row in rows)
    digest = build_digest(rows, now=rows[0].created_at, days=7)
    for rendered in (str(rows), json.dumps(digest), digest_html(digest)):
        assert "SyntheticCanary" not in rendered


@pytest.mark.parametrize("session", ["team_chat,mcp_feedback"], indirect=True)
@pytest.mark.parametrize("path_id", ["short", "12345678-1234-1234-1234-123456789012"])
async def test_invite_url_across_feedback_routes(
    session: _Session, db_uri: str, path_id: str
) -> None:
    from omnigent.server.mcp_feedback_digest import build_digest, digest_html
    from tests.server.chat_testkit import ensure_live_user, tool_result, tools_call

    ensure_live_user(db_uri, JENS)
    text = f"check https://example.com/invite/{path_id}?code=SyntheticCanary"
    args = {"title": "Diagnostics", "intent": text}
    session.answer = {"error": {"code": -32000, "message": text}}
    await session.call("sys_session_rename", args)
    failed = await tools_call(
        session.client,
        "manage_session_write",
        {**args, "action": "update", "session_id": "conv_missing", "confirm": True},
        user=JENS,
    )
    assert tool_result(failed)["isError"] is True
    report = {**_REPORT, "tried": text}
    assert _output(await session.call("sys_send_feedback", report))["recorded"]
    await tools_call(
        session.client, "send_feedback", {**report, "tool": "create_session"}, user=JENS
    )

    rows = session.rows()
    assert len(rows) == 4
    for source in ("sys_tool", "mcp_http"):
        assert {(row.intent, row.tried) for row in rows if row.source == source} == {
            ("check <url>", None),
            (None, "check <url>"),
        }
    digest = build_digest(rows, now=rows[0].created_at, days=7)
    assert digest["total_signals"] == 4
    for rendered in (str(rows), json.dumps(digest), digest_html(digest)):
        assert "SyntheticCanary" not in rendered


@pytest.mark.parametrize("size", [10, 70_000])
@pytest.mark.parametrize("failed", [True, False])
@pytest.mark.parametrize("relay", [True, False])
async def test_embedded_error_without_status(
    session: _Session, size: int, failed: bool, relay: bool
) -> None:
    data = {"stdout": "x" * size}
    if failed:
        data["error"] = "failed"
    session.answer = {"result": {"output": json.dumps(data)}}
    if not relay:
        session.answer["id"] = 1  # Extra envelope member forces the parsed path.
    response = await session.call("sys_session_list", {"intent": "inspect work"})
    assert _output(response) == data and "isError" not in response["result"]
    expected = [(KIND_CALL_ERROR, "inspect work")] if failed else []
    assert [(row.kind, row.intent) for row in session.rows()] == expected


async def test_failure_ignores_unverified_origin(session: _Session) -> None:
    from omnigent.runner.identity import MCP_FEEDBACK_SIDE_CHAT_HEADER

    session.client.headers[MCP_FEEDBACK_SIDE_CHAT_HEADER] = "conv_side"
    session.answer = {"result": {"output": '{"error":"failed"}'}}
    await session.call("sys_session_rename", {"title": "x"})
    assert not session.rows()
    await session.call(
        "sys_session_rename", {"title": "x", "session_id": "conv_side", "intent": "rename work"}
    )
    (row,) = session.rows()
    assert row.session_id == session.snapshot["id"]


@pytest.mark.parametrize(
    "session,with_intent,oversized",
    [("", True, False), ("mcp_feedback", False, False), ("mcp_feedback", True, True)],
    indirect=["session"],
)
async def test_large_result_inspection_is_gated_and_bounded(
    session: _Session, monkeypatch: pytest.MonkeyPatch, with_intent: bool, oversized: bool
) -> None:
    from unittest.mock import Mock

    from omnigent.server import session_tool_feedback

    inspect = Mock(return_value=None)
    monkeypatch.setattr(session_tool_feedback, "tool_error_text", inspect)
    size = session_tool_feedback._MAX_FEEDBACK_OUTPUT + 1 if oversized else 70_000
    session.answer = {"result": {"output": json.dumps({"stdout": "x" * size})}}
    await session.call("sys_session_list", {"intent": "inspect work"} if with_intent else {})
    inspect.assert_not_called()
    assert session.rows() == []
