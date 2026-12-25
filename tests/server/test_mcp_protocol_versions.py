"""Protocol negotiation, header checks, and unknown methods (T-126)."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlChatMessage
from omnigent.db.utils import get_or_create_engine
from omnigent.server.mcp_tool_meta import MIXED_ALIASES
from tests.server.chat_testkit import (
    JENS,
    add_member,
    channel_id,
    chat_client,
    create_account,
    rpc,
    tool_result,
    tools_call,
)

_ = chat_client

_STATELESS = "2026-07-28"
_STATELESS_META = {"_meta": {"io.modelcontextprotocol/protocolVersion": _STATELESS}}


async def test_ac_097a_supported_initialize_versions_are_echoed(chat_client) -> None:
    for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", _STATELESS):
        response = await rpc(
            chat_client,
            "initialize",
            {"protocolVersion": version},
            user=JENS,
            protocol=version,
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"]["protocolVersion"] == version
        assert response.headers["MCP-Protocol-Version"] == version
        assert "error" not in response.json()


async def test_ac_097b_future_initialize_version_answers_2025_11_25(chat_client) -> None:
    response = await rpc(
        chat_client,
        "initialize",
        {"protocolVersion": "2099-01-01"},
        user=JENS,
        protocol="2025-11-25",
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["protocolVersion"] == "2025-11-25"
    assert "error" not in response.json()


async def test_initialize_without_a_version_uses_the_request_version(chat_client) -> None:
    for protocol, expected in ((None, "2025-11-25"), (_STATELESS, _STATELESS)):
        response = await rpc(chat_client, "initialize", {}, user=JENS, protocol=protocol)
        assert tool_result(response)["protocolVersion"] == expected
        assert response.headers["MCP-Protocol-Version"] == expected


@pytest.mark.parametrize(
    ("params", "protocol"),
    [({}, _STATELESS), (_STATELESS_META, None), (_STATELESS_META, _STATELESS)],
    ids=["header", "meta", "both"],
)
async def test_stateless_requests_need_no_initialize(chat_client, params, protocol) -> None:
    listed = await rpc(chat_client, "tools/list", params, user=JENS, protocol=protocol)
    tools = {tool["name"]: tool for tool in tool_result(listed)["tools"]}
    assert "outputSchema" in tools["chat_list_channels"]
    assert listed.headers["MCP-Protocol-Version"] == _STATELESS

    called = await rpc(
        chat_client,
        "tools/call",
        {**params, "name": "chat_list_channels", "arguments": {}},
        user=JENS,
        protocol=protocol,
    )
    assert "structuredContent" in tool_result(called)
    assert called.headers["MCP-Protocol-Version"] == _STATELESS

    failed = await rpc(chat_client, "foo/bar", params, user=JENS, protocol=protocol)
    assert failed.json()["error"]["code"] == -32601
    assert failed.headers["MCP-Protocol-Version"] == _STATELESS


async def test_handshake_era_requests_are_not_echoed_or_upgraded(chat_client) -> None:
    unknown_meta = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2099-01-01"}}
    for params in ({}, {"_meta": None}, {"_meta": "2026-07-28"}, unknown_meta):
        response = await rpc(chat_client, "tools/list", params, user=JENS)
        assert all("outputSchema" not in tool for tool in tool_result(response)["tools"])
        assert "MCP-Protocol-Version" not in response.headers
    response = await rpc(chat_client, "tools/list", user=JENS, protocol="2025-11-25")
    assert "MCP-Protocol-Version" not in response.headers


async def test_stateless_meta_does_not_rescue_an_unsupported_header(chat_client) -> None:
    response = await rpc(
        chat_client, "tools/list", _STATELESS_META, user=JENS, protocol="2099-01-01"
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == -32600


@pytest.mark.parametrize("protocol", [None, "2025-11-25", _STATELESS])
@pytest.mark.parametrize("query", ["", "?toolsets=core", "?read_only=true"])
async def test_unknown_tool_is_32602_in_every_scope(chat_client, protocol, query) -> None:
    headers = {"X-Forwarded-Email": JENS}
    if protocol is not None:
        headers["MCP-Protocol-Version"] = protocol
    response = await chat_client.post(
        f"/mcp{query}",
        json={
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "no_such_tool", "arguments": {}},
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "jsonrpc": "2.0",
        "id": 9,
        "error": {"code": -32602, "message": "Unknown tool: no_such_tool"},
    }


async def test_backward_compatible_aliases_are_not_unknown_tools(chat_client) -> None:
    for alias in sorted(MIXED_ALIASES):
        response = await tools_call(chat_client, alias, {"bogus": 1}, user=JENS)
        result = tool_result(response)
        assert result["isError"] is True
        assert result["structuredContent"]["code"] == "invalid_arguments"


async def test_ac_098a_invalid_protocol_header_is_http_400(chat_client, db_uri: str) -> None:
    created = await create_account(chat_client, JENS, "grok-jens")
    token = created.json()["token"]
    billing = await channel_id(chat_client, JENS, "billing")
    add_member(db_uri, billing, created.json()["account"]["principal_id"])
    with Session(get_or_create_engine(db_uri)) as session:
        before = int(session.scalar(select(func.count()).select_from(SqlChatMessage)) or 0)
    response = await tools_call(
        chat_client,
        "chat_post",
        {"channel": billing, "body": "nope", "confirm": True},
        token=token,
        protocol="2099-01-01",
    )
    assert response.status_code == 400, response.text
    assert "error" in response.json()
    with Session(get_or_create_engine(db_uri)) as session:
        after = int(session.scalar(select(func.count()).select_from(SqlChatMessage)) or 0)
    assert after == before


async def test_ac_098b_missing_protocol_header_omits_output_schema(chat_client) -> None:
    created = await create_account(chat_client, JENS, "grok-jens")
    response = await rpc(chat_client, "tools/list", token=created.json()["token"], protocol=None)
    assert response.status_code == 200, response.text
    tools = response.json()["result"]["tools"]
    assert tools
    assert all("outputSchema" not in tool for tool in tools)


async def test_ac_099a_unknown_methods_are_32601(chat_client) -> None:
    for method in ("foo/bar", "server/discover"):
        response = await rpc(chat_client, method, user=JENS, rpc_id=7)
        assert response.status_code == 200, response.text
        error = response.json()["error"]
        assert error["code"] == -32601
        assert response.json()["id"] == 7


async def test_json_rpc_batch_is_rejected(chat_client) -> None:
    response = await chat_client.post(
        "/mcp",
        json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        headers={"X-Forwarded-Email": JENS},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == -32600
