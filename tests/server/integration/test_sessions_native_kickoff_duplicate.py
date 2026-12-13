"""A native sub-agent's kickoff prompt must appear once, not duplicated."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.harness_plugins import (
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_CODING_AGENT,
)
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions.common import UNSENT_SEED_LABEL_KEY
from omnigent.server.routes._sessions.helpers import _build_new_item
from omnigent.server.routes._sessions.orchestration import deliver_unsent_seed
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

KICKOFF = "Start the assigned task [kickoff-marker-7a1f]"
KICKOFF_MARKER = "kickoff-marker-7a1f"

NATIVE_WRAPPER_AGENTS = [
    pytest.param(agent.agent_name, agent.wrapper_label, id=agent.key)
    for agent in (CLAUDE_NATIVE_CODING_AGENT, CODEX_NATIVE_CODING_AGENT)
]


class _StubRunner:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        self.posts.append(kwargs.get("json") or {})
        return httpx.Response(200, json={}, request=httpx.Request("POST", "http://runner"))


@pytest.fixture()
def bound_runner(monkeypatch: pytest.MonkeyPatch) -> _StubRunner:
    runner = _StubRunner()

    async def _resolve_bound_runner(
        session_id: str,
        runner_router: Any,
        *,
        conversation: Any = None,
    ) -> _StubRunner:
        assert conversation is None or conversation.id == session_id
        return runner

    async def _skip_relay_readiness(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(sessions_routes, "_get_runner_client", _resolve_bound_runner)
    monkeypatch.setattr(sessions_routes, "_ensure_runner_relay_ready", _skip_relay_readiness)
    return runner


def _kickoff_item(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
    }


async def _create_subagent_with_kickoff(
    client: httpx.AsyncClient,
    *,
    parent_agent_name: str,
    child_agent_name: str,
    kickoff: str,
) -> dict[str, Any]:
    parent_agent = await create_test_agent(client, name=parent_agent_name)
    parent = await client.post("/v1/sessions", json={"agent_id": parent_agent["id"]})
    assert parent.status_code == 201, parent.text

    child_agent = await create_test_agent(client, name=child_agent_name)
    child = await client.post(
        "/v1/sessions",
        json={
            "agent_id": child_agent["id"],
            "parent_session_id": parent.json()["id"],
            "title": "impl:task-1",
            "initial_items": [_kickoff_item(kickoff)],
        },
    )
    assert child.status_code == 201, child.text
    return child.json()


async def _simulate_transcript_forwarder_echo(
    client: httpx.AsyncClient, session_id: str, text: str, *, source_id: str | None = None
) -> None:
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
                "response_id": "resp_claude_echo",
                **({"source_id": source_id} if source_id is not None else {}),
            },
        },
    )
    assert resp.status_code in (200, 201, 202), resp.text


async def _kickoff_message_count(client: httpx.AsyncClient, session_id: str, marker: str) -> int:
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    return sum(
        1
        for item in items
        if item.get("type") == "message"
        and item.get("role") == "user"
        and marker in json.dumps(item.get("content", []))
    )


async def test_plain_subagent_kickoff_persisted_once(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
) -> None:
    child = await _create_subagent_with_kickoff(
        client,
        parent_agent_name="orch-plain",
        child_agent_name="impl-plain",
        kickoff=KICKOFF,
    )
    assert await _kickoff_message_count(client, child["id"], KICKOFF_MARKER) == 1


@pytest.mark.parametrize("agent_name,wrapper_value", NATIVE_WRAPPER_AGENTS)
async def test_native_subagent_kickoff_appears_once(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    agent_name: str,
    wrapper_value: str,
) -> None:
    child = await _create_subagent_with_kickoff(
        client,
        parent_agent_name=f"orch-{agent_name}",
        child_agent_name=agent_name,
        kickoff=KICKOFF,
    )
    assert child["labels"].get(WRAPPER_LABEL_KEY) == wrapper_value

    await _simulate_transcript_forwarder_echo(client, child["id"], KICKOFF)

    assert await _kickoff_message_count(client, child["id"], KICKOFF_MARKER) == 1


async def _native_session_with_unsent_seed(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore
) -> tuple[str, str]:
    """A claude-native session whose seed was stored before any runner existed."""
    agent = await create_test_agent(client, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    seed_event = SessionEventInput.model_validate(_kickoff_item(KICKOFF))
    [seed] = store.append(session_id, [_build_new_item(seed_event, "seed")])
    store.set_labels(session_id, {UNSENT_SEED_LABEL_KEY: seed.id})
    return session_id, seed.id


@pytest.mark.parametrize("source_id", [None, "claude-transcript-uuid-1"], ids=["plain", "sourced"])
async def test_unsent_native_seed_is_sent_once_and_its_echo_lands_on_it(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    source_id: str | None,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, seed_id = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None

    assert await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]
    # The stale row still names the seed, but it is claimed: nothing is sent again.
    assert not await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]
    forwarded = [post for post in bound_runner.posts if KICKOFF_MARKER in json.dumps(post)]
    assert len(forwarded) == 1
    refreshed = store.get_conversation(session_id)
    assert refreshed is not None and UNSENT_SEED_LABEL_KEY not in refreshed.labels

    await _simulate_transcript_forwarder_echo(client, session_id, KICKOFF, source_id=source_id)

    assert await _kickoff_message_count(client, session_id, KICKOFF_MARKER) == 1
    assert store.get_item(session_id, seed_id) is not None
    # The optimistic bubble the dispatch recorded is settled by the echo.
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["pending_inputs"] == []


async def test_failed_seed_dispatch_keeps_the_seed_unsent(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, seed_id = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None

    async def _runner_gone(*args: Any, **kwargs: Any) -> None:
        raise httpx.ConnectError("runner went away")

    monkeypatch.setattr(sessions_routes, "_dispatch_session_event_to_runner", _runner_gone)
    with pytest.raises(httpx.ConnectError):
        await deliver_unsent_seed(conv, _StubRunner(), store)  # type: ignore[arg-type]

    # The next runner connect tries again.
    refreshed = store.get_conversation(session_id)
    assert refreshed is not None
    assert refreshed.labels.get(UNSENT_SEED_LABEL_KEY) == seed_id
