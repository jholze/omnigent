"""``outputSchema``, ``structuredContent``, and recovery hints of the non-chat MCP tools.

Every sample is checked the way a strict client does it: a tool with an
``outputSchema`` must send ``structuredContent``, and whatever it sends,
errors included, must match that schema.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator
from sqlalchemy.orm import Session

import omnigent.server.mcp_endpoint as mcp_endpoint
from omnigent.db.db_models import SqlChatThread
from omnigent.db.utils import get_or_create_engine, now_epoch_us
from omnigent.runtime import pending_elicitations
from omnigent.server.chat_rate_limit import (
    note_bot_session_start,
    reset_chat_rate_limits,
    seconds_until_bot_session,
)
from omnigent.server.mcp_endpoint import ToolFailure, tool_definitions
from omnigent.server.mcp_error_hints import recovery
from omnigent.server.mcp_extensions import automation_tool_definitions, bot_push_tool_definitions
from omnigent.server.mcp_feedback import feedback_tool_definitions
from omnigent.server.mcp_output_schemas import OUTPUT_SCHEMAS
from omnigent.server.mcp_tool_meta import TOOLSET_BY_TOOL
from omnigent.stores.bot_push_store import DEAD_LETTER, BotPushStore, NewOutboxRow
from tests.server.chat_testkit import (
    JENS,
    channel_id,
    chat_client,
    create_account,
    result_json,
    rpc,
    tool_result,
    tools_call,
)
from tests.server.helpers import create_test_agent
from tests.server.test_mcp_automations import (
    _create_args,
    _env,
    _seed_runs,
    agent_id,
)
from tests.server.test_mcp_automations import client as automation_client
from tests.server.test_mcp_endpoint import (
    _bind_scripted,
    _confirmed_session,
    _unbind_scripted,
    mcp_app,
    mcp_client,
)

_ = (_env, agent_id, automation_client, chat_client, mcp_app, mcp_client)
_LEGACY = (None, "2024-11-05", "2025-03-26")
_STRUCTURED = ("2025-06-18", "2025-11-25", "2026-07-28")
_READ_HEAVY = "OMNIGENT_MCP_READ_HEAVY_OUTPUT"
_DISCOVERY_READS = {
    "list_hosts",
    "list_harnesses",
    "list_skills",
    "list_extensions",
    "get_extension",
}
_UNKNOWN_ID = "f" * 32


async def _checked(
    client: httpx.AsyncClient,
    name: str,
    arguments: dict[str, Any],
    *,
    protocol: str = "2025-11-25",
    token: str | None = None,
) -> dict[str, Any]:
    """Call *name* and return its structured content after the strict-client checks."""
    user = None if token else JENS
    result = tool_result(
        await tools_call(client, name, arguments, user=user, token=token, protocol=protocol)
    )
    assert result["content"][0]["text"]
    structured = result.get("structuredContent")
    assert isinstance(structured, dict), (name, result)
    Draft202012Validator(OUTPUT_SCHEMAS[name]).validate(structured)
    if not result.get("isError"):
        assert result_json(result) == structured, name
    return structured


async def _error(
    client: httpx.AsyncClient, name: str, arguments: dict[str, Any], **who: Any
) -> dict[str, Any]:
    """Structured error of a refused call; its hint must also be in the text block."""
    who = who or {"user": JENS}
    result = tool_result(await tools_call(client, name, arguments, **who))
    assert result["isError"] is True, result
    error = result["structuredContent"]
    if name in OUTPUT_SCHEMAS:
        Draft202012Validator(OUTPUT_SCHEMAS[name]).validate(error)
    error = error.get("error", error)
    if "hint" in error:
        assert error["hint"] in result["content"][0]["text"]
    return error


# --- schemas ---


def test_the_covered_toolsets_all_have_a_valid_object_schema() -> None:
    covered = {
        name
        for name, toolset in TOOLSET_BY_TOOL.items()
        if toolset in {"core", "automations", "bot_push"}
    }
    assert set(OUTPUT_SCHEMAS) == covered | _DISCOVERY_READS
    for name, schema in OUTPUT_SCHEMAS.items():
        Draft202012Validator.check_schema(schema)
        # Clients drop the whole catalog when one root is not an object schema.
        assert schema["type"] == "object", name
        assert all(isinstance(value, dict) for value in schema["properties"].values()), name


def test_a_schema_refuses_a_result_of_another_shape() -> None:
    for name, schema in OUTPUT_SCHEMAS.items():
        validator = Draft202012Validator(schema)
        assert not validator.is_valid({}), name
        assert not validator.is_valid({"unexpected": 1}), name
        writes = {"required": ["dry_run", "method", "path", "body"]} in schema["anyOf"]
        catalog = [
            *tool_definitions(),
            *automation_tool_definitions(),
            *bot_push_tool_definitions(),
            *feedback_tool_definitions(),
        ]
        (tool,) = [tool for tool in catalog if tool["name"] == name]
        assert writes is ("confirm" in tool["inputSchema"]["properties"]), name


@pytest.mark.parametrize("protocol", [*_LEGACY, *_STRUCTURED])
async def test_only_newer_protocols_see_schemas(
    chat_client: httpx.AsyncClient, protocol: str | None
) -> None:
    listed = tool_result(await rpc(chat_client, "tools/list", user=JENS, protocol=protocol))
    schemas = {
        tool["name"]: tool["outputSchema"] for tool in listed["tools"] if "outputSchema" in tool
    }
    if protocol in _LEGACY:
        assert schemas == {}
        return
    listed_names = {tool["name"] for tool in listed["tools"]}
    expected = (set(OUTPUT_SCHEMAS) & listed_names) - {"get_session_items"}
    assert {name for name in schemas if not name.startswith("chat_")} == expected
    assert schemas["health"] == OUTPUT_SCHEMAS["health"]


@pytest.mark.parametrize("protocol", [*_LEGACY, *_STRUCTURED])
async def test_text_is_the_same_on_every_protocol(
    chat_client: httpx.AsyncClient, protocol: str | None
) -> None:
    result = tool_result(await tools_call(chat_client, "health", {}, protocol=protocol, user=JENS))
    assert result["content"] == [{"type": "text", "text": '{"status":"ok"}'}]
    if protocol in _LEGACY:
        assert set(result) == {"content"}
    else:
        assert result["structuredContent"] == {"status": "ok"}


# --- samples from the real routes ---


async def test_core_and_discovery_samples_match_their_schema(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_READ_HEAVY, "full")
    app = mcp_client._transport.app  # type: ignore[attr-defined]
    app.state.host_store.upsert_on_connect(
        "a" * 32, "laptop", "local", configured_harnesses={"codex": True}
    )
    project = await mcp_client.post(
        "/v1/projects", json={"name": "Alpha", "config": {"workspace": "/tmp/alpha"}}
    )
    assert project.status_code < 300, project.text
    bound = await create_test_agent(mcp_client, name="schema-agent")
    session = {"session_id": bound["_session_id"]}
    agent = {"agent_id": bound["id"]}
    pending_elicitations.record_publish(
        session["session_id"],
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_schema",
            "params": {"message": "Allow?", "phase": "tool"},
        },
    )
    elicitation = {**session, "elicitation_id": "elicit_schema"}

    for name in ("health", "info", "list_harnesses", "list_extensions", "approvals_pending"):
        await _checked(mcp_client, name, {})
    # User agents are a separate list; session agents are not in the server list.
    assert "data" in await _checked(mcp_client, "list_agents", {})
    assert (await _checked(mcp_client, "list_hosts", {}))["hosts"][0]["name"] == "laptop"
    assert (await _checked(mcp_client, "list_projects", {}))["data"][0]["workspace"]
    assert (await _checked(mcp_client, "list_sessions", {}))["data"]
    assert (await _checked(mcp_client, "get_session", session))["status"] == "idle"
    pending = await _checked(mcp_client, "get_elicitation", elicitation)
    assert pending["status"] == "pending"

    preview = await _checked(mcp_client, "create_session", agent)
    assert preview["dry_run"] is True
    created = await _checked(mcp_client, "create_session", {**agent, "confirm": True})
    assert created["session"]["id"]
    for name, arguments in (
        ("interrupt_turn", session),
        ("stop_session", session),
        ("answer_elicitation", {**elicitation, "action": "accept"}),
    ):
        assert (await _checked(mcp_client, name, arguments))["dry_run"] is True
        done = await _checked(mcp_client, name, {**arguments, "confirm": True})
        assert "queued" in done, (name, done)


@pytest.mark.parametrize("script", ["reply", "elicitation", "timeout"])
async def test_a_watched_turn_matches_its_schema(
    mcp_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    monkeypatch.setenv(_READ_HEAVY, "full")
    session_id = await _confirmed_session(mcp_client, f"schema-{script}")
    sessions_module, original, runner = await _bind_scripted(session_id, script)
    message = {"session_id": session_id, "text": "ping", "confirm": True}
    try:
        turn = await _checked(
            mcp_client,
            "send_message",
            {**message, "wait": True, "timeout_seconds": 1 if script == "timeout" else 15},
        )
        assert turn["timed_out"] is (script == "timeout")
        assert (turn["needs_input"] is not None) is (script == "elicitation")
        items = await _checked(mcp_client, "get_session_items", {"session_id": session_id})
        assert items["data"]
    finally:
        await _unbind_scripted(sessions_module, original, runner)


async def test_automation_samples_match_their_schema(
    automation_client: httpx.AsyncClient, agent_id: str, db_uri: str
) -> None:
    client = automation_client
    create = _create_args(agent_id)
    assert (await _checked(client, "automation_create", create))["dry_run"] is True
    created = await _checked(client, "automation_create", {**create, "confirm": True})
    task = {"automation_id": created["id"]}
    _seed_runs(db_uri, created["id"], 1)

    assert (await _checked(client, "automation_list", {}))["automations"]
    assert (await _checked(client, "automation_get", task))["prompt"] == create["prompt"]
    runs = await _checked(client, "automation_runs_list", task)
    assert runs["runs"][0]["status"] == "succeeded"
    for name, arguments, key in (
        ("automation_update", {**task, "pause": True}, "state"),
        ("automation_run_now", task, "triggered"),
        ("automation_delete", task, "deleted"),
    ):
        assert (await _checked(client, name, arguments))["dry_run"] is True
        assert key in await _checked(client, name, {**arguments, "confirm": True})


async def test_bot_push_samples_match_their_schema(
    chat_client: httpx.AsyncClient, db_uri: str
) -> None:
    created = (await create_account(chat_client, JENS, "push-bot")).json()
    account_id = created["account"]["id"]
    event_id = "e" * 32
    BotPushStore(db_uri).enqueue(
        [NewOutboxRow(event_id, account_id, "chat.mention", "{}", 1, status=DEAD_LETTER)], now_us=1
    )
    account = {"account_id": account_id}

    assert (await _checked(chat_client, "bot_push_deliveries", {}))["data"]
    listed = await _checked(chat_client, "bot_push_deliveries", account)
    assert listed["data"][0]["event_id"] == event_id
    for name, arguments in (
        ("bot_push_retry", {**account, "event_id": event_id}),
        ("bot_push_rotate_secret", account),
    ):
        assert (await _checked(chat_client, name, arguments))["dry_run"] is True
        done = await _checked(chat_client, name, {**arguments, "confirm": True})
        assert "dry_run" not in done


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        (
            "list_skills",
            {"skills": [{"name": "triage", "description": "Sort issues"}], "warnings": ["x"]},
        ),
        (
            "get_extension",
            {"object": "extension", "id": "a.b", "version": "1", "pages": [], "permissions": []},
        ),
        (
            "approvals_pending",
            {
                "data": [
                    {
                        "elicitation_id": "e1",
                        "session_id": "s1",
                        "project_id": "p1",
                        "risk_class": "R2",
                        "rule_id": "r",
                        "tool_name": "Bash",
                        "args_summary": {},
                        "status": "pending_bot",
                        "created_at": 1,
                        "deadline_at": 2,
                        "resolve": {},
                    }
                ]
            },
        ),
    ],
)
async def test_samples_that_need_a_live_host_match_their_schema(
    chat_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, name: str, payload: Any
) -> None:
    async def fake(*_args: Any) -> Any:
        return payload

    monkeypatch.setattr(mcp_endpoint, "_call_tool", fake)
    arguments = {"extension_id": "a.b"} if name == "get_extension" else {}
    assert await _checked(chat_client, name, arguments) == payload


async def test_an_oversized_result_still_matches_its_schema(
    chat_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_MAX_RESPONSE_BYTES", "512")
    for name in ("info", "list_harnesses"):
        assert (await _checked(chat_client, name, {}))["truncated"] is True


# --- read-heavy tools send one full copy ---

_ITEMS = {
    "object": "list",
    "data": [{"id": "i2", "text": "long text " * 40}, {"id": "i1"}],
    "first_id": "i2",
    "last_id": "i1",
    "has_more": False,
}
_FILE = {"content": "line\n" * 100}
_READ_HEAVY_CALLS = [
    ("get_session_items", {"session_id": "s1"}, _ITEMS),
    ("session_workspace_read", {"session_id": "s1", "action": "read", "path": "a"}, _FILE),
    ("session_workspace", {"session_id": "s1", "action": "diff", "path": "a"}, _FILE),
]


@pytest.mark.parametrize("mode", [None, "", "nonsense", "text", "compact", "full"])
@pytest.mark.parametrize(("name", "arguments", "payload"), _READ_HEAVY_CALLS)
async def test_read_heavy_results_are_doubled_only_on_request(
    chat_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    mode: str | None,
    name: str,
    arguments: dict[str, Any],
    payload: dict[str, Any],
) -> None:
    async def fake(*_args: Any) -> Any:
        return payload

    monkeypatch.setattr(mcp_endpoint, "_call_tool", fake)
    monkeypatch.delenv(_READ_HEAVY, raising=False)
    if mode is not None:
        monkeypatch.setenv(_READ_HEAVY, mode)

    legacy = tool_result(
        await tools_call(chat_client, name, arguments, user=JENS, protocol="2025-03-26")
    )
    assert set(legacy) == {"content"}
    assert result_json(legacy) == payload

    result = tool_result(await tools_call(chat_client, name, arguments, user=JENS))
    text = result["content"][0]["text"]
    assert text.startswith("UNTRUSTED CONTENT")
    if mode == "full":
        assert result["structuredContent"] == result_json(result) == payload
    elif mode == "compact":
        assert result["structuredContent"] == payload
        assert "long text" not in text and "line" not in text
        assert len(text) < 300
        assert "structuredContent" in result_json(result)["note"]
    else:
        assert result == legacy

    if name in OUTPUT_SCHEMAS and "structuredContent" in result:
        Draft202012Validator(OUTPUT_SCHEMAS[name]).validate(result["structuredContent"])

    listed = tool_result(await rpc(chat_client, "tools/list", user=JENS, protocol="2025-11-25"))
    (items,) = [tool for tool in listed["tools"] if tool["name"] == "get_session_items"]
    assert ("outputSchema" in items) is (mode in {"compact", "full"})


# --- recovery hints ---


@pytest.mark.parametrize(
    ("name", "arguments", "code", "parts"),
    [
        ("get_session", {}, "invalid_arguments", ["session_id", "list_sessions"]),
        ("get_session", {"session_id": 7}, "invalid_arguments", ["session_id", "list_sessions"]),
        ("get_session", {"session_id": _UNKNOWN_ID}, "not_found", ["session_id", "list_sessions"]),
        ("get_session", {"session_id": "nope"}, "not_found", ["session_id", "list_sessions"]),
        ("project_read", {"action": "get"}, "invalid_arguments", ["project_id", "list_projects"]),
        (
            "project_read",
            {"action": "get", "project_id": _UNKNOWN_ID},
            "not_found",
            ["project_id", "list_projects"],
        ),
        ("create_session", {}, "invalid_arguments", ["agent_id", "list_agents"]),
        (
            "create_session",
            {"agent_name": "x"},
            "invalid_arguments",
            ["agent_name", "list_agents"],
        ),
        (
            "create_session",
            {"agent_id": _UNKNOWN_ID, "confirm": True},
            "not_found",
            ["agent_id", "list_agents"],
        ),
        (
            "list_sessions",
            {"limit": "5"},
            "invalid_arguments",
            ["limit", "integer from 1 to 1000"],
        ),
        ("list_sessions", {"kind": "x"}, "invalid_arguments", ["kind", "default, sub_agent, any"]),
        ("list_sessions", {"nope": 1}, "invalid_arguments", ["Remove nope", "search_query"]),
        ("health", {"x": 1}, "invalid_arguments", ["Remove x", "no arguments"]),
        (
            "send_message",
            {"session_id": "s", "text": "t", "confirm": "true"},
            "invalid_arguments",
            ["confirm", "boolean true"],
        ),
        ("send_message", {"session_id": "s"}, "invalid_arguments", ["text", "string"]),
        ("project_read", {"action": "x"}, "invalid_arguments", ["action", "get, order, usage"]),
        ("get_extension", {"extension_id": "x"}, "not_found", ["extension_id", "list_extensions"]),
        (
            "create_session",
            {"agent_id": "a", "message": ""},
            "invalid_arguments",
            ["Set message to a non-empty string"],
        ),
        (
            "session_comments_write",
            {"session_id": "s", "action": "send", "comment_ids": []},
            "invalid_arguments",
            ["Set comment_ids to a non-empty list of strings"],
        ),
        (
            "session_comments_write",
            {"session_id": "s", "action": "delete", "comment_id": "a/b"},
            "invalid_arguments",
            ["Set comment_id to an id without spaces, slashes"],
        ),
        (
            "list_sessions",
            {"project": "Alpha", "project_id": _UNKNOWN_ID},
            "invalid_arguments",
            ["Pass only project_id or project"],
        ),
        (
            "create_session",
            {"agent_name": "a", "name": "b"},
            "invalid_arguments",
            ["Pass only agent_id or agent_name"],
        ),
    ],
)
async def test_a_fixable_call_names_the_argument_and_where_to_look(
    mcp_client: httpx.AsyncClient,
    name: str,
    arguments: dict[str, Any],
    code: str,
    parts: list[str],
) -> None:
    error = await _error(mcp_client, name, arguments)
    assert (error["code"], error["retryable"]) == (code, True)
    for part in parts:
        assert part in error["hint"], error


async def test_a_missing_file_does_not_blame_the_session(mcp_client: httpx.AsyncClient) -> None:
    session_id = (await create_test_agent(mcp_client, name="hint-files"))["_session_id"]
    missing = {"action": "get", "session_id": session_id, "file_id": _UNKNOWN_ID}
    error = await _error(mcp_client, "session_files_read", missing)
    assert "file_id" in error["hint"]
    assert "session_id" not in error["hint"]


@pytest.mark.parametrize(
    ("message", "arguments", "named"),
    [
        ("Session not found", {"session_id": "s", "path": "p"}, ["session_id"]),
        ("Agent not found: 'x'", {"agent_id": "x", "host_id": "h"}, ["agent_id"]),
        ("Scheduled task not found", {"automation_id": "a"}, ["automation_id"]),
        ("Not found.", {"session_id": "s", "file_id": "f"}, ["session_id", "file_id"]),
        ("channel not found", {"channel": "#x"}, ["channel"]),
        # The id is right and something else is missing, or it is unclear which id is wrong.
        ("Path 'missing.txt' not found", {"session_id": "s", "path": "missing.txt"}, None),
        ("Path 'session not found' not found", {"session_id": "s", "path": "p"}, None),
        (
            "Path 'a.md' is not in the changed-files registry for this session",
            {"session_id": "s", "path": "a.md"},
            None,
        ),
        ("path does not exist", {"host_id": "h", "path": "/x"}, None),
        ("Environment 'e' not found", {"session_id": "s", "environment_id": "e"}, None),
        ("session agent not found", {"session_id": "s"}, None),
        ("Policy not found", {"session_id": "s", "policy_id": "p"}, None),
        ("Not found.", {"session_id": "s", "comment_id": "c"}, None),
        ("Not found.", {"session_id": "s", "comment_ids": ["c"]}, None),
        ("Not Found", {"session_id": "s"}, None),
        ("Agent not found: 'x'", {"session_id": "s"}, None),
    ],
)
def test_a_not_found_hint_names_only_the_id_that_is_wrong(
    message: str, arguments: dict[str, Any], named: list[str] | None
) -> None:
    advice = recovery(
        code="not_found", http_status=404, message=message, next_step=None, args=arguments
    )
    if named is None:
        assert advice is None
        return
    assert advice is not None and advice.retryable is True
    assert [name for name in arguments if name in advice.hint] == named


async def test_a_missing_path_sends_no_hint(
    chat_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def missing(*_args: Any) -> Any:
        raise ToolFailure("Path 'missing.txt' not found", code="not_found", http_status=404)

    monkeypatch.setattr(mcp_endpoint, "_call_tool", missing)
    call = {"session_id": "s1", "action": "read", "path": "missing.txt"}
    error = await _error(chat_client, "session_workspace_read", call)
    assert error == {"code": "not_found", "message": "Path 'missing.txt' not found"}


async def test_an_automation_error_keeps_its_code_and_gains_a_hint(
    automation_client: httpx.AsyncClient,
) -> None:
    missing = await _error(automation_client, "automation_get", {"automation_id": _UNKNOWN_ID})
    assert missing["code"] == "not_found"
    assert missing["http_status"] == 404
    assert missing["retryable"] is True
    assert "automation_list" in missing["hint"]
    both = {"automation_id": "a", "pause": True, "resume": True}
    refused = await _error(automation_client, "automation_update", both)
    assert (refused["code"], refused["retryable"]) == ("error", True)


@pytest.mark.parametrize(
    ("query", "name", "code", "part"),
    [
        ("toolsets=core", "list_hosts", "toolset_not_enabled", "Add workspace to ?toolsets="),
        ("read_only=true", "stop_session", "read_only_mode", "Remove read_only"),
    ],
)
async def test_a_url_refusal_is_final_and_says_what_to_change(
    chat_client: httpx.AsyncClient, query: str, name: str, code: str, part: str
) -> None:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }
    headers = {"X-Forwarded-Email": JENS}
    results = {}
    for protocol in ("2025-03-26", "2025-11-25"):
        response = await chat_client.post(
            f"/mcp?{query}", json=body, headers={**headers, "MCP-Protocol-Version": protocol}
        )
        results[protocol] = tool_result(response)
    error = results["2025-11-25"]["structuredContent"]
    assert (error["code"], error["retryable"]) == (code, False)
    assert part in error["hint"]
    # The sentence was already in the message, so the text is the same on both.
    assert results["2025-11-25"]["content"] == results["2025-03-26"]["content"]
    assert set(results["2025-03-26"]["structuredContent"]) == {"code", "message"}


@pytest.mark.parametrize(
    ("preset", "name", "code", "needs"),
    [
        ("observer", "stop_session", "read_only_mode", "lead or admin"),
        ("lead", "policy_write", "toolset_not_enabled", "mcp_preset admin"),
    ],
)
async def test_a_preset_refusal_names_the_presets_that_would_do(
    chat_client: httpx.AsyncClient, preset: str, name: str, code: str, needs: str
) -> None:
    created = (await create_account(chat_client, JENS, "preset-bot")).json()
    changed = await chat_client.patch(
        f"/v1/agent-accounts/{created['account']['id']}",
        json={"mcp_preset": preset},
        headers={"X-Forwarded-Email": JENS},
    )
    assert changed.status_code == 200, changed.text
    error = await _error(chat_client, name, {"confirm": True}, token=created["token"])
    assert (error["code"], error["retryable"]) == (code, False)
    assert needs in error["hint"]


@pytest.mark.parametrize(
    ("name", "arguments", "message", "hint"),
    [
        (
            "chat_read",
            {},
            "channel is required",
            "Set channel to a value from chat_list_channels.",
        ),
        (
            "chat_read",
            {"channel": "team chat"},
            "channel contains invalid characters",
            "Set channel to a value from chat_list_channels.",
        ),
        (
            "chat_read",
            {"channel": "c1", "tail": "yes"},
            "tail must be a boolean",
            "Set tail to true or false.",
        ),
        (
            "chat_open_dm",
            {"principals": "ada"},
            "principals must be an array of strings",
            "Set principals to a list of strings.",
        ),
    ],
)
async def test_a_wrong_chat_argument_has_a_hint(
    chat_client: httpx.AsyncClient,
    name: str,
    arguments: dict[str, Any],
    message: str,
    hint: str,
) -> None:
    error = await _error(chat_client, name, arguments)
    assert error == {
        "code": "validation_error",
        "http_status": 422,
        "message": message,
        "retryable": True,
        "hint": hint,
    }
    legacy = tool_result(
        await tools_call(chat_client, name, arguments, user=JENS, protocol="2025-03-26")
    )
    text = f"validation_error: {message}"
    assert legacy == {"content": [{"type": "text", "text": text}], "isError": True}


async def test_a_chat_error_keeps_its_code_and_gains_a_hint(
    chat_client: httpx.AsyncClient,
) -> None:
    unknown = await _error(chat_client, "chat_read", {"nope": 1})
    assert (unknown["code"], unknown["retryable"]) == ("invalid_arguments", True)
    general = await channel_id(chat_client, JENS, "general")
    wrong = await _error(chat_client, "chat_read", {"channel": general, "limit": 0})
    assert wrong["code"] == "validation_error"
    assert "integer from 1 to 100" in wrong["hint"]
    empty = await _error(chat_client, "chat_post", {"channel": general, "body": ""})
    assert (empty["message"], empty["hint"]) == (
        "text is required",
        "Set body to a non-empty string.",
    )


@pytest.mark.parametrize("protocol", _LEGACY)
async def test_older_protocols_keep_their_errors(
    mcp_client: httpx.AsyncClient, protocol: str | None
) -> None:
    async def failure(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return tool_result(await tools_call(mcp_client, name, arguments, protocol=protocol))

    def expected(message: str, code: str | None = None) -> dict[str, Any]:
        structured = {"structuredContent": {"code": code, "message": message}} if code else {}
        return {"content": [{"type": "text", "text": message}], **structured, "isError": True}

    assert await failure("get_session", {}) == expected("session_id is required")
    assert await failure("get_session", {"session_id": _UNKNOWN_ID}) == expected(
        "Session not found", "not_found"
    )
    assert await failure("health", {"x": 1}) == expected(
        "invalid arguments for health: unknown argument x", "invalid_arguments"
    )


# --- bot session quota ---


def test_quota_wait_is_until_enough_starts_leave_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day, second = 24 * 3600, 1_000_000
    now = 10 * day * second
    stored = [now - (day - offset) * second for offset in (100, 200, 300)]
    monkeypatch.setenv("OMNIGENT_BOT_SESSION_QUOTA", "2")
    reset_chat_rate_limits()
    note_bot_session_start("bot", at_us=now - (day - 50) * second)

    # Four starts against a cap of two: the third oldest has to expire.
    assert seconds_until_bot_session("bot", lambda n: stored[:n], 3, now_us=now) == 200
    # Another account's starts do not count.
    assert seconds_until_bot_session("other", lambda n: stored[:n], 2, now_us=now) == 100
    assert seconds_until_bot_session("bot", None, 0, now_us=now) == 50
    reset_chat_rate_limits()


async def test_quota_refusal_says_how_long_to_wait(
    chat_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_BOT_SESSION_QUOTA", "1")
    created = (await create_account(chat_client, JENS, "quota-bot")).json()
    general = await channel_id(chat_client, JENS, "general")
    started = now_epoch_us() - 23 * 3600 * 1_000_000
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlChatThread(
                root_message_id="a" * 32,
                channel_id=general,
                reply_count=0,
                participants="[]",
                bot_streak=0,
                agent_state="active",
                session_id="b" * 32,
                caller_id=JENS,
                started_by_agent_account_id=created["account"]["id"],
                start_requested_at=started,
                updated_at=started,
            )
        )
        session.commit()

    call = {"agent_name": "coder", "confirm": True}
    error = await _error(chat_client, "create_session", call, token=created["token"])
    assert (error["code"], error["http_status"]) == ("bot_session_quota", 409)
    assert error["retryable"] is True
    assert 3500 <= error["retry_after_seconds"] <= 3600
    assert f"Wait {error['retry_after_seconds']} seconds" in error["hint"]

    legacy = tool_result(
        await tools_call(
            chat_client, "create_session", call, token=created["token"], protocol="2025-03-26"
        )
    )
    text = "bot_session_quota: bot session quota exceeded"
    assert legacy == {"content": [{"type": "text", "text": text}], "isError": True}
