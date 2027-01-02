"""What the runner offers in-session agents while the server collects feedback."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from types import SimpleNamespace
from typing import Any

import httpx
import jsonschema
import pytest

from omnigent.runner import journal_tools, tool_dispatch
from omnigent.runner.journal_tools import (
    record_feedback_answer,
    record_server_features,
    server_agent_feedback_enabled,
    server_features_all_on,
)
from omnigent.runner.tool_dispatch import (
    build_native_relay_tool_schemas,
    builtin_sys_tool_names,
    execute_tool,
    shape_feedback_tool_schemas,
)
from omnigent.spec.types import AgentSpec
from omnigent.tools import ToolManager

_SPEC = AgentSpec(spec_version=1, spawn=True)


def _nested() -> list[dict[str, Any]]:
    return ToolManager(_SPEC).get_tool_schemas()


def _flat() -> list[dict[str, Any]]:
    return build_native_relay_tool_schemas(_SPEC)


def _functions(schemas: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {function["name"]: function for s in schemas for function in [s.get("function", s)]}


@pytest.mark.parametrize("build", [_nested, _flat], ids=["request-tools", "native-relay"])
def test_only_sys_tools_get_an_optional_intent(build: Any) -> None:
    schemas = build()
    before = copy.deepcopy(schemas)

    shaped = _functions(shape_feedback_tool_schemas(schemas, enabled=True))

    assert schemas == before  # the session's cached schemas stay as they are
    assert "sys_send_feedback" in shaped
    for name, function in _functions(before).items():
        parameters = copy.deepcopy(shaped[name]["parameters"])
        jsonschema.Draft202012Validator.check_schema(parameters)
        if name in builtin_sys_tool_names():
            intent = parameters["properties"].pop("intent")
            assert (intent["type"], intent["maxLength"]) == ("string", 200)
            assert "intent" not in parameters.get("required", [])
            expected = {"properties": {}, **function["parameters"]}
        else:
            expected = function["parameters"]
        assert parameters == expected, name


@pytest.mark.parametrize("build", [_nested, _flat], ids=["request-tools", "native-relay"])
def test_with_the_feature_off_the_tools_are_as_before(build: Any) -> None:
    schemas = build()

    shaped = shape_feedback_tool_schemas(schemas, enabled=False)

    assert shaped == [s for s in schemas if s.get("function", s)["name"] != "sys_send_feedback"]
    assert len(shaped) == len(schemas) - 1


def test_no_sys_tool_has_an_intent_of_its_own() -> None:
    """The server takes ``intent`` out of every ``sys_*`` call, so none may need it."""
    owners = [
        name
        for name, function in _functions(_nested()).items()
        if name.startswith("sys_") and "intent" in function["parameters"].get("properties", {})
    ]
    assert owners == []


@pytest.mark.asyncio
async def test_a_background_call_runs_without_its_intent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither the policy check nor the target of ``sys_call_async`` sees an ``intent``."""
    seen: list[str] = []
    checked: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/policies/evaluate"):
            checked.append(json.loads(request.content)["event"]["data"]["arguments"])
            return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"})
        return httpx.Response(404, json={})

    async def query(tool_name: str, arguments: str, **_kwargs: Any) -> str:
        seen.append(arguments)
        return "{}"

    monkeypatch.setattr(tool_dispatch, "_execute_session_query_tool", query)
    tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] = {}
    target = {"visibility": "mine", "intent": "look around"}

    transport = httpx.MockTransport(server)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        handle = json.loads(
            await execute_tool(
                tool_name="sys_call_async",
                arguments=json.dumps({"tool": "sys_session_list", "args": json.dumps(target)}),
                server_client=client,
                agent_spec=_SPEC,
                conversation_id="conv_feedback",
                session_inbox=asyncio.Queue(),
                session_async_tasks=tasks,
            )
        )
        await tasks[handle["handle_id"]][0]

    assert checked == [{"visibility": "mine"}]
    assert [json.loads(arguments) for arguments in seen] == [{"visibility": "mine"}]


@pytest.mark.asyncio
async def test_the_runner_never_answers_a_report_itself() -> None:
    output = await execute_tool(
        tool_name="sys_send_feedback",
        arguments=json.dumps({"tool": "general", "tried": "x", "happened": "y"}),
        agent_spec=_SPEC,
        conversation_id="conv_feedback",
    )
    assert "call it directly" in json.loads(output)["error"]


@pytest.mark.asyncio
async def test_the_flag_is_read_from_the_server_and_an_older_one_counts_as_off() -> None:
    features: dict[str, bool] = {}

    def info(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"features": features})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(info), base_url="http://server"
    ) as client:
        assert await server_agent_feedback_enabled(client) is False
        from unittest.mock import patch

        from omnigent.server import feature_flags

        for enabled in (True, False):
            flags = feature_flags.resolve_feature_flags(
                {"OMNIGENT_FEATURES": "mcp_feedback" if enabled else "-mcp_feedback"}
            )
            with patch.object(feature_flags, "_serving_feature_flags", lambda flags=flags: flags):
                record_feedback_answer(client, feature_flags.feedback_turn_flag()["mcp_feedback"])
            record_server_features(client, {"chrome_browser": True})
            assert await server_agent_feedback_enabled(client) is enabled
        record_feedback_answer(client, True)
        record_feedback_answer(client, None)
        assert await server_agent_feedback_enabled(client) is False
    assert await server_agent_feedback_enabled(None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier_read", [None, False, True])
@pytest.mark.parametrize("answer", ["on", "off", "unavailable"])
async def test_an_on_answer_is_confirmed_again_after_a_minute(
    monkeypatch: pytest.MonkeyPatch, answer: str, earlier_read: bool | None
) -> None:
    """A long turn hears that the server turned feedback off, with one read a minute."""
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(journal_tools, "time", SimpleNamespace(monotonic=lambda: clock.now))
    reads: list[float] = []
    current = {"features": {"mcp_feedback": earlier_read, "workflows": True}}
    status = 200

    def info(_request: httpx.Request) -> httpx.Response:
        reads.append(clock.now)
        return httpx.Response(status, json=current)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(info), base_url="http://server"
    ) as client:
        if earlier_read is not None:
            assert await server_agent_feedback_enabled(client) is earlier_read
        record_feedback_answer(client, True)
        # A stamp for another feature must not count as an answer for this one.
        record_server_features(client, {"chrome_browser": True})
        reads.clear()
        clock.now += 59
        assert await server_agent_feedback_enabled(client) is True
        assert reads == []

        status = 503 if answer == "unavailable" else 200
        current["features"]["mcp_feedback"] = answer == "on"
        clock.now += 1
        for _ in range(3):
            assert await server_agent_feedback_enabled(client) is (answer == "on")
            clock.now += 19
        assert len(reads) == 1

        # A minute after the last read, an answer that was not "off" is read again.
        clock.now += 3
        status = 200
        current["features"]["mcp_feedback"] = True
        assert await server_agent_feedback_enabled(client) is (answer != "off")
        assert len(reads) == (1 if answer == "off" else 2)

        reads.clear()
        record_feedback_answer(client, True)
        assert await server_agent_feedback_enabled(client) is True
        assert reads == []


@pytest.mark.asyncio
async def test_a_failed_feedback_read_leaves_other_features_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(journal_tools, "time", SimpleNamespace(monotonic=lambda: clock.now))
    status = 200

    def info(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"features": {"chrome_browser": True}})

    async def chrome_enabled() -> bool:
        return await server_features_all_on(
            client, ("chrome_browser",), keep_last_on_failure=False, retry_failed_after_s=30
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(info), base_url="http://server"
    ) as client:
        assert await chrome_enabled() is True
        record_feedback_answer(client, True)
        clock.now += 60
        status = 503
        assert await server_agent_feedback_enabled(client) is False
        assert await chrome_enabled() is True


@pytest.mark.asyncio
async def test_without_a_message_a_failed_read_counts_as_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status = 200

    def info(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"features": {"mcp_feedback": True}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(info), base_url="http://server"
    ) as client:
        assert await server_agent_feedback_enabled(client) is True
        status = 503
        later = time.monotonic() + 61
        monkeypatch.setattr(journal_tools, "time", SimpleNamespace(monotonic=lambda: later))
        assert await server_agent_feedback_enabled(client) is False


@pytest.mark.asyncio
async def test_a_message_during_the_read_wins_over_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(journal_tools, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def info(_request: httpx.Request) -> httpx.Response:
        record_feedback_answer(client, True)
        return httpx.Response(200, json={"features": {"mcp_feedback": False}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(info), base_url="http://server"
    ) as client:
        record_feedback_answer(client, True)
        clock.now += 60
        assert await server_agent_feedback_enabled(client) is True
