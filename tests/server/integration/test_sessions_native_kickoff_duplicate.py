"""A native sub-agent's kickoff prompt must appear once, not duplicated."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.entities.conversation import ErrorData
from omnigent.harness_plugins import (
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_CODING_AGENT,
)
from omnigent.runtime import pending_inputs
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.helpers import _build_new_item, _NativeTerminalEnsureOutcome
from omnigent.server.routes._sessions.orchestration import deliver_unsent_seed
from omnigent.server.routes.sessions import routes_events
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import UNSENT_SEED_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async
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
    if source_id is not None:
        # The forwarder retries a post whose response it lost.
        await _simulate_transcript_forwarder_echo(client, session_id, KICKOFF, source_id=source_id)

    assert await _kickoff_message_count(client, session_id, KICKOFF_MARKER) == 1
    assert store.get_item(session_id, seed_id) is not None
    # The optimistic bubble the dispatch recorded is settled by the echo.
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["pending_inputs"] == []


class _RunnerDroppingSeed(_StubRunner):
    """Answers the terminal check but fails the seed's forward with *fault*."""

    def __init__(self, fault: Exception) -> None:
        super().__init__()
        self.fault = fault

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        if KICKOFF_MARKER in json.dumps(kwargs.get("json") or {}):
            raise self.fault
        return await super().post(*args, **kwargs)


class _RunnerAnsweringSeed(_StubRunner):
    """Answers the seed's forward with *status* and *reply*."""

    def __init__(self, status: int, reply: dict[str, Any]) -> None:
        super().__init__()
        self.status = status
        self.reply = reply

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        answer = await super().post(*args, **kwargs)
        if KICKOFF_MARKER in json.dumps(kwargs.get("json") or {}):
            return httpx.Response(self.status, json=self.reply, request=answer.request)
        return answer


class _RunnerHoldingSeed(_StubRunner):
    """Takes the seed's forward and never answers it."""

    def __init__(self) -> None:
        super().__init__()
        self.took_seed = asyncio.Event()

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        answer = await super().post(*args, **kwargs)
        if KICKOFF_MARKER in json.dumps(kwargs.get("json") or {}):
            self.took_seed.set()
            await asyncio.Event().wait()
        return answer


def _seed_posts(runner: _StubRunner) -> int:
    return sum(KICKOFF_MARKER in json.dumps(post) for post in runner.posts)


def _unsent_label(store: SqlAlchemyConversationStore, session_id: str) -> str | None:
    conv = store.get_conversation(session_id)
    assert conv is not None
    return conv.labels.get(UNSENT_SEED_LABEL_KEY)


async def _user_texts(client: httpx.AsyncClient, session_id: str) -> list[str]:
    response = await client.get(f"/v1/sessions/{session_id}/items")
    response.raise_for_status()
    return [
        item["content"][0]["text"]
        for item in response.json()["data"]
        if item["type"] == "message" and item["role"] == "user"
    ]


async def _error_codes(client: httpx.AsyncClient, session_id: str) -> list[str]:
    response = await client.get(f"/v1/sessions/{session_id}/items")
    response.raise_for_status()
    return [item["code"] for item in response.json()["data"] if item["type"] == "error"]


async def _pending(client: httpx.AsyncClient, session_id: str) -> list[dict[str, Any]]:
    return (await client.get(f"/v1/sessions/{session_id}")).json()["pending_inputs"]


@pytest.mark.parametrize("source_id", [None, "claude-transcript-uuid-1"], ids=["plain", "sourced"])
@pytest.mark.parametrize(
    "fault,sent_again",
    [
        (httpx.ConnectError("runner unreachable"), True),
        (httpx.ReadTimeout("runner took it but never answered"), False),
        (ConnectionError("tunnel closed mid-request"), False),
    ],
    ids=["not-delivered", "response-lost", "tunnel-closed"],
)
async def test_failed_seed_forward_is_retried_only_when_it_never_arrived(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    fault: Exception,
    sent_again: bool,
    source_id: str | None,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, seed_id = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None

    # The native forward reports any transport failure as a 502.
    with pytest.raises(HTTPException):
        await deliver_unsent_seed(conv, _RunnerDroppingSeed(fault), store)  # type: ignore[arg-type]

    # Unsent again only when the runner never got it; otherwise it could run twice.
    assert _unsent_label(store, session_id) == (seed_id if sent_again else None)
    # The next connect sends it only in the first case.
    refreshed = store.get_conversation(session_id)
    assert refreshed is not None
    assert await deliver_unsent_seed(refreshed, bound_runner, store) is sent_again  # type: ignore[arg-type]
    assert _seed_posts(bound_runner) == int(sent_again)

    # Either way the terminal ran it once, and its echo lands on the stored seed.
    await _simulate_transcript_forwarder_echo(client, session_id, KICKOFF, source_id=source_id)
    assert await _user_texts(client, session_id) == [KICKOFF]
    assert await _pending(client, session_id) == []


async def test_seed_cancelled_during_its_forward_is_not_sent_again(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
) -> None:
    """A closing tunnel cancels the connect hook while the runner may hold the seed."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    runner = _RunnerHoldingSeed()
    delivery = asyncio.create_task(deliver_unsent_seed(conv, runner, store))  # type: ignore[arg-type]
    await asyncio.wait_for(runner.took_seed.wait(), 10)

    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery

    assert _unsent_label(store, session_id) is None
    assert not await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]
    assert _seed_posts(runner) == 1 and _seed_posts(bound_runner) == 0
    await _simulate_transcript_forwarder_echo(client, session_id, KICKOFF, source_id="echo-1")
    assert await _user_texts(client, session_id) == [KICKOFF]
    assert await _pending(client, session_id) == []


async def test_seed_cancelled_before_its_forward_is_sent_on_the_next_connect(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, seed_id = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    booting = asyncio.Event()

    async def _boots_forever(*args: Any, **kwargs: Any) -> _NativeTerminalEnsureOutcome:
        booting.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    with monkeypatch.context() as slow_boot:
        slow_boot.setattr(orchestration, "_ensure_native_terminal_ready", _boots_forever)
        delivery = asyncio.create_task(
            deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]
        )
        await asyncio.wait_for(booting.wait(), 10)
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delivery

    assert _unsent_label(store, session_id) == seed_id
    assert await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]
    assert _seed_posts(bound_runner) == 1


@pytest.mark.parametrize("entry_lost", [False, True], ids=["entry-kept", "entry-expired"])
async def test_repeated_seed_the_runner_already_took_keeps_its_echo_match(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    entry_lost: bool,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, seed_id = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    with pytest.raises(HTTPException):
        await deliver_unsent_seed(conv, _RunnerAnsweringSeed(503, {}), store)  # type: ignore[arg-type]
    assert _unsent_label(store, session_id) == seed_id
    if entry_lost:
        pending_inputs.reset_for_tests()

    # It had the first attempt after all, so this one injects nothing.
    duplicate = {"status": "duplicate", "accepted_delivery_attempt_id": "b" * 32}
    runner = _RunnerAnsweringSeed(202, duplicate)
    assert await deliver_unsent_seed(conv, runner, store)  # type: ignore[arg-type]
    assert _seed_posts(runner) == 1

    await _simulate_transcript_forwarder_echo(client, session_id, KICKOFF, source_id="echo-1")
    assert await _user_texts(client, session_id) == [KICKOFF]
    assert await _pending(client, session_id) == []


async def test_seed_echoed_after_a_runner_error_is_not_sent_again(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    with pytest.raises(HTTPException):
        await deliver_unsent_seed(conv, _RunnerAnsweringSeed(503, {}), store)  # type: ignore[arg-type]
    await _simulate_transcript_forwarder_echo(client, session_id, KICKOFF, source_id="echo-1")

    assert not await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]

    assert _seed_posts(bound_runner) == 0
    assert _unsent_label(store, session_id) is None
    assert await _user_texts(client, session_id) == [KICKOFF]


async def test_seed_the_runner_rejects_for_good_shows_an_error_and_frees_the_session(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None

    rejecting = _RunnerAnsweringSeed(400, {"error": "invalid_request"})
    assert not await deliver_unsent_seed(conv, rejecting, store)  # type: ignore[arg-type]

    assert _unsent_label(store, session_id) is None
    assert await _user_texts(client, session_id) == [KICKOFF]
    assert await _error_codes(client, session_id) == ["native_message_rejected"]
    assert await _pending(client, session_id) == []
    follow_up = await client.post(
        f"/v1/sessions/{session_id}/events", json=_kickoff_item("And then the follow-up")
    )
    assert follow_up.status_code in (200, 201, 202), follow_up.text


@pytest.mark.parametrize(
    "typed",
    [
        "typed directly in the terminal",
        f"{KICKOFF} and also this, typed in the terminal",
    ],
    ids=["unrelated", "contains-the-seed"],
)
@pytest.mark.parametrize("source_id", [None, "typed-1"], ids=["plain", "sourced"])
async def test_text_typed_before_the_seed_echo_is_kept(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    typed: str,
    source_id: str | None,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    assert await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]

    await _simulate_transcript_forwarder_echo(client, session_id, typed, source_id=source_id)
    assert len(await _pending(client, session_id)) == 1
    await _simulate_transcript_forwarder_echo(client, session_id, KICKOFF, source_id="echo-1")

    assert await _user_texts(client, session_id) == [KICKOFF, typed]
    assert await _pending(client, session_id) == []
    assert await _error_codes(client, session_id) == []


async def test_seed_echo_the_cli_reformatted_still_lands_on_it(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    assert await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]

    rewritten = KICKOFF.replace("[", "(").replace("]", ")")
    await _simulate_transcript_forwarder_echo(client, session_id, rewritten, source_id="echo-1")

    assert await _user_texts(client, session_id) == [KICKOFF]
    assert await _pending(client, session_id) == []


async def test_seed_the_cli_never_recorded_gets_its_error_without_a_copy(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    assert await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]
    follow_up = "And then the follow-up"
    sent = await client.post(f"/v1/sessions/{session_id}/events", json=_kickoff_item(follow_up))
    assert sent.status_code in (200, 201, 202), sent.text

    for _ in range(2):  # The forwarder retries a post whose response it lost.
        await _simulate_transcript_forwarder_echo(
            client, session_id, follow_up, source_id="echo-2"
        )

    assert await _user_texts(client, session_id) == [KICKOFF, follow_up]
    assert await _error_codes(client, session_id) == ["native_prompt_not_recorded"]
    assert await _pending(client, session_id) == []


async def test_seed_of_a_session_without_background_titles_says_so(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, seed_id = await _native_session_with_unsent_seed(client, store)
    store.set_labels(session_id, {UNSENT_SEED_LABEL_KEY: f"{seed_id}:untitled"})
    conv = store.get_conversation(session_id)
    assert conv is not None

    assert await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]

    assert _unsent_label(store, session_id) is None
    queued = pending_inputs.resolve_oldest(session_id)
    assert queued is not None and queued.stable_id == seed_id
    assert not queued.background_titles_enabled


async def test_seed_whose_terminal_cannot_start_fails_visibly_once(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None

    async def _cannot_start(*args: Any, **kwargs: Any) -> _NativeTerminalEnsureOutcome:
        return _NativeTerminalEnsureOutcome(
            error=ErrorData(
                source="execution", code="terminal_unavailable", message="sign-in required"
            )
        )

    monkeypatch.setattr(orchestration, "_ensure_native_terminal_ready", _cannot_start)

    assert not await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]

    # Nothing reached the runner; the failure turn reuses the stored seed.
    assert not any(KICKOFF_MARKER in json.dumps(post) for post in bound_runner.posts)
    assert await _kickoff_message_count(client, session_id, KICKOFF_MARKER) == 1
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert [item["message"] for item in items if item["type"] == "error"] == ["sign-in required"]
    refreshed = store.get_conversation(session_id)
    assert refreshed is not None and UNSENT_SEED_LABEL_KEY not in refreshed.labels


async def test_seed_refused_by_a_strict_chain_is_not_copied(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, seed_id = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None

    async def _no_refusal_card(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        orchestration, "_native_strict_check", lambda *_args: ("outside the strict chain", None)
    )
    monkeypatch.setattr(orchestration, "_emit_strict_refusal", _no_refusal_card)

    assert not await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]

    assert not any(KICKOFF_MARKER in json.dumps(post) for post in bound_runner.posts)
    assert await _kickoff_message_count(client, session_id, KICKOFF_MARKER) == 1
    assert (session_id, seed_id) not in orchestration._dispatched_seeds
    refreshed = store.get_conversation(session_id)
    assert refreshed is not None and UNSENT_SEED_LABEL_KEY not in refreshed.labels


async def test_seed_turn_carries_the_agent_revision(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
) -> None:
    """The runner drops a stale cached spec only when the turn names its revision."""
    store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None and conv.agent_id is not None
    agent = agent_store.get(conv.agent_id)
    assert agent is not None

    assert await deliver_unsent_seed(
        conv,
        bound_runner,  # type: ignore[arg-type]
        store,
        agent_store=agent_store,
    )

    [seed_turn] = [post for post in bound_runner.posts if KICKOFF_MARKER in json.dumps(post)]
    assert seed_turn["agent_revision"] == agent.bundle_location


async def test_seed_echo_retried_after_a_failed_save_still_settles_the_bubble(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    assert await deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]
    echo = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {"role": "user", "content": _kickoff_item(KICKOFF)["data"]["content"]},
            "response_id": "resp_claude_echo",
            "source_id": "claude-transcript-uuid-1",
        },
    )

    def _database_down(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("database unavailable")

    with monkeypatch.context() as outage:
        outage.setattr(store, "append", _database_down)
        with pytest.raises(RuntimeError):
            await orchestration._persist_external_conversation_item(session_id, conv, echo, store)
    await orchestration._persist_external_conversation_item(session_id, conv, echo, store)

    assert await _kickoff_message_count(client, session_id, KICKOFF_MARKER) == 1
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["pending_inputs"] == []


def _delivery_lock_users(session_id: str) -> int:
    return orchestration._seed_delivery_locks.get(session_id, (None, 0))[1]


async def test_racing_message_waits_for_the_seed_and_is_sent_after_it(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    conv = store.get_conversation(session_id)
    assert conv is not None
    real_dispatch = sessions_routes._dispatch_session_event_to_runner
    release_seed = asyncio.Event()
    sent: list[str] = []

    async def _slow_seed_dispatch(*args: Any, **kwargs: Any) -> Any:
        text = json.dumps(args[2].data)
        if KICKOFF_MARKER in text:
            await release_seed.wait()
        sent.append("seed" if KICKOFF_MARKER in text else "follow-up")
        return await real_dispatch(*args, **kwargs)

    monkeypatch.setattr(sessions_routes, "_dispatch_session_event_to_runner", _slow_seed_dispatch)
    connect_delivery = asyncio.create_task(
        deliver_unsent_seed(conv, bound_runner, store)  # type: ignore[arg-type]
    )
    await poll_until_async(lambda: _delivery_lock_users(session_id) == 1)
    follow_up = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/events",
            json=_kickoff_item("And then the follow-up"),
        )
    )
    # The follow-up queues on the lock of the seed dispatch still in flight.
    await poll_until_async(lambda: _delivery_lock_users(session_id) == 2)
    assert sent == []
    release_seed.set()

    assert await connect_delivery
    response = await follow_up
    assert response.status_code in (200, 201, 202), response.text
    assert sent == ["seed", "follow-up"]
    assert session_id not in orchestration._seed_delivery_locks


async def test_slash_command_goes_after_the_seed(
    client: httpx.AsyncClient,
    bound_runner: _StubRunner,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id, _ = await _native_session_with_unsent_seed(client, store)
    seeds_sent_before_command: list[int] = []

    async def _dispatch_command(*args: Any, **kwargs: Any) -> str:
        seeds_sent_before_command.append(_seed_posts(bound_runner))
        return "item_command"

    monkeypatch.setattr(
        routes_events, "_dispatch_skill_slash_command_to_runner", _dispatch_command
    )
    response = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "slash_command",
            "data": {"kind": "skill", "name": "review", "arguments": ""},
        },
    )

    assert response.status_code in (200, 201, 202), response.text
    assert seeds_sent_before_command == [1]
