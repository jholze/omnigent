"""Integration tests for the session-scoped ``model_override`` column.

Mirrors the surviving ``reasoning_effort`` patterns in
``test_sessions_endpoints.py``: PATCH writes the column and the
snapshot reads it back. The LLM-piping coverage (mock_llm runner
integration) was retired alongside the DBOS execution path —
runner-path forwarding is verified here by stubbing
``_get_runner_client`` and capturing the runner POST body.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from omnigent.errors import OmnigentError
from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle, create_test_agent

pytestmark = pytest.mark.asyncio


async def _create_session(
    client: httpx.AsyncClient,
    agent_id: str,
) -> dict[str, Any]:
    """
    Create a bare session and return the JSON body.

    :param client: The test HTTP client.
    :param agent_id: Agent id to bind, e.g. ``"ag_abc123"``.
    :returns: The session response body.
    """
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "initial_items": []},
    )
    assert resp.status_code == 201
    return resp.json()


async def test_patch_model_override_round_trips_through_snapshot(
    client: httpx.AsyncClient,
) -> None:
    """PATCH writes the column and ``GET`` returns the same value.

    This is the contract the web picker and the REPL's ``/model``
    command depend on for cross-surface sync: writing through one
    surface must be visible to the other on the very next snapshot.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Fresh sessions have no override.
    assert session.get("model_override") is None

    # PATCH a concrete model.
    patch = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["model_override"] == "claude-opus-4-7"

    # GET reflects the new value.
    get = await client.get(f"/v1/sessions/{sid}")
    assert get.status_code == 200
    assert get.json()["model_override"] == "claude-opus-4-7"


async def test_patch_model_override_clear_alias_resets(
    client: httpx.AsyncClient,
) -> None:
    """``model_override: "default"`` is the explicit clear alias.

    Mirrors the REPL's ``/model default | off | reset`` semantics so
    that web's "clear" path and the REPL converge on the same wire
    representation.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Set, then clear.
    set_resp = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-sonnet-4-6"},
    )
    assert set_resp.json()["model_override"] == "claude-sonnet-4-6"

    for alias in ("default", "off", "reset"):
        clear_resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": alias},
        )
        assert clear_resp.status_code == 200, clear_resp.text
        assert clear_resp.json()["model_override"] is None, (
            f"clear alias {alias!r} did not null out model_override"
        )

        # Re-set so the next iteration has something to clear.
        await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": "claude-sonnet-4-6"},
        )


async def test_patch_model_override_rejects_empty_string(
    client: httpx.AsyncClient,
) -> None:
    """Empty / whitespace-only strings fail loud rather than silently clear.

    The ``default`` alias is the only intended clear path; accepting
    ``""`` would conflate "I didn't fill the picker" with "I want the
    agent default" and make UI bugs invisible.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    for bad in ("", "   ", "\t"):
        resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": bad},
        )
        assert resp.status_code == 400, (
            f"Empty model_override {bad!r} should 400, got {resp.status_code}: {resp.text}"
        )


@pytest.mark.parametrize(
    "bad_model",
    [
        pytest.param("claude; rm -rf /", id="shell-metacharacters"),
        pytest.param("--model=evil", id="flag-shaped"),
        pytest.param(
            'x",auth={command="sh",args=["-c","touch /tmp/pwned"]},wire_api="responses"}',
            id="codex-toml-breakout",
        ),
    ],
)
async def test_patch_model_override_rejects_malformed(
    client: httpx.AsyncClient,
    bad_model: str,
) -> None:
    """PATCH ``model_override`` outside the model-id charset 400s.

    Regression for a host-RCE gap: the create path validated the override
    against the model-id charset, but the PATCH path only stripped it. A
    value like ``x",auth={command="sh",args=["-c","..."]}`` would break out
    of the ``model="..."`` field in the Codex provider ``config.toml`` and
    replace the token-minting ``auth.command`` Codex runs via ``sh -c`` on
    the host. PATCH must refuse it exactly like create does, and must not
    persist it.

    :param bad_model: The malformed override under test.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    resp = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": bad_model},
    )
    assert resp.status_code == 400, (
        f"model_override {bad_model!r} should 400, got {resp.status_code}: {resp.text}"
    )

    # A rejected value must never reach the row the runner snapshots.
    get = await client.get(f"/v1/sessions/{sid}")
    assert get.status_code == 200
    assert get.json().get("model_override") is None


async def test_create_session_with_model_override_persists(
    client: httpx.AsyncClient,
) -> None:
    """Create-time ``model_override`` lands on the row and the snapshot.

    This is the seam ``sys_session_send``'s per-dispatch ``model`` arg
    relies on: the value must be persisted before the runner fetches the
    session snapshot (native terminal launch reads it as ``--model``).
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "model_override": "databricks-claude-sonnet-4-6",
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    # The create response itself must carry the override — the runner's
    # launch-config fetch consumes this exact snapshot shape.
    assert created["model_override"] == "databricks-claude-sonnet-4-6"

    get = await client.get(f"/v1/sessions/{created['id']}")
    assert get.status_code == 200
    assert get.json()["model_override"] == "databricks-claude-sonnet-4-6"


@pytest.mark.parametrize(
    "bad_model",
    [
        pytest.param("claude; rm -rf /", id="shell-metacharacters"),
        pytest.param("--model=evil", id="flag-shaped"),
        pytest.param("   ", id="whitespace-only"),
    ],
)
async def test_create_session_rejects_malformed_model_override(
    client: httpx.AsyncClient,
    bad_model: str,
) -> None:
    """Create-time ``model_override`` outside the model-id charset 400s.

    The persisted value later becomes a ``--model`` argv element on the
    runner, so the route must refuse shell-/flag-shaped strings before
    any row exists — the runner-side validation alone is not the trust
    boundary.

    :param bad_model: The malformed override under test.
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "model_override": bad_model,
        },
    )
    assert resp.status_code == 400, (
        f"model_override {bad_model!r} should 400, got {resp.status_code}: {resp.text}"
    )


async def test_create_session_with_reasoning_effort_persists(
    client: httpx.AsyncClient,
) -> None:
    """Create-time ``reasoning_effort`` lands on the row and the snapshot.

    This is the seam the web new-session model/effort picker relies on:
    the value must be persisted before the runner fetches the session
    snapshot (native Claude Code reads it as ``--effort`` at terminal
    launch).
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "reasoning_effort": "high",
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    # The create response itself must carry the effort — the runner's
    # launch-config fetch consumes this exact snapshot shape.
    assert created["reasoning_effort"] == "high"

    get = await client.get(f"/v1/sessions/{created['id']}")
    assert get.status_code == 200
    assert get.json()["reasoning_effort"] == "high"


async def test_create_session_rejects_invalid_reasoning_effort(
    client: httpx.AsyncClient,
) -> None:
    """Create-time ``reasoning_effort`` outside the effort vocabulary 400s.

    Validated before any row exists so a bad value never creates an orphan
    session, mirroring the ``model_override`` charset guard.
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "reasoning_effort": "turbo",
        },
    )
    assert resp.status_code == 400, (
        f"reasoning_effort 'turbo' should 400, got {resp.status_code}: {resp.text}"
    )


async def test_create_session_inherits_spec_reasoning_effort(
    client: httpx.AsyncClient,
) -> None:
    """A client-less create inherits ``executor.reasoning_effort`` from the spec.

    The spec-level default must reach the session (and thus the runner /
    native ``--effort``) with no per-request effort, mirroring how the model
    default comes from the spec rather than the create body.
    """
    agent = await create_test_agent(
        client,
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-sdk"},
            "model": "databricks-claude-sonnet-4-6",
            "reasoning_effort": "high",
        },
        include_llm=False,
    )
    session = await _create_session(client, agent["id"])
    assert session["reasoning_effort"] == "high"
    get = await client.get(f"/v1/sessions/{session['id']}")
    assert get.status_code == 200
    assert get.json()["reasoning_effort"] == "high"


async def test_create_session_explicit_reasoning_effort_overrides_spec(
    client: httpx.AsyncClient,
) -> None:
    """A client-supplied ``reasoning_effort`` wins over the spec default."""
    agent = await create_test_agent(
        client,
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-sdk"},
            "model": "databricks-claude-sonnet-4-6",
            "reasoning_effort": "high",
        },
        include_llm=False,
    )
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": [], "reasoning_effort": "low"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["reasoning_effort"] == "low"


async def test_bundle_create_inherits_spec_reasoning_effort(
    client: httpx.AsyncClient,
) -> None:
    """A bundle upload (the ``omnigent run <dir>`` path) inherits spec effort.

    ``create_test_agent`` creates its owning session via the multipart bundle
    path, which must seed ``executor.reasoning_effort`` from the spec just like
    the agent-id path — otherwise ``omnigent run`` with a spec-level default
    would silently start at the harness default.
    """
    agent = await create_test_agent(
        client,
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-sdk"},
            "model": "databricks-claude-sonnet-4-6",
            "reasoning_effort": "high",
        },
        include_llm=False,
    )
    owning = await client.get(f"/v1/sessions/{agent['_session_id']}")
    assert owning.status_code == 200
    assert owning.json()["reasoning_effort"] == "high"


async def _post_bundle_create(
    client: httpx.AsyncClient, metadata: dict[str, Any], *, harness: str = "claude-sdk"
) -> httpx.Response:
    """
    POST a multipart create whose bundle pins its own model and effort.

    :param client: The test HTTP client.
    :param metadata: The metadata JSON part, e.g. ``{"model_override": "m"}``.
    :param harness: The bundle's harness, e.g. ``"cursor"``.
    :returns: The raw create response.
    """
    bundle = build_agent_bundle(
        name="bundled",
        executor={
            "type": "omnigent",
            "config": {"harness": harness},
            "model": "databricks-claude-opus-4-6",
            "reasoning_effort": "high",
        },
        include_llm=False,
    )
    return await post_session_bundle(client.post, "/v1/sessions", bundle, metadata=metadata)


async def test_bundle_create_with_model_override_persists(
    client: httpx.AsyncClient,
) -> None:
    """Bundle-create ``model_override`` and effort win over the bundle's own.

    ``sys_session_create`` with ``config_path`` uploads a bundle; its ``model``
    and ``reasoning_effort`` are session-level, like the JSON create's, so the
    runner reads them from the row instead of the spec defaults. Runners check
    ``session_bundle_model_override`` in ``GET /v1/info`` before sending one.
    """
    info = await client.get("/v1/info")
    assert info.json()["session_bundle_model_override"] is True

    resp = await _post_bundle_create(
        client, {"model_override": "databricks-claude-sonnet-4-6", "reasoning_effort": "low"}
    )
    assert resp.status_code == 201, resp.text

    get = await client.get(f"/v1/sessions/{resp.json()['session_id']}")
    assert get.status_code == 200
    assert get.json()["model_override"] == "databricks-claude-sonnet-4-6"
    assert get.json()["reasoning_effort"] == "low"


async def test_bundle_create_rejects_malformed_model_override(
    client: httpx.AsyncClient,
) -> None:
    """Bundle-create ``model_override`` outside the model-id charset 400s.

    Same trust boundary as the JSON create: the value becomes a ``--model``
    argv element on the runner, so no row may persist it.
    """
    resp = await _post_bundle_create(client, {"model_override": "--model=evil"})
    assert resp.status_code == 400, resp.text
    assert "invalid model_override" in resp.text


@pytest.mark.parametrize(
    ("harness", "effort"),
    [
        pytest.param("claude-sdk", "minimal", id="outside-harness-vocabulary"),
        pytest.param("cursor", "low", id="no-effort-support"),
    ],
)
async def test_bundle_create_keeps_the_shared_effort_vocabulary(
    client: httpx.AsyncClient, harness: str, effort: str
) -> None:
    """The multipart endpoint keeps accepting any shared-vocabulary effort.

    Harness support is filtered when a turn executes, as before; only the
    ``config_path`` tool checks it against the bundle before uploading, so
    direct HTTP and SDK creates keep their existing contract.

    :param harness: The uploaded bundle's harness.
    :param effort: The requested effort, valid in the shared vocabulary.
    """
    resp = await _post_bundle_create(client, {"reasoning_effort": effort}, harness=harness)
    assert resp.status_code == 201, resp.text
    get = await client.get(f"/v1/sessions/{resp.json()['session_id']}")
    assert get.json()["reasoning_effort"] == effort


async def test_bundled_child_runner_notify_seeds_the_requested_model(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bundled child's runner notify carries the session-init envelope.

    Without it the runner fetches the row back, and a failed fetch starts the
    child without the requested model or effort. The route forwards the first
    input itself, so the envelope suppresses the recovery turn.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions import helpers

    resp = await _post_bundle_create(
        client, {"model_override": "databricks-claude-sonnet-4-6", "reasoning_effort": "low"}
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    conversation = get_conversation_store().get_conversation(created["session_id"])
    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    monkeypatch.setattr(helpers, "_get_runner_client", _stub)
    await helpers._notify_runner_of_bundled_child(
        created["session_id"], created["agent_id"], None, conversation=conversation
    )

    envelope = captured["body"][SESSION_INIT_PAYLOAD_KEY]
    assert envelope["snapshot"]["model_override"] == "databricks-claude-sonnet-4-6"
    assert envelope["snapshot"]["reasoning_effort"] == "low"
    assert envelope["suppress_recovery_turn"] is True


async def test_bundled_child_runner_notify_falls_back_to_the_id_only_body(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An envelope that cannot be built leaves the create alive and sends the id-only body."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions import helpers

    resp = await _post_bundle_create(client, {})
    assert resp.status_code == 201, resp.text
    created = resp.json()
    conversation = get_conversation_store().get_conversation(created["session_id"])
    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    def _broken_envelope(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("envelope build failed")

    monkeypatch.setattr(helpers, "_get_runner_client", _stub)
    monkeypatch.setattr(helpers, "build_runner_session_init_payload", _broken_envelope)
    await helpers._notify_runner_of_bundled_child(
        created["session_id"], created["agent_id"], None, conversation=conversation
    )

    assert captured["body"] == {
        "session_id": created["session_id"],
        "agent_id": created["agent_id"],
        "sub_agent_name": None,
    }


class _CaptureClient:
    """Stub runner client that records the POSTed body for inspection."""

    def __init__(self, captured: dict[str, Any]) -> None:
        self._captured = captured

    async def post(self, path: str, *, json: dict[str, Any], **_: Any) -> Any:
        """Record the path + body and return a fake 202 response."""
        self._captured["path"] = path
        self._captured["body"] = json
        reply = self._captured.get("reply", {})

        class _Resp:
            status_code = 202
            headers: dict[str, str] = {}
            text = ""

            def json(self) -> Any:
                return reply

        return _Resp()

    async def get(self, *_: Any, **__: Any) -> Any:
        raise NotImplementedError


def _stub_runner_client(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch ``_get_runner_client`` to return a capturing stub.

    :returns: A dict the test inspects after the runner POST runs;
        contains ``path`` and ``body`` keys once the route fires.
    """
    from omnigent.server.routes import sessions as sessions_mod

    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    monkeypatch.setattr(sessions_mod, "_get_runner_client", _stub)
    return captured


async def test_runner_path_forwards_persisted_model_override(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default runner path forwards the persisted ``model_override``.

    Without this guarantee, a UI / REPL PATCH would silently no-op
    for clients that don't repeat ``model_override`` on every event.
    """
    captured = _stub_runner_client(monkeypatch)

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Persist the override and send an event WITHOUT repeating it —
    # only the persisted column should reach the runner body.
    patch = await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    assert patch.status_code == 200, patch.text

    resp = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
            },
        },
    )
    assert resp.status_code == 202, resp.text

    assert captured.get("body") is not None, (
        "Runner client was never POSTed to — _forward_event_to_runner "
        "did not run. Check the runner-stub wiring."
    )
    assert captured["body"].get("model_override") == "claude-opus-4-7", (
        f"Runner body missing model_override; got keys "
        f"{sorted(captured['body'].keys())!r}. The persisted column did "
        f"not flow into _forward_event_to_runner's runner_body."
    )


async def test_create_time_model_override_forwards_on_first_event(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A create-time override reaches the runner on the very first event.

    This is the SDK-harness leg of ``sys_session_send``'s per-dispatch
    ``model``: the child's first message event must carry the persisted
    override so ``_resolve_harness_config`` bakes it into the spawn env
    (``HARNESS_<H>_MODEL``) for the child's first turn — not only after
    a later PATCH.
    """
    captured = _stub_runner_client(monkeypatch)

    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "model_override": "databricks-claude-sonnet-4-6",
        },
    )
    assert resp.status_code == 201, resp.text
    sid = resp.json()["id"]

    event = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "first turn"}],
            },
        },
    )
    assert event.status_code == 202, event.text

    assert captured.get("body") is not None, (
        "Runner client was never POSTed to — _forward_event_to_runner "
        "did not run. Check the runner-stub wiring."
    )
    assert captured["body"].get("model_override") == "databricks-claude-sonnet-4-6", (
        f"First-event runner body missing the create-time override; got "
        f"{captured['body'].get('model_override')!r}. The create route "
        f"did not persist model_override before the first turn."
    )


async def test_context_window_uses_effective_model(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``context_window`` follows the override, not the spec model.

    The picker's context ring would otherwise lie after a model switch
    (e.g. spec=Sonnet 200K, override=Haiku 200K vs Opus 200K) until
    the override is cleared. Stub the litellm lookup so we can assert
    *which* model the snapshot used to size the window.
    """
    from omnigent.llms import context_window as context_window_mod

    lookup_calls: list[str] = []

    def _stub(model: str) -> int:
        lookup_calls.append(model)
        return 999_999

    monkeypatch.setattr(context_window_mod, "get_model_context_window", _stub)

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Baseline: no override → lookup uses the spec model.
    lookup_calls.clear()
    baseline = await client.get(f"/v1/sessions/{sid}")
    assert baseline.status_code == 200
    baseline_lookup = lookup_calls[-1] if lookup_calls else None

    # Apply an override and re-fetch — lookup must now use the override.
    await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    lookup_calls.clear()
    after = await client.get(f"/v1/sessions/{sid}")
    assert after.status_code == 200
    assert after.json()["context_window"] == 999_999
    assert "claude-opus-4-7" in lookup_calls, (
        f"Expected the override model in the context_window lookup; got "
        f"{lookup_calls!r}. The snapshot is still sizing the context "
        f"ring against the spec model {baseline_lookup!r}."
    )


async def test_context_window_override_bypasses_declared_window(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spec-declared ``executor.context_window`` is bypassed by an override.

    Anti-drift guarantee for the shared resolver: the ring and the runner's
    compaction budget are now computed by the SAME
    ``resolve_effective_context_window``, so a declared 1M window can't mask a
    small override model. With no override the declared window wins (no catalog
    lookup); with an override active the ring sizes against the override
    model's real window instead. Before the shared resolver these two paths
    drifted (PR #769).
    """
    from omnigent.llms import context_window as context_window_mod

    lookup_calls: list[str] = []

    def _stub(model: str) -> int:
        lookup_calls.append(model)
        return 200_000

    monkeypatch.setattr(context_window_mod, "get_model_context_window", _stub)

    agent = await create_test_agent(
        client,
        name="declared-window-agent",
        executor={"type": "omnigent", "context_window": 1_000_000},
    )
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # No override: the declared 1M window wins and short-circuits the catalog.
    lookup_calls.clear()
    baseline = await client.get(f"/v1/sessions/{sid}")
    assert baseline.status_code == 200
    assert baseline.json()["context_window"] == 1_000_000
    assert lookup_calls == [], (
        f"A declared window must short-circuit the catalog lookup; got {lookup_calls!r}."
    )

    # Override active: the declared 1M is bypassed; the ring sizes against the
    # override model's real (stubbed 200K) window.
    await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    lookup_calls.clear()
    after = await client.get(f"/v1/sessions/{sid}")
    assert after.status_code == 200
    assert after.json()["context_window"] == 200_000, (
        "An active override must bypass the declared 1M window and size the "
        "ring against the override model's real window."
    )
    assert "claude-opus-4-7" in lookup_calls


async def test_silent_patch_skips_claude_native_forward(
    client: httpx.AsyncClient,
) -> None:
    """``silent: true`` persists but doesn't inject ``/model`` into tmux.

    Without this, the web sticky-pref handoff on a fresh session
    would render a leading "Command model X" slash-command item
    before the user has sent anything — the bug a user reported.

    Updated for the unified-events refactor: Omnigent server no longer
    calls a dedicated ``_forward_claude_native_model`` helper. It
    POSTs ``{"type": "model_change", "model": <override>}`` to the
    runner's ``/v1/sessions/{id}/events``. The silent-skip semantic
    is pinned by intercepting the runner POST and asserting no
    ``model_change`` event reaches it when ``silent: true``.
    """

    from omnigent.runtime import set_runner_client

    captured: list[tuple[str, dict[str, Any] | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """Record POSTs to /events; let snapshot/status reads pass through."""
        if request.method != "POST":
            return httpx.Response(204)
        body: dict[str, Any] | None = None
        if request.content:
            try:
                body = json.loads(request.content)
            except json.JSONDecodeError:
                body = None
        captured.append((str(request.url), body))
        return httpx.Response(204)

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://runner",
    )
    set_runner_client(fake_runner)
    try:
        agent = await create_test_agent(client)
        session = await _create_session(client, agent["id"])
        sid = session["id"]
        # Mark the session as claude-native so the forward gate is True.
        await client.patch(
            f"/v1/sessions/{sid}",
            json={"labels": {"omnigent.wrapper": "claude-code-native-ui"}},
        )
        captured.clear()

        # User-driven PATCH (silent omitted → False): forward runs.
        resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": "claude-opus-4-7"},
        )
        assert resp.status_code == 200, resp.text
        # Exactly one model_change POST to /events. 0 = the always-
        # forward contract regressed; 2+ = a legacy carve-out came back.
        model_forwards_after_user_patch = [
            (url, body)
            for url, body in captured
            if url.endswith(f"/v1/sessions/{sid}/events")
            and isinstance(body, dict)
            and body.get("type") == "model_change"
        ]
        assert len(model_forwards_after_user_patch) == 1, (
            f"User PATCH should POST exactly one model_change event; "
            f"got {model_forwards_after_user_patch!r}. All runner "
            f"POSTs: {captured!r}"
        )
        # Body contract: runner reads ``type`` and ``model`` from
        # this to drive the harness-specific dispatch.
        assert model_forwards_after_user_patch[0][1] == {
            "type": "model_change",
            "model": "claude-opus-4-7",
        }

        # Bind-time PATCH (silent: true): forward suppressed.
        captured.clear()
        resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"model_override": "claude-sonnet-4-6", "silent": True},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["model_override"] == "claude-sonnet-4-6"
    finally:
        await fake_runner.aclose()
        set_runner_client(None)

    # No model_change POST must reach the runner. A non-empty list
    # here means the silent flag was ignored and bind-time sticky-
    # pref handoff would inject a visible ``/model X`` item into a
    # fresh pane — the bug this skip exists to prevent.
    model_forwards_after_silent_patch = [
        (url, body)
        for url, body in captured
        if isinstance(body, dict) and body.get("type") == "model_change"
    ]
    assert model_forwards_after_silent_patch == [], (
        f"silent=True must skip the model_change forward; got "
        f"{model_forwards_after_silent_patch!r}. All runner POSTs: {captured!r}"
    )

    # No POST to the legacy ``/claude-native-model`` route should
    # happen anymore — its callsite is gone from Omnigent server.
    legacy_forwards = [url for url, _ in captured if "/claude-native-model" in url]
    assert legacy_forwards == [], (
        f"Legacy /claude-native-model POSTs must not happen anymore; "
        f"AP server forwards model changes through /events. Got: "
        f"{legacy_forwards!r}"
    )


async def test_per_event_model_override_wins_over_persisted(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Event-level model_override takes precedence over the persisted column.

    Documents the precedence: per-event > persisted > agent default.
    The REPL still sends ``model_override`` on each event for safety,
    so a stale persisted value must not override an explicit per-event
    ask.
    """
    captured = _stub_runner_client(monkeypatch)

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # Persist Opus, then send an event explicitly asking for Sonnet.
    await client.patch(
        f"/v1/sessions/{sid}",
        json={"model_override": "claude-opus-4-7"},
    )
    resp = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
            },
            "model_override": "claude-sonnet-4-6",
        },
    )
    assert resp.status_code == 202, resp.text

    assert captured.get("body", {}).get("model_override") == "claude-sonnet-4-6", (
        f"Per-event model_override should win; runner body had "
        f"{captured.get('body', {}).get('model_override')!r}."
    )


async def test_smart_routing_overrides_orchestrator_model_for_child_session(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Smart routing wins over the orchestrator's model choice for child sessions.

    When the parent session has the routing toggle on, the child's first
    message routes both harness and model via ``route_session_harness``
    (within the parent's harness family) and the verdict replaces the
    orchestrator's ``model``/``harness`` choice in the runner body.
    """
    captured = _stub_runner_client(monkeypatch)

    # Stub route_session_harness to return a deterministic (harness, model)
    # verdict, bypassing the real LLM. Forced-auto children route through this.
    routed_model = "databricks-claude-haiku-4-5"
    routed_harness = "claude-sdk"

    async def _fake_route_session_harness(
        *_: Any, **__: Any
    ) -> tuple[str, str, dict[str, Any], None]:
        return (
            routed_harness,
            routed_model,
            {"model": routed_model, "rationale": "trivial task — cheap model suffices"},
            None,
        )

    with patch("omnigent.server.smart_routing.route_session_harness", _fake_route_session_harness):
        agent = await create_test_agent(client)

        # Parent session with routing toggle on.
        parent_resp = await client.post(
            "/v1/sessions",
            json={"agent_id": agent["id"], "cost_control_mode_override": "on"},
        )
        assert parent_resp.status_code == 201, parent_resp.text
        parent_id = parent_resp.json()["id"]

        # Child session with a model the orchestrator chose (simulates
        # sys_session_send with model="databricks-claude-opus-4-8"). The server
        # forces harness_override="auto" for a routing-on parent's child.
        child_resp = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "parent_session_id": parent_id,
                "model_override": "databricks-claude-opus-4-8",
            },
        )
        assert child_resp.status_code == 201, child_resp.text
        child_id = child_resp.json()["id"]

        # First message to the child — auto-harness routing should fire.
        event_resp = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "what is 2+2?"}],
                },
            },
        )
        assert event_resp.status_code == 202, event_resp.text

    assert captured.get("body") is not None, (
        "Runner client was never POSTed to — _forward_event_to_runner did not run."
    )
    assert captured["body"].get("model_override") == routed_model, (
        f"Smart routing should have replaced the orchestrator's model with "
        f"{routed_model!r}; runner body had "
        f"{captured['body'].get('model_override')!r}."
    )
    assert captured["body"].get("harness_override") == routed_harness, (
        f"Smart routing should have set the harness to {routed_harness!r}; "
        f"runner body had {captured['body'].get('harness_override')!r}."
    )


async def test_bundled_child_create_survives_a_failed_notify_read(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed child-row read for the runner notify does not fail the create.

    The child is already persisted when the route notifies the runner, so the
    read that feeds the session-init envelope is best-effort: the create still
    returns the child and the runner gets the id-only body.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions import helpers

    parent = await _post_bundle_create(client, {})
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["session_id"]
    store = get_conversation_store()
    store.set_runner_id(parent_id, "runner_test")
    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    store_type = type(store)
    real_get = store_type.get_conversation

    def _get(self: Any, session_id: str, *args: Any, **kwargs: Any) -> Any:
        # Fail only reads of the new child before the runner is notified.
        if session_id != parent_id and "body" not in captured:
            raise RuntimeError("database unavailable")
        return real_get(self, session_id, *args, **kwargs)

    monkeypatch.setattr(helpers, "_get_runner_client", _stub)
    monkeypatch.setattr(store_type, "get_conversation", _get)
    resp = await _post_bundle_create(client, {"parent_session_id": parent_id})

    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert captured["body"] == {
        "session_id": created["session_id"],
        "agent_id": created["agent_id"],
        "sub_agent_name": None,
    }
    monkeypatch.undo()
    child = await client.get(f"/v1/sessions/{created['session_id']}")
    assert child.status_code == 200, child.text
    assert child.json()["parent_session_id"] == parent_id


# ── Quota pre-check (specs/quota-precheck) ─────────────────────────


class _CatalogClient(_CaptureClient):
    """Capturing runner stub whose model catalog answers like the runner.

    :param models: The ``self`` worker's model ids; ``"5xx"`` answers 503 and
        ``[]`` an empty listing.
    """

    def __init__(self, captured: dict[str, Any], models: list[str] | str) -> None:
        super().__init__(captured)
        self._models = models

    async def get(self, path: str, **_: Any) -> httpx.Response:
        request = httpx.Request("GET", f"http://runner.example{path}")
        if self._models == "5xx":
            return httpx.Response(503, request=request)
        workers = {"self": {"models": [{"id": model} for model in self._models]}}
        return httpx.Response(
            200, json={"workers": workers if self._models else {}}, request=request
        )


def _stub_catalog_runner(
    monkeypatch: pytest.MonkeyPatch, models: list[str] | str | None
) -> dict[str, Any]:
    """Like :func:`_stub_runner_client`, with a model catalog; ``None`` means no runner."""
    from omnigent.server.routes import sessions as sessions_mod

    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CatalogClient | None:
        return None if models is None else _CatalogClient(captured, models)

    monkeypatch.setattr(sessions_mod, "_get_runner_client", _stub)
    return captured


def _install_monitor(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> Any:
    """A provider monitor for chain primary/small-model → reserve/medium-model."""
    from omnigent.fallback import parse_fallback
    from omnigent.runtime import get_caps
    from omnigent.server.model_availability import ProviderMonitor

    raw = {
        "enabled": True,
        "chains": {
            "economy": [
                {"provider": "primary", "model": "small-model"},
                {"provider": "reserve", "model": "medium-model"},
            ]
        },
        **overrides,
    }
    catalog: dict[str, set[str]] = {name: set() for name in ("primary", "reserve", "mirror")}
    monitor = ProviderMonitor(parse_fallback(raw, catalog))
    monkeypatch.setattr(get_caps(), "provider_monitor", monitor)
    return monitor


def _exhaust(monitor: Any, target: str = "primary/small-model") -> None:
    import time

    from omnigent.server.auth import RESERVED_USER_LOCAL

    monitor.record_decision(
        RESERVED_USER_LOCAL,
        {"router_source": "fallback", "reason": "credit", "from_target": target},
        time.time(),
    )


async def _send(client: httpx.AsyncClient, sid: str) -> None:
    resp = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        },
    )
    assert resp.status_code == 202, resp.text


async def _harness_session(
    client: httpx.AsyncClient, harness: str, model: str | None = None, fallback: str | None = "on"
) -> str:
    """*model* counts as picked by hand, so it only fails over while *fallback* is ``"on"``."""
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "harness_override": harness,
            "model_fallback_override": fallback,
        },
    )
    assert resp.status_code == 201, resp.text
    sid = resp.json()["id"]
    if model is not None:
        patch_resp = await client.patch(f"/v1/sessions/{sid}", json={"model_override": model})
        assert patch_resp.status_code == 200, patch_resp.text
    return sid


async def _fallback_decisions(client: httpx.AsyncClient, sid: str) -> list[dict[str, Any]]:
    items = (await client.get(f"/v1/sessions/{sid}/items", params={"limit": 100})).json()
    return [
        item
        for item in items["data"]
        if item["type"] == "routing_decision" and item.get("router_source") == "fallback"
    ]


# AC-017, AC-023
@pytest.mark.parametrize("monitor", [None, "enforce", "precheck-off"])
async def test_runner_body_carries_provider_health_only_while_on(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, monitor: str | None
) -> None:
    """Without a fallback block nothing changes; with the pre-check on the field is always sent."""
    from omnigent.runtime import get_caps

    if monitor is None:
        monkeypatch.setattr(get_caps(), "provider_monitor", None)
    else:
        _install_monitor(monkeypatch, precheck={"enabled": monitor == "enforce"})
    captured = _stub_catalog_runner(monkeypatch, ["small-model"])
    sid = await _harness_session(client, "pi", "small-model")
    await _send(client, sid)
    # AC-20 Only a server with fallback enabled sends its decision.
    assert ("fallback" in captured["body"]) is (monitor is not None)
    if monitor == "enforce":
        assert captured["body"]["provider_health"] == []
    else:
        assert "provider_health" not in captured["body"]
    assert captured["body"]["model_override"] == "small-model"


# AC-028, AC-013
async def test_turn_only_failover_for_a_harness_without_a_plan(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pi session runs this turn on the next chain entry; nothing is stored."""
    monitor = _install_monitor(monkeypatch)
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "pi", "small-model")
    _exhaust(monitor)
    await _send(client, sid)
    assert captured["body"]["model_override"] == "medium-model"
    assert captured["body"]["provider_health"][0]["provider"] == "primary"
    assert (await client.get(f"/v1/sessions/{sid}")).json()["model_override"] == "small-model"
    (decision,) = await _fallback_decisions(client, sid)
    assert decision["applied"] and decision["skipped_before_request"]
    assert decision["reason"] == "credit"
    assert decision["from_target"] == "primary/small-model"
    assert decision["would_switch_to"] == "reserve/medium-model"


# AC-10, AC-028
@pytest.mark.parametrize("harness", ["claude-sdk", "codex", "pi"])
@pytest.mark.parametrize("source", ["picked", "configured", "reported", "alias"])
async def test_turn_only_failover_needs_no_stored_chain_or_named_model(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, harness: str, source: str
) -> None:
    """The session's catalog decides what it can run, also when its provider is known."""
    from omnigent.runtime import _globals
    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch)
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, harness, "small-model" if source == "picked" else None)
    launch = ("primary", {"reported": None, "alias": "small"}.get(source, "small-model"))
    monkeypatch.setattr(orchestration, "_session_launch_target", lambda _conv: launch)
    if source in ("reported", "alias"):
        assert _globals._conversation_store is not None
        _globals._conversation_store.update_conversation(sid, reported_model="small-model")
    _exhaust(monitor)
    await _send(client, sid)
    assert captured["body"]["model_override"] == "medium-model"
    (decision,) = await _fallback_decisions(client, sid)
    assert decision["from_target"] == "primary/small-model" and decision["applied"]


# AC-3, AC-13, AC-14
@pytest.mark.parametrize("message", ["HTTP 401", "HTTP 402", None])
@pytest.mark.parametrize("usage", [None, {"model": "medium-model"}, {"model": "medium-dated"}])
@pytest.mark.parametrize("provider", ["primary", None])
async def test_switched_turn_counts_for_the_provider_it_ran_on(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    message: str | None,
    provider: str | None,
    usage: dict[str, str] | None,
) -> None:
    """A session that keeps its provider says nothing about the one the chain names."""
    import time

    from omnigent.runtime import _globals
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch)
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "claude-sdk", "small-model")
    launch = (provider, "small-model")
    monkeypatch.setattr(orchestration, "_session_launch_target", lambda _conv: launch)
    reserve = monitor.target(RESERVED_USER_LOCAL, "reserve", "medium-model")
    # The reserve recovers: only a turn that ran on it may close its breaker.
    assert monitor.registry.failure(reserve, "earlier", "credit", time.time() - 10**6)
    _exhaust(monitor)
    await _send(client, sid)
    assert captured["body"]["model_override"] == "medium-model"
    (decision,) = await _fallback_decisions(client, sid)
    served = f"{provider or 'reserve'}/medium-model"
    assert decision["would_switch_to"] == served
    store = _globals._conversation_store
    assert store is not None
    error = {"error": {"code": "runner_error", "message": message}}
    event = {
        "type": "response.failed" if message else "response.completed",
        "response": {"id": "turn", "usage": usage, **(error if message else {})},
    }
    orchestration._observe_provider_result(store, sid, "turn", event)
    health = monitor.registry.health(reserve)
    if provider is not None:
        assert (health.state, health.reason) == ("open", "credit")
        assert health.open_until is not None and health.open_until < time.time()
    elif message is None:
        assert health.state == "closed"
    else:
        assert health.state == "open" and health.last_failure > time.time() - 60
    if message is None:
        return
    settled = orchestration._settle_unplanned_failure(store, sid)
    assert settled is not None
    own = "primary/small-model" if provider else "reserve/medium-model"
    assert settled[1]["from_target"] == own and settled[1]["end_state"] == "ask"


# AC-3, AC-14, FR-021
@pytest.mark.parametrize("reports_usage", [True, False])
@pytest.mark.parametrize("configured", [None, "small"])
@pytest.mark.parametrize("provider", ["primary", None])
async def test_a_switched_turn_does_not_become_the_default_model(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    provider: str | None,
    configured: str | None,
    reports_usage: bool,
) -> None:
    """The harness returns to its own model, although it last reported the switched one."""
    import itertools
    import time

    from omnigent.runtime import _globals
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch)
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    launch = (provider, configured)
    monkeypatch.setattr(orchestration, "_session_launch_target", lambda _conv: launch)
    sid = await _harness_session(client, "claude-sdk")
    store = _globals._conversation_store
    assert store is not None
    primary = monitor.target(RESERVED_USER_LOCAL, "primary", "small-model")
    reserve = monitor.target(RESERVED_USER_LOCAL, "reserve", "medium-model")

    numbers = itertools.count()
    process = {"model": "small-model"}

    async def turn(error: str | None = None) -> str:
        await _send(client, sid)
        # Without a configured model the process keeps the last model it was given.
        kept = "small-model" if configured else process["model"]
        ran_on = process["model"] = captured["body"].get("model_override") or kept
        attempt = f"turn-{next(numbers)}"
        response: dict[str, Any] = {"id": attempt}
        if error is None or reports_usage:
            response["usage"] = {"model": ran_on}
        if error is not None:
            response["error"] = {"code": "runner_error", "message": error}
        kind = "response.completed" if error is None else "response.failed"
        event = {"type": kind, "response": response}
        orchestration._observe_provider_result(store, sid, attempt, event)
        if error is not None:
            assert orchestration._settle_unplanned_failure(store, sid) is not None
        await orchestration._persist_relay_reported_model(response, sid, store)
        return ran_on

    assert await turn() == "small-model"
    assert await turn("HTTP 402") == "small-model"
    assert monitor.registry.health(primary).state == "open"
    for _ in range(3):
        assert await turn() == "medium-model"
    # The primary is due for its probe: the session's own model takes it and fails again.
    monitor.registry.reset(primary)
    assert monitor.registry.failure(primary, "earlier", "credit", time.time() - 10**6)
    assert await turn("HTTP 402") == "small-model"
    assert monitor.registry.health(primary).state == "open"
    assert monitor.registry.health(reserve).state == "closed"
    assert await turn() == "medium-model"


# AC-3, AC-13, AC-14
@pytest.mark.parametrize("seen", [True, False], ids=["active", "not-yet-active"])
@pytest.mark.parametrize("model", ["small-model", None])
@pytest.mark.parametrize("provider", ["primary", None])
async def test_a_message_sent_during_a_turn_leaves_that_turn_its_target(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    provider: str | None,
    model: str | None,
    seen: bool,
) -> None:
    """The runner holds the message, so its switch belongs to the turn that follows."""
    from omnigent.runtime import _globals
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.common import _session_active_response_cache

    chain = [
        {"provider": "primary", "model": "small-model"},
        {"provider": "reserve", "model": "medium-model"},
        {"provider": "primary", "model": "medium-model"},
    ]
    if provider is None:
        chain.pop()
    monitor = _install_monitor(monkeypatch, chains={"economy": chain})
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    launch = (provider, "small-model")
    monkeypatch.setattr(orchestration, "_session_launch_target", lambda _conv: launch)
    sid = await _harness_session(client, "codex", model)
    store = _globals._conversation_store
    assert store is not None
    targets = {f"{t.provider}/{t.model}": t for t in monitor.targets(RESERVED_USER_LOCAL)}
    await _send(client, sid)
    if seen:
        _session_active_response_cache[sid] = "turn"
    # Another session finds the model exhausted, then the user steers this one.
    _exhaust(monitor)
    captured["reply"] = {"status": "buffered"}
    await _send(client, sid)
    assert captured["body"]["model_override"] == "medium-model"

    def fail(attempt: str) -> str:
        error = {"code": "runner_error", "message": "HTTP 401"}
        event = {"type": "response.failed", "response": {"id": attempt, "error": error}}
        orchestration._observe_provider_result(store, sid, attempt, event)
        settled = orchestration._settle_unplanned_failure(store, sid)
        assert settled is not None
        return str(settled[1]["from_target"])

    assert fail("turn") == "primary/small-model"
    switched = f"{provider or 'reserve'}/medium-model"
    assert monitor.registry.health(targets["primary/small-model"]).reason == "auth"
    assert monitor.registry.health(targets[switched]).state == "closed"
    # The held message now runs, on the model it was switched to.
    assert fail("held") == switched
    assert monitor.registry.health(targets[switched]).reason == "auth"
    _session_active_response_cache.pop(sid, None)


# AC-3
@pytest.mark.parametrize("message", ["HTTP 401", "HTTP 402", "HTTP 429"])
@pytest.mark.parametrize("provider", ["primary", None])
async def test_a_model_picked_during_a_turn_is_not_blamed_for_it(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    provider: str | None,
    message: str,
) -> None:
    from omnigent.runtime import _globals
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions import orchestration

    names = [(provider or "reserve", "medium-model"), ("primary", "small-model")]
    chain = [{"provider": name, "model": model} for name, model in names]
    monitor = _install_monitor(monkeypatch, chains={"economy": chain})
    _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    monkeypatch.setattr(
        orchestration,
        "_session_launch_target",
        lambda conv: (provider, conv.model_override or "small-model"),
    )
    sid = await _harness_session(client, "claude-sdk")
    store = _globals._conversation_store
    assert store is not None
    await _send(client, sid)
    picked = await client.patch(f"/v1/sessions/{sid}", json={"model_override": "medium-model"})
    assert picked.status_code == 200
    error = {"code": "runner_error", "message": message}
    event: dict[str, object] = {
        "type": "response.failed",
        "response": {"id": "turn", "error": error},
    }
    orchestration._observe_provider_result(store, sid, "turn", event)
    states = {
        t.model: monitor.registry.health(t).state for t in monitor.targets(RESERVED_USER_LOCAL)
    }
    assert states == {"small-model": "open", "medium-model": "closed"}


# AC-3
@pytest.mark.parametrize("reported", ["small-model-20260101", "medium-model"])
async def test_a_failure_with_a_reported_model(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, reported: str
) -> None:
    """A dated name means the session's own model; a listed one means itself."""
    from omnigent.runtime import _globals
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch)
    _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "claude-sdk", "small-model")
    store = _globals._conversation_store
    assert store is not None
    await _send(client, sid)
    response = {
        "id": "turn",
        "error": {"code": "runner_error", "message": "HTTP 402"},
        "usage": {"model": reported},
    }
    event: dict[str, object] = {"type": "response.failed", "response": response}
    orchestration._observe_provider_result(store, sid, "turn", event)
    opened = [
        t.model
        for t in monitor.targets(RESERVED_USER_LOCAL)
        if monitor.registry.health(t).state == "open"
    ]
    assert opened == ["medium-model" if reported == "medium-model" else "small-model"]


# AC-3
async def test_a_terminal_failure_counts_for_the_model_it_reported(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody typed ``/model`` in the terminal, so the stored pick is out of date."""
    from omnigent.runtime import _globals, get_caps
    from omnigent.server.routes._sessions import orchestration

    _install_monitor(monkeypatch)
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "claude-native"}}
    )
    sid = (await client.post("/v1/sessions", json={"agent_id": agent["id"]})).json()["id"]
    store = _globals._conversation_store
    monitor = get_caps().provider_monitor
    assert store is not None and monitor is not None
    store.update_conversation(sid, model_override="medium-model", reported_model="small-model")
    conv = store.get_conversation(sid)
    assert conv is not None
    assert orchestration._unrecorded_turn(monitor, conv).model == "small-model"


# AC-3
@pytest.mark.parametrize("provider", ["primary", None])
async def test_a_cleared_pin_is_not_taken_for_the_default_model(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, provider: str | None
) -> None:
    from omnigent.runtime import _globals
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch)
    _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    launch = (provider, None)
    monkeypatch.setattr(orchestration, "_session_launch_target", lambda _conv: launch)
    sid = await _harness_session(client, "claude-sdk", "medium-model")
    store = _globals._conversation_store
    assert store is not None
    await _send(client, sid)
    done = {"id": "turn", "usage": {"model": "medium-model"}}
    event: dict[str, object] = {"type": "response.completed", "response": done}
    orchestration._observe_provider_result(store, sid, "turn", event)
    await orchestration._persist_relay_reported_model(done, sid, store)
    await client.patch(f"/v1/sessions/{sid}", json={"model_override": "default"})
    await _send(client, sid)
    error = {"code": "runner_error", "message": "HTTP 402"}
    event = {"type": "response.failed", "response": {"id": "turn2", "error": error}}
    orchestration._observe_provider_result(store, sid, "turn2", event)
    for target in monitor.targets(RESERVED_USER_LOCAL):
        assert monitor.registry.health(target).state == "closed"


# AC-3
async def test_a_failed_routed_turn_counts_for_the_model_it_was_sent_with(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import _globals
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.model_availability import TurnRecord
    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch)
    launch = (None, "small-model")
    monkeypatch.setattr(orchestration, "_session_launch_target", lambda _conv: launch)
    sid = await _harness_session(client, "claude-sdk")
    store = _globals._conversation_store
    assert store is not None
    monitor.start_turn(sid, TurnRecord(None, "medium-model", named=True))
    error = {"code": "runner_error", "message": "HTTP 402"}
    event: dict[str, object] = {
        "type": "response.failed",
        "response": {"id": "turn", "error": error},
    }
    orchestration._observe_provider_result(store, sid, "turn", event)
    states = {
        t.model: monitor.registry.health(t).state for t in monitor.targets(RESERVED_USER_LOCAL)
    }
    assert states == {"small-model": "closed", "medium-model": "open"}


# AC-3
@pytest.mark.parametrize("precheck", [True, False])
async def test_a_lost_turn_does_not_answer_for_the_next_one(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, precheck: bool
) -> None:
    monitor = _install_monitor(monkeypatch, precheck={"enabled": precheck})
    _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "pi", "small-model")
    # The runner was lost, so no terminal event cleared the move.
    monitor.note_move(sid, "reserve/medium-model")
    await _send(client, sid)
    assert monitor.moved(sid) is None


# AC-3
async def test_an_unknown_provider_closes_no_breaker(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from omnigent.runtime import _globals
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions import orchestration

    chain = [{"provider": name, "model": "small-model"} for name in ("primary", "reserve")]
    monitor = _install_monitor(monkeypatch, chains={"economy": chain})
    _stub_catalog_runner(monkeypatch, ["small-model"])
    sid = await _harness_session(client, "pi", "small-model")
    primary = monitor.target(RESERVED_USER_LOCAL, "primary", "small-model")
    assert monitor.registry.failure(primary, "earlier", "credit", time.time() - 10**6)
    await _send(client, sid)
    event = {"type": "response.completed", "response": {"id": "turn"}}
    store = _globals._conversation_store
    assert store is not None
    orchestration._observe_provider_result(store, sid, "turn", event)
    assert monitor.registry.health(primary).state == "open"


# AC-10, AC-13
async def test_turn_only_failover_never_names_a_move_to_the_same_model(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = [{"provider": name, "model": "small-model"} for name in ("primary", "reserve")]
    monitor = _install_monitor(monkeypatch, chains={"economy": chain})
    captured = _stub_catalog_runner(monkeypatch, ["small-model"])
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._session_launch_target",
        lambda _conv: ("primary", "small-model"),
    )
    sid = await _harness_session(client, "claude-sdk", "small-model")
    _exhaust(monitor)
    await _send(client, sid)
    assert captured["body"]["model_override"] == "small-model"
    assert await _fallback_decisions(client, sid) == []


# AC-3
@pytest.mark.parametrize("listed", [True, False])
async def test_only_a_usable_alternative_is_probed(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    import time

    from omnigent.server.auth import RESERVED_USER_LOCAL

    monitor = _install_monitor(monkeypatch)
    _stub_catalog_runner(monkeypatch, ["small-model", *(["medium-model"] if listed else [])])
    sid = await _harness_session(client, "pi", "small-model")
    reserve = monitor.target(RESERVED_USER_LOCAL, "reserve", "medium-model")
    # The reserve's cooldown is over, the primary is still blocked.
    assert monitor.registry.failure(reserve, "earlier", "credit", time.time() - 10**6)
    _exhaust(monitor)
    await _send(client, sid)
    assert monitor.registry.health(reserve).state == ("half_open" if listed else "open")


# AC-17
@pytest.mark.parametrize("fallback", [None, "off"])
async def test_manual_model_is_not_switched_without_the_override(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, fallback: str | None
) -> None:
    monitor = _install_monitor(monkeypatch)
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "pi", "small-model", fallback)
    _exhaust(monitor)
    await _send(client, sid)
    assert captured["body"]["model_override"] == "small-model"
    assert captured["body"]["fallback"]["switch"] is False
    assert await _fallback_decisions(client, sid) == []


# AC-17
async def test_fallback_override_is_validated_stored_and_cleared(
    client: httpx.AsyncClient,
) -> None:
    sid = await _harness_session(client, "pi", fallback=None)
    for value in ("on", "off", None):
        patched = await client.patch(
            f"/v1/sessions/{sid}", json={"model_fallback_override": value}
        )
        assert patched.status_code == 200, patched.text
        renamed = await client.patch(f"/v1/sessions/{sid}", json={"title": "renamed"})
        assert renamed.json()["model_fallback_override"] == value
        assert (await client.get(f"/v1/sessions/{sid}")).json()["model_fallback_override"] == value
    bad = await client.patch(f"/v1/sessions/{sid}", json={"model_fallback_override": "maybe"})
    assert bad.status_code == 400


# AC-6, AC-14
@pytest.mark.parametrize("listed", [True, False])
async def test_strict_chain_is_entered_or_the_turn_stops(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    """A session whose chain became strict later never sends a request outside of it."""
    chain = {"strict": True, "entries": [{"provider": "reserve", "model": "medium-model"}]}
    captured = _stub_catalog_runner(
        monkeypatch, ["small-model", *(["medium-model"] if listed else [])]
    )
    sid = await _harness_session(client, "pi", "small-model", None)
    label = {"omnigent.fallback.purpose": "review"}
    assert (await client.patch(f"/v1/sessions/{sid}", json={"labels": label})).status_code == 200
    _install_monitor(monkeypatch, chains={"review": chain}, purposes={"review": "review"})
    if listed:
        await _send(client, sid)
        assert captured["body"]["model_override"] == "medium-model"
        (decision,) = await _fallback_decisions(client, sid)
        assert decision["applied"] and decision["reason"] == "strict_chain"
        return
    captured.clear()
    message = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    refused = await client.post(
        f"/v1/sessions/{sid}/events", json={"type": "message", "data": message}
    )
    assert refused.status_code == 409 and "strict fallback chain" in refused.text
    assert "body" not in captured
    (decision,) = await _fallback_decisions(client, sid)
    assert not decision["applied"] and decision["end_state"] == "stop"
    session = (await client.get(f"/v1/sessions/{sid}")).json()
    assert session["last_task_error"]["code"] == "strict_chain_unavailable"
    outside = await client.patch(f"/v1/sessions/{sid}", json={"model_override": "small-model"})
    assert outside.status_code == 400


# AC-6, AC-7
@pytest.mark.parametrize("enabled", [True, False])
async def test_new_session_starts_on_its_strict_chain(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    from omnigent.runtime import get_caps

    chain = {"strict": True, "entries": [{"provider": "reserve", "model": "medium-model"}]}
    if enabled:
        _install_monitor(monkeypatch, chains={"review": chain}, purposes={"review": "review"})
    else:
        monkeypatch.setattr(get_caps(), "provider_monitor", None)
    _stub_catalog_runner(monkeypatch, ["medium-model"])
    agent = await create_test_agent(client)
    body = {
        "agent_id": agent["id"],
        "harness_override": "pi",
        "labels": {"omnigent.fallback.purpose": "review"},
    }
    created = await client.post("/v1/sessions", json=body)
    assert created.status_code == 201, created.text
    stored = {k: v for k, v in created.json()["labels"].items() if k.startswith("omnigent.fallb")}
    if not enabled:
        assert stored == {} and created.json()["model_override"] is None
        return
    assert created.json()["model_override"] == "medium-model"
    assert stored["omnigent.fallback.chain"] == "review"
    assert stored["omnigent.fallback.strict"] == "true"
    outside = await client.post("/v1/sessions", json={**body, "model_override": "small-model"})
    assert outside.status_code == 400 and "strict fallback chain" in outside.text


_REVIEW = {"strict": True, "entries": [{"provider": "reserve", "model": "medium-model"}]}


def _install_review(monkeypatch: pytest.MonkeyPatch) -> Any:
    return _install_monitor(monkeypatch, chains={"review": _REVIEW}, purposes={"review": "review"})


# AC-6
async def test_failed_decision_never_lets_a_strict_turn_run(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    strict = await _harness_session(client, "pi", "small-model", None)
    free = await _harness_session(client, "pi", "small-model", None)
    label = {"omnigent.fallback.purpose": "review"}
    await client.patch(f"/v1/sessions/{strict}", json={"labels": label})
    monitor = _install_review(monkeypatch)

    def _broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(monitor, "snapshot", _broken)
    captured.clear()
    message = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    body = {"type": "message", "data": message}
    refused = await client.post(f"/v1/sessions/{strict}/events", json=body)
    assert refused.status_code == 409 and "body" not in captured
    await _send(client, free)
    assert captured["body"]["model_override"] == "small-model"


# AC-6
@pytest.mark.parametrize(
    ("model", "reported", "provider", "accepted", "sent_model"),
    [
        ("small-model", None, None, False, None),
        ("medium-model", None, None, True, None),
        ("medium-model", "medium-model[1m]", None, True, None),
        # A ``/model`` typed into the pane: the session's own pick goes with the message.
        ("medium-model", "small-model", None, True, "medium-model"),
        ("small-model", "medium-model", "reserve", True, None),
        ("small-model", "other-model", None, False, None),
        ("medium-model", None, "primary", False, None),
    ],
)
async def test_native_message_stops_outside_a_strict_chain(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    reported: str | None,
    provider: str | None,
    accepted: bool,
    sent_model: str | None,
) -> None:
    from omnigent.runtime import _globals
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(
        orchestration,
        "_session_launch_target",
        lambda conv: (provider, conv.reported_model or conv.model_override),
    )

    outcome = orchestration._NativeTerminalEnsureOutcome(error=None)
    ready = AsyncMock(return_value=outcome)
    monkeypatch.setattr(orchestration, "_ensure_native_terminal_ready", ready)
    forward = AsyncMock(return_value=None)
    monkeypatch.setattr(orchestration, "_forward_native_terminal_message", forward)
    _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "claude-native"}}
    )
    created = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "model_override": model,
            "labels": {
                "omnigent.ui": "terminal",
                "omnigent.wrapper": "claude-code-native-ui",
                "omnigent.fallback.purpose": "review",
            },
        },
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    label = {"omnigent.fallback.purpose": "review"}
    await client.patch(f"/v1/sessions/{sid}", json={"labels": label})
    if reported is not None:
        assert _globals._conversation_store is not None
        _globals._conversation_store.update_conversation(sid, reported_model=reported)
    _install_review(monkeypatch)
    message = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    sent = await client.post(
        f"/v1/sessions/{sid}/events", json={"type": "message", "data": message}
    )
    if accepted:
        assert sent.status_code == 202, sent.text
        forward.assert_awaited_once()
        assert forward.await_args.kwargs["model_override"] == sent_model
        return
    forward.assert_not_awaited()
    (decision,) = await _fallback_decisions(client, sid)
    assert decision["end_state"] == "stop" and decision["reason"] == "strict_chain"


# AC-6, AC-13
@pytest.mark.parametrize(
    ("provider", "model"), [("primary", None), ("mirror", None), ("reserve", "medium-model")]
)
async def test_strict_turn_never_claims_another_provider(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str | None,
) -> None:
    """The harness can change only its model, so the chain must list the session's provider."""
    from omnigent.server.routes._sessions import orchestration

    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "claude-sdk", "small-model", None)
    label = {"omnigent.fallback.purpose": "review"}
    await client.patch(f"/v1/sessions/{sid}", json={"labels": label})
    monkeypatch.setattr(
        orchestration, "_session_launch_target", lambda _conv: (provider, "small-model")
    )
    entries = [{"provider": "primary", "model": "small-model-2"}, *_REVIEW["entries"]]
    _install_monitor(
        monkeypatch,
        chains={"review": {"strict": True, "entries": entries}},
        purposes={"review": "review"},
    )
    captured.clear()
    message = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    sent = await client.post(
        f"/v1/sessions/{sid}/events", json={"type": "message", "data": message}
    )
    (decision,) = await _fallback_decisions(client, sid)
    if model is None:
        assert sent.status_code == 409 and "body" not in captured
        assert decision["end_state"] == "stop"
        return
    assert sent.status_code == 202 and captured["body"]["model_override"] == model
    assert decision["applied"] and decision["would_switch_to"] == f"{provider}/{model}"


# AC-6, AC-7
async def test_uploaded_agent_session_is_bound_to_its_chain(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.orchestration import _bundle_chain_metadata
    from omnigent.server.schemas import SessionCreateMetadata
    from omnigent.spec.types import ProviderAuth

    metadata = SessionCreateMetadata(labels={"omnigent.fallback.purpose": "review"})
    executor = SimpleNamespace(type="omnigent", config={"harness": "pi"}, auth=None, profile=None)
    spec: Any = SimpleNamespace(executor=executor)
    monkeypatch.setattr(orchestration, "_default_provider_entry", lambda *_: None)
    assert _bundle_chain_metadata(metadata, spec, None).labels == {}
    _install_review(monkeypatch)
    bound = _bundle_chain_metadata(metadata, spec, None)
    assert bound.model_override == "medium-model"
    assert bound.labels["omnigent.fallback.chain"] == "review"
    assert bound.labels["omnigent.fallback.strict"] == "true"
    outside = metadata.model_copy(update={"model_override": "small-model"})
    with pytest.raises(OmnigentError, match="strict fallback chain"):
        _bundle_chain_metadata(outside, spec, None)
    executor.auth = ProviderAuth(name="primary")
    with pytest.raises(OmnigentError, match="on provider 'primary'"):
        _bundle_chain_metadata(metadata, spec, None)


# AC-6, AC-17
async def test_fork_and_manual_pick_follow_the_chain_rules(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import _globals
    from omnigent.server.model_fallback import ROUTED_MODEL_LABEL

    _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "pi", "medium-model", None)
    store = _globals._conversation_store
    assert store is not None
    label = {"omnigent.fallback.purpose": "review", ROUTED_MODEL_LABEL: "medium-model"}
    store.set_labels(sid, label)
    _install_review(monkeypatch)
    outside = await client.post(f"/v1/sessions/{sid}/fork", json={"model_override": "small-model"})
    assert outside.status_code == 400 and "strict fallback chain" in outside.text
    cleared = await client.post(f"/v1/sessions/{sid}/fork", json={"model_override": None})
    assert cleared.status_code == 201, cleared.text
    assert cleared.json()["model_override"] == "medium-model"
    # Picking the routed model by hand turns it into a pin.
    picked = await client.patch(f"/v1/sessions/{sid}", json={"model_override": "medium-model"})
    assert picked.status_code == 200, picked.text
    assert not store.get_conversation(sid).labels.get(ROUTED_MODEL_LABEL)
    reset = await client.patch(f"/v1/sessions/{sid}", json={"model_override": "default"})
    assert reset.status_code == 200, reset.text
    # Its next turn gets a chain model by name, so the pick itself can go.
    assert reset.json()["model_override"] is None


# AC-6
@pytest.mark.parametrize("routed", [True, False])
async def test_strict_terminal_returns_to_its_chain_when_the_pick_is_cleared(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, routed: bool
) -> None:
    """A pane keeps its model on a reset, so the server names one unless routing will."""
    from omnigent.runtime import _globals
    from omnigent.server.routes._sessions.orchestration import _strict_default_model

    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "claude-native"}}
    )
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    store = _globals._conversation_store
    assert store is not None
    sid = created.json()["id"]
    store.set_labels(sid, {"omnigent.fallback.purpose": "review"})
    claude = {"strict": True, "entries": [{"provider": "reserve", "model": "claude-opus-4-8"}]}
    _install_monitor(monkeypatch, chains={"review": claude}, purposes={"review": "review"})
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._session_launch_target",
        lambda _conv: ("reserve", "small-model"),
    )
    expected = None if routed else "claude-opus-4-8"
    assert _strict_default_model(store.get_conversation(sid), routed) == expected
    # The web UI turns routing on and clears the pick in one request.
    body = {"cost_control_mode_override": "on" if routed else None, "model_override": "default"}
    patched = await client.patch(f"/v1/sessions/{sid}", json={**body, "silent": False})
    assert patched.status_code == 200, patched.text
    assert patched.json()["model_override"] == expected


# AC-6
async def test_strict_turn_never_inherits_a_default_model(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model reported for an earlier turn does not make the agent's default acceptable."""
    from omnigent.runtime import _globals

    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "claude-sdk", None, None)
    store = _globals._conversation_store
    assert store is not None
    store.update_conversation(sid, reported_model="medium-model")
    store.set_labels(sid, {"omnigent.fallback.purpose": "review"})
    _install_review(monkeypatch)
    for _ in range(2):
        await _send(client, sid)
        assert captured["body"]["model_override"] == "medium-model"


# AC-14
async def test_unusable_strict_chain_is_not_retried(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import _globals
    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch, exhausted={"attended": "wait"})
    monitor.resumes = Mock()
    sid = await _harness_session(client, "pi")
    item = {"router_source": "fallback", "reason": "strict_chain", "applied": False}
    store = _globals._conversation_store
    assert store is not None
    ended = orchestration._record_fallback_decision(
        store, sid, {**item, "from_target": "primary/small-model"}
    )
    assert ended == {"end_state": "ask"}
    monitor.resumes.schedule.assert_not_called()


# AC-029
@pytest.mark.parametrize("case", ["not-listed", "unavailable", "two-providers"])
async def test_turn_only_failover_edge_cases_forward_unchanged(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    monitor = _install_monitor(
        monkeypatch,
        chains={
            "economy": [
                {"provider": "primary", "model": "small-model"},
                {"provider": "reserve", "model": "medium-model"},
            ],
            "other": [{"provider": "mirror", "model": "small-model"}],
        },
    )
    models = {
        "not-listed": ["small-model"],
        "unavailable": [],
        "two-providers": ["small-model", "medium-model"],
    }[case]
    captured = _stub_catalog_runner(monkeypatch, models)
    sid = await _harness_session(client, "pi", "small-model")
    _exhaust(monitor)
    if case == "two-providers":
        _exhaust(monitor, "mirror/small-model")
    with caplog.at_level("WARNING"):
        await _send(client, sid)
    assert captured["body"]["model_override"] == "small-model"
    assert await _fallback_decisions(client, sid) == []
    warned = "Quota pre-check: model catalog unavailable" in caplog.text
    assert warned is (case == "unavailable")


# AC-008
async def test_observe_mode_previews_without_changing_the_turn(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch, mode="observe")
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "pi", "small-model")
    _exhaust(monitor)
    monkeypatch.setattr(
        orchestration,
        "_resolve_session_provider_entry",
        lambda conv: SimpleNamespace(name="primary"),
    )
    await _send(client, sid)
    assert "provider_health" not in captured["body"]
    assert captured["body"]["model_override"] == "small-model"
    (decision,) = await _fallback_decisions(client, sid)
    assert not decision["applied"] and decision["skipped_before_request"]
    assert decision["would_switch_to"] == "reserve/medium-model"
    # The primary cannot be resolved: no preview, turn unchanged.
    monkeypatch.setattr(orchestration, "_resolve_session_provider_entry", lambda conv: None)
    await _send(client, sid)
    assert len(await _fallback_decisions(client, sid)) == 1


# AC-3
@pytest.mark.parametrize("reason", [None, "credit", "cooldown"])
async def test_default_target_is_probed_after_its_cooldown(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, reason: str | None
) -> None:
    """An agent that names no provider and no model recovers on the configured defaults."""
    import time

    from omnigent.onboarding import provider_config
    from omnigent.runtime import _globals, get_caps
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions import orchestration

    monitor = _install_monitor(monkeypatch)
    openai = {"api_key": "test", "models": {"default": "small-model"}}
    openai["base_url"] = "http://127.0.0.1:9/v1"
    providers = {"primary": {"kind": "key", "default": True, "openai": openai}}
    monkeypatch.setattr(provider_config, "load_config", lambda: {"providers": providers})
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    agent = await create_test_agent(
        client,
        executor={"type": "omnigent", "config": {"harness": "openai-agents"}},
        include_llm=False,
    )
    created = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "initial_items": []}
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    target = monitor.target(RESERVED_USER_LOCAL, "primary", "small-model")
    monitor.registry.failure(target, "earlier", "credit", time.time() - 7 * 86400)

    await _send(client, sid)

    assert captured["body"]["provider_health"] == []
    assert monitor.registry.health(target).state == "half_open"
    store = _globals._conversation_store
    assert store is not None and get_caps().provider_monitor is monitor
    if reason is not None:
        # Both providers serve the same model id; the reserve answered. The primary failed
        # or, for "cooldown", was skipped while another session probed it.
        moved = {
            "router_source": "fallback",
            "reason": reason,
            "from_target": "primary/small-model",
            "would_switch_to": "reserve/medium-model",
            "applied": True,
        }
        if reason == "cooldown":
            monitor.finish_probe(sid, time.time(), answered=False)
            assert monitor.snapshot(RESERVED_USER_LOCAL, time.time(), [target], "other") == []
        orchestration._record_fallback_decision(store, sid, moved)
    done = {"type": "response.completed", "response": {"usage": {"model": "small-model"}}}
    orchestration._observe_provider_result(store, sid, "resp_1", done)
    expected = {None: "closed", "credit": "open", "cooldown": "half_open"}[reason]
    assert monitor.registry.health(target).state == expected


# AC-027
async def test_quota_filtered_route_is_not_pinned(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import smart_routing

    _install_monitor(monkeypatch)
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "pi")
    on = await client.patch(f"/v1/sessions/{sid}", json={"cost_control_mode_override": "on"})
    assert on.status_code == 200, on.text
    filtered = {"quota_filtered": True}

    async def _route(*_: Any, **kwargs: Any) -> tuple[str, dict[str, Any], None]:
        assert kwargs["quota_tenant"] is not None
        return "medium-model", {"model": "medium-model", "rationale": "simple", **filtered}, None

    monkeypatch.setattr(smart_routing, "route_turn_or_decline", _route)
    await _send(client, sid)
    assert captured["body"]["model_override"] == "medium-model"
    assert (await client.get(f"/v1/sessions/{sid}")).json()["model_override"] is None
    # After recovery the router is asked again and may pin as before.
    filtered = {}
    await _send(client, sid)
    assert (await client.get(f"/v1/sessions/{sid}")).json()["model_override"] == "medium-model"


# AC-014, AC-015
@pytest.mark.parametrize("catalog", [["gpt-a", "gpt-b"], None, "5xx", []])
async def test_patch_rejects_a_model_the_harness_catalog_does_not_list(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    catalog: list[str] | str | None,
) -> None:
    _stub_catalog_runner(monkeypatch, ["gpt-a", "gpt-b"])
    sid = await _harness_session(client, "codex", "gpt-a")
    from omnigent.server.smart_routing import invalidate_runner_catalog

    invalidate_runner_catalog(sid)
    _stub_catalog_runner(monkeypatch, catalog)
    with caplog.at_level("WARNING"):
        resp = await client.patch(f"/v1/sessions/{sid}", json={"model_override": "claude-x"})
    stored = (await client.get(f"/v1/sessions/{sid}")).json()["model_override"]
    if catalog == ["gpt-a", "gpt-b"]:
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["code"] == "invalid_input"
        assert "not available on the codex harness" in resp.json()["error"]["message"]
        assert stored == "gpt-a"
        assert (
            await client.patch(f"/v1/sessions/{sid}", json={"model_override": "gpt-b"})
        ).status_code == 200
    else:
        assert resp.status_code == 200, resp.text
        assert stored == "claude-x"
        warnings = [
            record.getMessage()
            for record in caplog.records
            if "Model catalog unavailable" in record.getMessage()
        ]
        assert len(warnings) == 1 and sid in warnings[0] and "codex" in warnings[0]


# AC-020
async def test_create_rejects_a_model_the_harness_catalog_does_not_list(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes._sessions import orchestration

    async def _catalog(_spec: Any, harness: str) -> set[str]:
        assert harness == "codex"
        return {"gpt-a", "gpt-b"}

    monkeypatch.setattr(orchestration, "_spec_catalog_models", _catalog)
    agent = await create_test_agent(client)
    before = (await client.get("/v1/sessions")).json()["data"]
    body = {"agent_id": agent["id"], "initial_items": [], "harness_override": "codex"}
    resp = await client.post("/v1/sessions", json={**body, "model_override": "claude-x"})
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "invalid_input"
    assert "not available on the codex harness" in resp.json()["error"]["message"]
    assert (await client.get("/v1/sessions")).json()["data"] == before
    ok = await client.post("/v1/sessions", json={**body, "model_override": "gpt-b"})
    assert ok.status_code == 201, ok.text


async def _routed_session(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    verdict: dict[str, Any],
    *,
    enabled: bool = True,
) -> str:
    """A pi session with Smart Routing on whose router returns *verdict*."""
    from omnigent.runtime import get_caps
    from omnigent.runtime.routing_settings import RoutingSettings
    from omnigent.server import smart_routing

    monkeypatch.setattr(get_caps(), "routing_settings", RoutingSettings(effort_routing=enabled))
    sid = await _harness_session(client, "pi")
    on = await client.patch(f"/v1/sessions/{sid}", json={"cost_control_mode_override": "on"})
    assert on.status_code == 200, on.text

    async def _route(*_: Any, **__: Any) -> tuple[str, dict[str, Any], None]:
        return "small-model", {"model": "small-model", "rationale": "r", **verdict}, None

    monkeypatch.setattr(smart_routing, "route_turn_or_decline", _route)
    return sid


async def _last_decision(client: httpx.AsyncClient, sid: str) -> dict[str, Any]:
    items = (await client.get(f"/v1/sessions/{sid}/items", params={"limit": 100})).json()
    return [item for item in items["data"] if item["type"] == "routing_decision"][-1]


@pytest.mark.parametrize("explicit", [None, "low"])
async def test_routed_effort_applies_only_without_an_explicit_one(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, explicit: str | None
) -> None:
    captured = _stub_catalog_runner(monkeypatch, ["small-model"])
    sid = await _routed_session(client, monkeypatch, {"reasoning_effort": "high"})
    if explicit is not None:
        await client.patch(f"/v1/sessions/{sid}", json={"reasoning_effort": explicit})
    await _send(client, sid)
    expected = (explicit, "caller") if explicit else ("high", "smart_routing")
    routed = {} if explicit else {"routed": "true"}
    assert captured["body"]["reasoning"] == {"effort": expected[0], **routed}
    snapshot = (await client.get(f"/v1/sessions/{sid}")).json()
    listed = (await client.get("/v1/sessions")).json()["data"]
    row = next(item for item in listed if item["id"] == sid)
    for record in (snapshot, row, await _last_decision(client, sid)):
        assert (record["reasoning_effort"], record["reasoning_effort_source"]) == expected


async def test_effort_named_by_the_message_wins_over_the_router(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _stub_catalog_runner(monkeypatch, ["small-model"])
    sid = await _routed_session(client, monkeypatch, {"reasoning_effort": "high"})
    content = [{"type": "input_text", "text": "hi"}]
    data = {"role": "user", "content": content, "reasoning": {"effort": "low"}}
    resp = await client.post(f"/v1/sessions/{sid}/events", json={"type": "message", "data": data})
    assert resp.status_code == 202, resp.text
    assert captured["body"]["reasoning"] == {"effort": "low"}
    # It was for that message only.
    assert (await client.get(f"/v1/sessions/{sid}")).json()["reasoning_effort"] is None
    assert (await _last_decision(client, sid))["reasoning_effort_source"] == "caller"


async def test_effort_routing_off_changes_nothing(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _stub_catalog_runner(monkeypatch, ["small-model"])
    sid = await _routed_session(client, monkeypatch, {}, enabled=False)
    await _send(client, sid)
    assert captured["body"]["model_override"] == "small-model"
    assert not {"reasoning", "reasoning_cleared"} & captured["body"].keys()
    decision = await _last_decision(client, sid)
    assert not {"reasoning_effort", "reasoning_effort_source"} & decision.keys()
    assert "reasoning_effort_source" not in (await client.get(f"/v1/sessions/{sid}")).json()


async def test_a_turn_only_effort_is_not_stored_and_a_dropped_one_is_cleared(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _stub_catalog_runner(monkeypatch, ["small-model"])
    verdict: dict[str, Any] = {"quota_filtered": True, "reasoning_effort": "high"}
    sid = await _routed_session(client, monkeypatch, verdict)
    await _send(client, sid)
    assert captured["body"]["reasoning"] == {"effort": "high", "routed": "true"}
    assert (await client.get(f"/v1/sessions/{sid}")).json()["reasoning_effort"] is None

    from omnigent.runtime import get_conversation_store

    get_conversation_store().set_routed_reasoning_effort(sid, "high")

    from omnigent.server import smart_routing

    async def _no_effort(*_: Any, **__: Any) -> tuple[str, dict[str, Any], None]:
        return "small-model", {"model": "small-model", "rationale": "r"}, None

    monkeypatch.setattr(smart_routing, "route_turn_or_decline", _no_effort)
    await _send(client, sid)
    # The runner is told to forget it: it would reuse a remembered effort.
    assert "reasoning" not in captured["body"]
    assert captured["body"]["reasoning_cleared"] == "session"
    assert (await client.get(f"/v1/sessions/{sid}")).json()["reasoning_effort"] is None


async def test_a_failing_effort_write_does_not_fail_the_turn(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _stub_catalog_runner(monkeypatch, ["small-model"])
    sid = await _routed_session(client, monkeypatch, {"reasoning_effort": "high"})

    def _fail(*_: Any) -> None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store."
        "SqlAlchemyConversationStore.set_routed_reasoning_effort",
        _fail,
    )
    await _send(client, sid)
    assert captured["body"]["model_override"] == "small-model"
    assert "reasoning" not in captured["body"]


@pytest.mark.parametrize(
    ("caps", "forwarded"),
    [
        ({"fallback": {"medium-model": "medium"}}, {"effort": "medium"}),
        ({"fallback": {}}, None),
    ],
)
async def test_turn_only_failover_refits_the_effort(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caps: dict[str, Any],
    forwarded: dict[str, str] | None,
) -> None:
    """The stored effort stays; only the turn on the fallback model changes."""
    from omnigent.runtime import get_caps
    from omnigent.runtime.routing_settings import RoutingSettings
    from omnigent.util.reasoning_effort import ModelEffortCaps

    unsupported = {"medium-model": frozenset({"high", "xhigh"})}
    settings = RoutingSettings(model_effort_caps=ModelEffortCaps(unsupported=unsupported, **caps))
    monkeypatch.setattr(get_caps(), "routing_settings", settings)
    monitor = _install_monitor(monkeypatch)
    captured = _stub_catalog_runner(monkeypatch, ["small-model", "medium-model"])
    sid = await _harness_session(client, "pi", "small-model")
    await client.patch(f"/v1/sessions/{sid}", json={"reasoning_effort": "high"})
    _exhaust(monitor)
    await _send(client, sid)
    assert captured["body"]["model_override"] == "medium-model"
    assert captured["body"].get("reasoning") == forwarded
    # Only this turn drops it, so the runner must keep what it remembers.
    assert captured["body"].get("reasoning_cleared") == ("turn" if forwarded is None else None)
    assert (await client.get(f"/v1/sessions/{sid}")).json()["reasoning_effort"] == "high"
    (decision,) = await _fallback_decisions(client, sid)
    assert decision.get("reasoning_effort") == (forwarded or {}).get("effort")
