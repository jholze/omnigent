"""``project_provision``: one owner-approved card to working, project-scoped bots.

Runs the real ``/mcp`` app with a local mock receiver. Every tool result and log
line of a scenario is kept, so a test can prove that no secret is among them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import stat
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import bot_push, delegated_callbacks, project_provisioning
from omnigent.server.agent_account_tokens import decrypt_callback_auth
from omnigent.server.delegated_callbacks import delegated_callback
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.onboarding_store import OnboardingStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.auto_approvals.testkit import MockReceivers, Outcome
from tests.server.chat_testkit import (
    AGENT_SECRET,
    ANNA,
    JENS,
    build_chat_app,
    enable_provisioning,
    ensure_live_user,
    headers_for,
    rpc,
    tools_call,
)

pytestmark = pytest.mark.asyncio

HOOK = "https://127.0.0.1:{port}/hook"
_SECRET_KEYS = ("token", "webhook_secret", "push_signing_secret")


@dataclass
class Stage:
    """The app, its receiver, and everything any caller was told."""

    client: httpx.AsyncClient
    db_uri: str
    directory: Path
    receivers: MockReceivers
    said: list[str] = field(default_factory=list)

    async def call(
        self, name: str, args: dict[str, Any], *, token: str | None = None, user: str = JENS
    ) -> Outcome:
        response = await tools_call(
            self.client, name, args, token=token, user=None if token else user
        )
        self.said.append(response.text)
        return Outcome.of(response)

    async def provision(self, *, confirm: bool = True, user: str = JENS, **card: Any) -> Outcome:
        body = {"project_name": "Fishing", "bots": [bot("lead"), bot("coder")], **card}
        return await self.call("project_provision", {**body, "confirm": confirm}, user=user)

    def secrets(self, handle: str) -> dict[str, str]:
        return json.loads((self.directory / f"{handle}.credentials").read_text())

    def token(self, handle: str) -> str:
        return self.secrets(handle)["token"]

    @property
    def store(self) -> OnboardingStore:
        return OnboardingStore(self.db_uri)

    def audits(self, handle: str, project_id: str) -> list[Any]:
        account = self.store.account_by_ref(handle)
        assert account is not None
        record = self.store.get(account.id, project_id)
        assert record is not None
        return list(self.store.audits(record.id))

    def push_account(self, handle: str) -> bot_push.PushAccount:
        account = self.store.account_by_ref(handle)
        pushes = bot_push.store_for(self.db_uri)
        assert account is not None and pushes is not None
        found = pushes.get_account(account.id)
        assert found is not None
        return found

    async def submit(self, handle: str, project_id: str, **extra: Any) -> Outcome:
        token = self.token(handle)
        guide = await self.call("onboarding_get_guide", {"project_id": project_id}, token=token)
        prefilled = guide.payload.get("prefilled_answers", {})
        answers = {
            question["id"]: "1" if question["id"] == "list_projects_count" else "understood"
            for question in guide.payload["questions"]
            if question["id"] not in prefilled
        }
        return await self.call(
            "onboarding_submit_answers",
            {
                "project_id": project_id,
                "guide_hash": guide.payload["guide_hash"],
                "answers": answers,
                "confirm": True,
                **extra,
            },
            token=token,
        )

    async def review_and_approve(self, handle: str, project_id: str) -> Outcome:
        target = {"account": handle, "project_id": project_id, "confirm": True}
        reviewed = await self.call("onboarding_review", {**target, "verdict": "PASS"})
        assert reviewed.ok, reviewed
        return await self.call("onboarding_approve", target)

    async def register(
        self, handle: str, project_id: str, port: int, *, token: str | None, **extra: Any
    ) -> Outcome:
        return await self.call(
            "onboarding_register_callback",
            {
                "account": handle,
                "project_id": project_id,
                "callback_url": HOOK.format(port=port),
                "confirm": True,
                **extra,
            },
            token=token,
        )


def bot(handle: str, **extra: Any) -> dict[str, Any]:
    return {"handle": handle, "display_name": handle.title(), **extra}


@pytest_asyncio.fixture()
async def stage(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Stage]:
    del runtime_init
    monkeypatch.setenv(FEATURES_ENV_VAR, "agent_onboarding")
    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", AGENT_SECRET)
    monkeypatch.setenv("OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST", "1")
    monkeypatch.setenv("OMNIGENT_AGENT_MCP_RPM", "10000")
    monkeypatch.setenv("OMNIGENT_AGENT_ACCOUNT_LIMIT", "20")
    monkeypatch.setenv("OMNIGENT_ONBOARDING_GUIDES_DIR", str(tmp_path / "guides"))
    directory = enable_provisioning(monkeypatch, tmp_path)
    for user in (JENS, ANNA):
        ensure_live_user(db_uri, user)
    receivers = MockReceivers()
    bot_push.set_transport_for_tests(httpx.MockTransport(receivers.handle))
    app = build_chat_app(db_uri, tmp_path, project_store=SqlAlchemyProjectStore(db_uri))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield Stage(client, db_uri, directory, receivers)


def _project_names(stage: Stage, user: str = JENS) -> list[str]:
    return [project.name for project in SqlAlchemyProjectStore(stage.db_uri).list(user_id=user)]


def _assert_audited_for(stage: Stage, handle: str, project_id: str, action: str) -> None:
    entry = next(e for e in stage.audits(handle, project_id) if e.action == action)
    account = stage.store.account_by_ref(handle)
    assert account is not None
    assert (entry.detail["principal_id"], entry.detail["owner_id"]) == (
        account.principal_id,
        account.owner_id,
    )


# ── AC-PV-01 ─────────────────────────────────────────────────────────


async def test_ac_pv_01_one_call_provisions_the_card_and_shows_no_secret(
    stage: Stage, caplog: pytest.LogCaptureFixture
) -> None:
    card = {
        "bots": [bot("lead", mcp_preset="admin"), bot("coder", events=["ci.run_finished"])],
        "orchestrator": "lead",
        "answers": {"integration_branch": "staging"},
    }
    with caplog.at_level(logging.DEBUG):
        preview = await stage.provision(confirm=False, **card)
        assert preview.payload["dry_run"] is True
        assert preview.payload["plan"]["project"] == "create"
        assert [b["action"] for b in preview.payload["plan"]["bots"]] == ["create", "create"]
        assert _project_names(stage) == [] and not stage.directory.exists()

        done = await stage.provision(**card)
        assert done.ok, done
        project_id = done.payload["project"]["id"]
        lead, coder = done.payload["bots"]
        registered = await stage.register("coder", project_id, 9401, token=stage.token("lead"))
        assert registered.payload["push_test"]["status"] == "delivered"
        status = await stage.call(
            "onboarding_status", {"account": "coder", "project_id": project_id}
        )

    assert done.payload["project"]["created"] is True and _project_names(stage) == ["Fishing"]
    assert (lead["result"], lead["mcp_preset"], lead["orchestrator"]) == (
        "created",
        "admin",
        "lead",
    )
    assert lead["events"] == sorted(project_provisioning.DEFAULT_EVENTS)
    assert lead["inactive_events"] == ["chat.mention"]
    assert coder["events"] == ["ci.run_finished"] and "inactive_events" not in coder
    assert status.payload["status"] == "access_ok"
    for handle in ("lead", "coder"):
        path = stage.directory / f"{handle}.credentials"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        account = stage.store.account_by_ref(handle)
        assert account is not None and account.project_ids == (project_id,)
        record = stage.store.get(account.id, project_id)
        assert record is not None and record.answers == {"integration_branch": "staging"}
        secrets = stage.secrets(handle)
        told = "\n".join(stage.said) + caplog.text
        assert all(secrets[key] and secrets[key] not in told for key in _SECRET_KEYS)
    (ping,) = stage.receivers.events(9401, "bot_push.test")
    assert bot_push.verify_signature(
        secrets=[stage.secrets("coder")["push_signing_secret"]],
        timestamp=ping.headers["x-omnigent-timestamp"],
        signature_header=ping.headers["x-omnigent-signature"],
        body=ping.content,
    )


async def test_prefilled_answers_and_events_survive_the_bots_own_submission(stage: Stage) -> None:
    done = await stage.provision(answers={"integration_branch": "staging"})
    project_id = done.payload["project"]["id"]

    submitted = await stage.submit("coder", project_id, callback_url=HOOK.format(port=9402))

    assert submitted.payload["status"] == "submitted", submitted
    assert submitted.payload["findings"] == []
    assert "signing_secret" not in submitted.payload["bot_push"]
    assert stage.push_account("coder").push_events == tuple(
        sorted(project_provisioning.DEFAULT_EVENTS)
    )


@pytest.mark.parametrize("scope", ["widened", "moved"])
async def test_the_cards_events_survive_a_submission_in_a_later_project(
    stage: Stage, scope: str
) -> None:
    card = {"bots": [bot("coder", events=["ci.run_finished"])]}
    first = (await stage.provision(**card)).payload["project"]["id"]
    second = uuid.uuid4().hex
    SqlAlchemyProjectStore(stage.db_uri).create(second, "Second", JENS)
    patched = await stage.client.patch(
        f"/v1/agent-accounts/{stage.push_account('coder').account_id}",
        json={"project_ids": [second] if scope == "moved" else [first, second]},
        headers=headers_for(JENS),
    )
    assert patched.status_code == 200, patched.text
    started = {"account": "coder", "project_id": second, "confirm": True}
    assert (await stage.call("onboarding_start", started)).ok

    submitted = await stage.submit("coder", second, callback_url=HOOK.format(port=9403))

    assert submitted.ok, submitted
    assert submitted.payload["bot_push"]["events"] == ["ci.run_finished"]
    assert stage.push_account("coder").push_events == ("ci.run_finished",)


@pytest.mark.parametrize(
    ("card", "code"),
    [
        ({"project_id": "a" * 32}, "invalid_card"),
        ({"bots": []}, "invalid_card"),
        ({"bots": [bot(f"bot-{number}") for number in range(21)]}, "invalid_card"),
        ({"bots": [bot("same"), bot("same")]}, "invalid_card"),
        ({"bots": [bot("../escape")]}, "invalid_card"),
        ({"bots": [bot("ok", token="x")]}, "invalid_card"),
        ({"bots": [bot("ok", mcp_preset="root")]}, "invalid_card"),
        ({"bots": [bot("ok", events=["no.such"])]}, "invalid_events"),
        ({"answers": {"no_such_question": "x"}}, "invalid_card"),
        ({"answers": {"scope_ack": "ogc_" + "a" * 20}}, "secret_detected"),
        ({"orchestrator": "nobody"}, "not_found"),
        (
            {"bots": [bot("lead", mcp_preset="lead")], "orchestrator": "lead"},
            "orchestrator_preset",
        ),
    ],
)
async def test_a_bad_card_changes_nothing(stage: Stage, card: dict[str, Any], code: str) -> None:
    refused = await stage.provision(**card)

    assert (refused.ok, refused.code) == (False, code), refused
    assert _project_names(stage) == [] and stage.store.account_by_ref("lead") is None


# ── AC-PV-02 ─────────────────────────────────────────────────────────


async def test_ac_pv_02_each_token_reaches_only_its_own_project(stage: Stage) -> None:
    first = (await stage.provision(bots=[bot("one")])).payload["project"]["id"]
    second = (await stage.provision(project_name="Other", bots=[bot("two")])).payload["project"][
        "id"
    ]

    for handle, own, foreign in (("one", first, second), ("two", second, first)):
        token = stage.token(handle)
        listed = await stage.call("list_projects", {}, token=token)
        assert [row["id"] for row in listed.payload["data"]] == [own]
        read = await stage.call(
            "project_read", {"action": "get", "project_id": foreign}, token=token
        )
        assert not read.ok
        guide = await stage.call("onboarding_get_guide", {"project_id": foreign}, token=token)
        assert guide.code == "not_found"
        create = await stage.call(
            "create_session",
            {"agent_name": "any", "project_id": foreign, "confirm": True},
            token=token,
        )
        assert not create.ok


async def test_ac_pv_02_an_active_bot_starts_no_session_in_another_project(stage: Stage) -> None:
    """Past the onboarding gate, and with an agent that exists, only the scope refuses."""
    project_id = (await stage.provision()).payload["project"]["id"]
    foreign = uuid.uuid4().hex
    SqlAlchemyProjectStore(stage.db_uri).create(foreign, "Other", JENS)
    agents = SqlAlchemyAgentStore(stage.db_uri)
    agents.create(uuid.uuid4().hex, "helper", "builtin/helper")
    assert (await stage.register("coder", project_id, 9404, token=None)).ok
    assert (await stage.submit("coder", project_id)).ok
    assert (await stage.review_and_approve("coder", project_id)).payload["status"] == "active"

    async def create(project: str) -> Outcome:
        args = {"agent_name": "helper", "project_id": project, "confirm": True}
        return await stage.call("create_session", args, token=stage.token("coder"))

    refused, allowed = await create(foreign), await create(project_id)

    assert (refused.ok, refused.code) == (False, "not_found"), refused
    assert allowed.ok, allowed
    sessions = SqlAlchemyConversationStore(stage.db_uri).list_conversations(limit=10).data
    assert [session.project_id for session in sessions] == [project_id]


# ── AC-PV-03 ─────────────────────────────────────────────────────────


async def test_ac_pv_03_only_a_live_delegation_registers_callbacks(stage: Stage) -> None:
    project_id = (await stage.provision()).payload["project"]["id"]
    lead = stage.token("lead")

    refused = await stage.register("coder", project_id, 9410, token=lead)
    assert refused.code == "delegation_required"
    assert stage.push_account("coder").webhook_url == ""

    grant = {"action": "grant", "project_id": project_id, "orchestrator": "lead", "confirm": True}
    by_bot = await stage.call("onboarding_delegate", grant, token=lead)
    by_stranger = await stage.call("onboarding_delegate", grant, user=ANNA)
    assert (by_bot.code, by_stranger.code) == ("forbidden", "not_found")
    granted = await stage.call("onboarding_delegate", grant)
    assert granted.payload["changed"] == ["lead", "coder"]
    assert (await stage.register("coder", project_id, 9410, token=lead)).ok
    assert not (await stage.register("lead", project_id, 9410, token=stage.token("coder"))).ok

    revoke = {"action": "revoke", "project_id": project_id, "confirm": True}
    assert (await stage.call("onboarding_delegate", revoke)).payload["changed"] == [
        "lead",
        "coder",
    ]
    again = await stage.register("coder", project_id, 9411, token=lead)
    assert again.code == "delegation_required"
    assert stage.push_account("coder").webhook_url == HOOK.format(port=9410)
    # Repeating the card does not bring back what the owner revoked.
    repeated = await stage.provision(orchestrator="lead")
    assert not any("orchestrator" in entry for entry in repeated.payload["bots"])
    assert (await stage.call("onboarding_delegate", grant)).ok
    assert (await stage.register("coder", project_id, 9411, token=lead)).ok
    assert stage.push_account("coder").webhook_url == HOOK.format(port=9411)


async def test_ac_pv_03_a_delegation_never_reaches_foreign_or_older_accounts(
    stage: Stage,
) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    older = SqlAlchemyChatStore(stage.db_uri).create_agent_account(
        JENS, "Older", "older", project_ids=(project_id,)
    )
    assert older.issue is not None
    await stage.call(
        "onboarding_start", {"account": "older", "project_id": project_id, "confirm": True}
    )

    by_bot = await stage.register("older", project_id, 9420, token=stage.token("lead"))
    by_owner = await stage.register("older", project_id, 9420, token=None)
    grant = await stage.call(
        "onboarding_delegate",
        {
            "action": "grant",
            "project_id": project_id,
            "account": "older",
            "orchestrator": "lead",
            "confirm": True,
        },
    )
    foreign = await stage.provision(user=ANNA, project_name="Annas", bots=[bot("anna-bot")])
    outside = await stage.register("coder", project_id, 9420, token=stage.token("anna-bot"))

    assert foreign.ok
    assert (by_bot.code, by_owner.code) == ("delegation_required", "not_provisioned")
    assert (grant.code, outside.code) == ("not_found", "not_found")
    assert stage.push_account("older").webhook_url == ""


async def test_ac_pv_03_a_routine_bearer_comes_from_the_host_file_only(
    stage: Stage, caplog: pytest.LogCaptureFixture
) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    lead, bearer = stage.token("lead"), "routine-bearer-value"
    routine = {"token": lead, "callback_type": "grokbot_routine"}

    missing = await stage.register("coder", project_id, 9430, **routine)
    assert missing.code == "callback_auth_missing"
    assert stage.push_account("coder").webhook_url == ""

    drop = stage.directory / "coder.callback-auth"
    url = HOOK.format(port=9430)
    drop.write_text(json.dumps({"callback_url": url, "callback_auth": bearer}))
    drop.chmod(0o644)
    exposed = await stage.register("coder", project_id, 9430, **routine)
    assert exposed.code == "callback_auth_unreadable"
    drop.chmod(0o600)
    redirected = await stage.register("coder", project_id, 9439, **routine)
    assert redirected.code == "callback_auth_mismatch"
    assert drop.exists() and not stage.receivers.requests[9439]
    with caplog.at_level(logging.DEBUG):
        registered = await stage.register("coder", project_id, 9430, **routine)

    assert registered.payload["push_test"]["status"] == "delivered", registered
    assert registered.payload["bot_push"]["callback_auth_stored"] is True
    assert not drop.exists()
    (request,) = stage.receivers.requests[9430]
    assert request.headers["authorization"] == f"Bearer {bearer}"
    stored = stage.push_account("coder").callback_auth
    account_id = stage.push_account("coder").account_id
    assert stored is not None and bearer not in stored
    assert decrypt_callback_auth(account_id, stored, callback_url=url) == bearer
    assert bearer not in "\n".join(stage.said) + caplog.text
    # The same callback keeps its stored value; a new URL needs a new one.
    assert (await stage.register("coder", project_id, 9430, **routine)).ok
    moved = await stage.register("coder", project_id, 9431, **routine)
    assert moved.code == "callback_auth_missing"


@pytest.mark.parametrize("scope", ["moved", "widened"])
async def test_ac_pv_03_a_delegation_ends_when_the_bot_reaches_another_project(
    stage: Stage, scope: str
) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    other = uuid.uuid4().hex
    SqlAlchemyProjectStore(stage.db_uri).create(other, "Other", JENS)
    account_id = stage.push_account("coder").account_id
    projects = [other] if scope == "moved" else [project_id, other]
    changed = await stage.client.patch(
        f"/v1/agent-accounts/{account_id}",
        json={"project_ids": projects},
        headers=headers_for(JENS),
    )
    assert changed.status_code == 200, changed.text

    refused = await stage.register("coder", project_id, 9425, token=stage.token("lead"))
    grant = {
        "action": "grant",
        "project_id": project_id,
        "account": "coder",
        "orchestrator": "lead",
        "confirm": True,
    }

    assert refused.code == "delegation_required"
    assert stage.push_account("coder").webhook_url == ""
    assert (await stage.call("onboarding_delegate", grant)).code == "orchestrator_out_of_scope"


@pytest.mark.parametrize(
    ("changed", "scope", "kept"),
    [
        ("coder", ["other"], False),
        ("coder", ["own", "other"], False),
        ("coder", None, False),
        ("lead", ["other"], False),
        ("lead", ["own", "other"], True),
        ("coder", ["own"], True),
    ],
)
@pytest.mark.parametrize("by_delegate", [True, False])
async def test_ac_pv_03_a_scope_change_clears_a_callback_its_setter_may_not_have(
    stage: Stage, changed: str, scope: list[str] | None, kept: bool, by_delegate: bool
) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    other = uuid.uuid4().hex
    SqlAlchemyProjectStore(stage.db_uri).create(other, "Other", JENS)
    token = stage.token("lead") if by_delegate else None
    assert (await stage.register("coder", project_id, 9427, token=token)).ok
    ids = {"own": project_id, "other": other}

    patched = await stage.client.patch(
        f"/v1/agent-accounts/{stage.push_account(changed).account_id}",
        json={"project_ids": None if scope is None else [ids[name] for name in scope]},
        headers=headers_for(JENS),
    )

    assert patched.status_code == 200, patched.text
    cleared = by_delegate and not kept
    assert stage.push_account("coder").webhook_url == ("" if cleared else HOOK.format(port=9427))
    actions = [entry.action for entry in stage.audits("coder", project_id)]
    assert ("callback_cleared" in actions) is cleared


async def test_ac_pv_03_a_scope_change_during_registration_wins(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    other = uuid.uuid4().hex
    SqlAlchemyProjectStore(stage.db_uri).create(other, "Other", JENS)
    account_id = stage.push_account("coder").account_id
    real = bot_push.BotPushStore.set_callback

    def moved_meanwhile(self: Any, account_ref: str, **callback: Any) -> bool:
        store = SqlAlchemyChatStore(stage.db_uri)
        store.update_agent_account_limits(account_id, JENS, project_ids=(other,))
        return real(self, account_ref, **callback)

    monkeypatch.setattr(bot_push.BotPushStore, "set_callback", moved_meanwhile)

    refused = await stage.register("coder", project_id, 9428, token=stage.token("lead"))

    assert refused.code == "delegation_required"
    assert stage.push_account("coder").webhook_url == ""
    assert stage.audits("coder", project_id)[-1].action == "callback_cleared"
    assert not stage.receivers.requests[9428]


async def test_ac_pv_03_parallel_registrations_cannot_hide_the_setter(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    lead = stage.token("lead")
    account = stage.store.account_by_ref("coder")
    pushes = bot_push.store_for(stage.db_uri)
    assert account is not None and pushes is not None

    for _ in range(4):
        calls = [stage.register("coder", project_id, 9500 + n, token=lead) for n in range(4)]
        assert all(outcome.ok for outcome in await asyncio.gather(*calls))
        found = delegated_callback(stage.store, pushes, account)
        assert found is not None and found.setter is not None
        assert found.setter.handle == "lead"


async def test_ac_pv_03_a_callback_is_not_stored_without_its_audit_row(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise OmnigentError("database is locked", code=ErrorCode.INTERNAL_ERROR)

    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    monkeypatch.setattr(project_provisioning, "append_audit", broken)

    assert not (await stage.register("coder", project_id, 9510, token=stage.token("lead"))).ok
    assert stage.push_account("coder").webhook_url == ""


async def test_ac_pv_03_a_failed_second_check_keeps_no_callback(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    real = project_provisioning.ProvisioningService._registrable
    checks = 0

    def second_fails(self: Any, *args: Any) -> Any:
        nonlocal checks
        checks += 1
        if checks == 2:
            raise OmnigentError("database is locked", code=ErrorCode.INTERNAL_ERROR)
        return real(self, *args)

    monkeypatch.setattr(project_provisioning.ProvisioningService, "_registrable", second_fails)

    assert not (await stage.register("coder", project_id, 9512, token=stage.token("lead"))).ok
    assert stage.push_account("coder").webhook_url == ""


async def test_ac_pv_03_a_failed_clear_is_finished_by_repeating_the_scope_change(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise OmnigentError("database is locked", code=ErrorCode.INTERNAL_ERROR)

    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    assert (await stage.register("coder", project_id, 9513, token=stage.token("lead"))).ok
    path = f"/v1/agent-accounts/{stage.push_account('coder').account_id}"
    unscope = {"json": {"project_ids": None}, "headers": headers_for(JENS)}
    with monkeypatch.context() as patched:
        patched.setattr(delegated_callbacks, "append_audit", broken)
        assert (await stage.client.patch(path, **unscope)).status_code == 500

    assert (await stage.client.patch(path, **unscope)).status_code == 200
    assert stage.push_account("coder").webhook_url == ""
    assert stage.audits("coder", project_id)[-1].action == "callback_cleared"


async def test_a_queued_event_of_a_removed_project_is_not_delivered(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    other = uuid.uuid4().hex
    SqlAlchemyProjectStore(stage.db_uri).create(other, "Other", JENS)
    chats = SqlAlchemyChatStore(stage.db_uri)
    account_id = stage.push_account("coder").account_id
    assert (await stage.register("coder", project_id, 9514, token=None)).ok
    assert (await stage.submit("coder", project_id)).ok
    assert (await stage.review_and_approve("coder", project_id)).payload["status"] == "active"
    chats.update_agent_account_limits(account_id, JENS, project_ids=(project_id, other))
    for project in (project_id, other):
        bot_push.publish(
            event_type="session.completed",
            project_id=project,
            session_id=uuid.uuid4().hex,
            data={},
            dedupe_key=project,
            location=stage.db_uri,
        )
    pushes = bot_push.store_for(stage.db_uri)
    assert pushes is not None
    queued = pushes.list_deliveries(account_ids=[account_id], event_type="session.completed")
    assert len(queued) == 2
    chats.update_agent_account_limits(account_id, JENS, project_ids=(project_id,))
    assert (await stage.register("coder", project_id, 9515, token=stage.token("lead"))).ok

    transport = httpx.MockTransport(stage.receivers.handle)
    async with httpx.AsyncClient(transport=transport) as http:
        await bot_push.run_once(http, pushes)

    delivered = stage.receivers.events(9515, "session.completed")
    assert [json.loads(event.content)["project_id"] for event in delivered] == [project_id]


async def test_ac_pv_03_repeating_the_owners_callback_does_not_take_it_over(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    assert (await stage.register("coder", project_id, 9511, token=None)).ok
    assert (await stage.register("coder", project_id, 9511, token=stage.token("lead"))).ok

    unscoped = await stage.client.patch(
        f"/v1/agent-accounts/{stage.push_account('coder').account_id}",
        json={"project_ids": None},
        headers=headers_for(JENS),
    )

    assert unscoped.status_code == 200, unscoped.text
    assert stage.push_account("coder").webhook_url == HOOK.format(port=9511)


async def test_the_owner_sees_whose_callback_an_account_has(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    assert (await stage.register("coder", project_id, 9429, token=stage.token("lead"))).ok
    revoke = {"action": "revoke", "project_id": project_id, "confirm": True}

    revoked = await stage.call("onboarding_delegate", revoke)
    status = await stage.call("onboarding_status", {"account": "coder", "project_id": project_id})

    coder = next(row for row in revoked.payload["accounts"] if row["handle"] == "coder")
    assert (coder["callback_set_by"], coder["callback_host"]) == ("lead", "127.0.0.1")
    callback = next(v for v in status.payload["verification"] if v["name"] == "callback")
    lead = stage.store.account_by_ref("lead")
    assert lead is not None
    assert (callback["set_by"], callback["host"]) == (lead.principal_id, "127.0.0.1")


async def test_ac_pv_03_a_suspended_orchestrator_loses_its_delegation(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    lead = stage.token("lead")
    suspend = {"account": "lead", "project_id": project_id, "reason": "stop", "confirm": True}
    assert (await stage.call("onboarding_suspend", suspend)).ok

    refused = await stage.register("coder", project_id, 9426, token=lead)

    assert refused.code == "delegation_required"
    assert stage.push_account("coder").webhook_url == ""


# ── AC-PV-04 ─────────────────────────────────────────────────────────


async def test_ac_pv_04_approval_needs_a_delivered_ping(stage: Stage) -> None:
    project_id = (
        await stage.provision(orchestrator="lead", answers={"integration_branch": "staging"})
    ).payload["project"]["id"]
    lead = stage.token("lead")
    assert (await stage.submit("coder", project_id)).ok

    held = await stage.review_and_approve("coder", project_id)
    assert held.payload["status"] == "rework"
    assert held.payload["push_test"]["reason"] == "no_callback"
    assert held.payload["rework_count"] == 0
    (finding,) = held.payload["findings"]
    assert finding["code"] == "callback_test" and "no_callback" in finding["message"]
    _assert_audited_for(stage, "coder", project_id, "approve_held")

    stage.receivers.status[9440] = 500
    failing = await stage.register("coder", project_id, 9440, token=lead)
    assert failing.payload["status"] == "rework"
    assert failing.payload["push_test"]["http_code"] == 500
    working = await stage.register("coder", project_id, 9441, token=lead)
    assert working.payload["status"] == "awaiting_owner"
    _assert_audited_for(stage, "coder", project_id, "callback_repaired")

    approve = {"account": "coder", "project_id": project_id, "confirm": True}
    stage.receivers.status[9441] = 503
    held_again = await stage.call("onboarding_approve", approve)
    assert held_again.payload["status"] == "rework"
    assert "http_503" in held_again.payload["findings"][0]["message"]
    stage.receivers.status[9441] = 200
    assert (await stage.register("coder", project_id, 9441, token=lead)).ok
    approved = await stage.call("onboarding_approve", approve)
    assert approved.payload["status"] == "active"
    assert approved.payload["push_test"]["status"] == "delivered"
    assert approved.payload["findings"] == []


async def test_ac_pv_04_the_ping_is_required_with_provisioning_turned_off(stage: Stage) -> None:
    project_id = (await stage.provision()).payload["project"]["id"]
    assert (await stage.submit("coder", project_id)).ok
    (stage.directory.parent / "provisioning-config.yaml").write_text("{}\n")

    held = await stage.review_and_approve("coder", project_id)

    assert held.payload["status"] == "rework"
    assert held.payload["findings"][0]["code"] == "callback_test"


async def test_a_working_callback_does_not_lift_a_reviewers_rework(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    assert (await stage.submit("coder", project_id)).ok
    review = {"account": "coder", "project_id": project_id, "verdict": "REWORK", "confirm": True}
    assert (await stage.call("onboarding_review", {**review, "findings": ["again"]})).ok

    registered = await stage.register("coder", project_id, 9450, token=stage.token("lead"))

    assert registered.payload["push_test"]["status"] == "delivered"
    assert registered.payload["status"] == "rework"


async def test_a_ping_is_not_sent_for_a_caller_who_may_not_approve(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    lead = stage.token("lead")
    assert (await stage.register("coder", project_id, 9460, token=lead)).ok
    assert (await stage.submit("coder", project_id)).ok
    target = {"account": "coder", "project_id": project_id, "confirm": True}
    assert (await stage.call("onboarding_review", {**target, "verdict": "PASS"})).ok
    before = len(stage.receivers.requests[9460])

    assert (await stage.call("onboarding_approve", target, token=lead)).code == "forbidden"
    assert (await stage.call("onboarding_approve", target, user=ANNA)).code == "forbidden"
    assert len(stage.receivers.requests[9460]) == before


async def test_status_reports_scope_callback_connector_and_identity(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    lead = stage.token("lead")

    async def verification(token: str | None = None) -> dict[str, dict[str, Any]]:
        status = await stage.call(
            "onboarding_status", {"account": "coder", "project_id": project_id}, token=token
        )
        assert status.ok, status
        return {entry["name"]: entry for entry in status.payload["verification"]}

    fresh = await verification()
    assert {name: entry["result"] for name, entry in fresh.items()} == {
        "scope": "ok",
        "callback": "not_configured",
        "connector": "not_seen",
        "identity": "ok",
    }
    assert fresh["identity"]["display_name"] == "Coder"

    await stage.call("list_projects", {}, token=stage.token("coder"))
    assert (await stage.register("coder", project_id, 9470, token=lead)).ok
    ready = await verification(lead)
    assert {entry["result"] for entry in ready.values()} == {"ok"}

    # A ping to an earlier callback says nothing about the current one.
    pushes = bot_push.store_for(stage.db_uri)
    assert pushes is not None and pushes.set_callback(
        stage.push_account("coder").account_id,
        webhook_url=HOOK.format(port=9471),
        callback_type="omnigent_signed",
        callback_auth=None,
        push_events=None,
    )
    assert (await verification())["callback"]["result"] == "not_tested"


# ── AC-PV-05 ─────────────────────────────────────────────────────────


async def test_ac_pv_05_a_second_run_changes_and_issues_nothing(stage: Stage) -> None:
    first = await stage.provision(orchestrator="lead")
    files = {path.name: path.read_bytes() for path in stage.directory.iterdir()}
    project_id = first.payload["project"]["id"]
    audits = [entry.id for entry in stage.audits("coder", project_id)]

    second = await stage.provision(orchestrator="lead")

    assert second.payload["project"] == {"id": project_id, "name": "Fishing", "created": False}
    assert [entry["result"] for entry in second.payload["bots"]] == ["existing", "existing"]
    ids = [[entry["account_id"] for entry in run.payload["bots"]] for run in (first, second)]
    assert ids[0] == ids[1]
    assert {path.name: path.read_bytes() for path in stage.directory.iterdir()} == files
    assert len(SqlAlchemyChatStore(stage.db_uri).list_active_agent_accounts()) == 2
    assert [entry.id for entry in stage.audits("coder", project_id)] == audits
    assert (await stage.call("list_projects", {}, token=stage.token("coder"))).ok


async def test_ac_pv_05_a_run_that_could_not_hand_over_is_finished_by_the_next(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = project_provisioning.write_credentials

    def full_disk(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "coder.credentials":
            raise OSError(28, "No space left on device")
        real(path, payload)

    monkeypatch.setattr(project_provisioning, "write_credentials", full_disk)
    failed = await stage.provision(orchestrator="lead")
    assert failed.code == "credentials_not_stored"
    monkeypatch.setattr(project_provisioning, "write_credentials", real)

    finished = await stage.provision(orchestrator="lead")

    assert [entry["result"] for entry in finished.payload["bots"]] == ["existing", "finished"]
    assert [entry["orchestrator"] for entry in finished.payload["bots"]] == ["lead", "lead"]
    _assert_audited_for(stage, "coder", finished.payload["project"]["id"], "token_reissued")
    assert (await stage.call("list_projects", {}, token=stage.token("coder"))).ok


async def test_ac_pv_05_a_token_the_owner_rotated_meanwhile_is_kept(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(path: Path, payload: dict[str, Any]) -> None:
        raise OSError(28, "No space left on device")

    card = {"bots": [bot("coder")]}
    with monkeypatch.context() as patched:
        patched.setattr(project_provisioning, "write_credentials", full_disk)
        assert (await stage.provision(**card)).code == "credentials_not_stored"
    account_id = stage.push_account("coder").account_id
    rotated = await stage.client.post(
        f"/v1/agent-accounts/{account_id}/rotate", headers=headers_for(JENS)
    )

    repeated = await stage.provision(**card)

    (entry,) = repeated.payload["bots"]
    assert entry["result"] == "existing" and "credentials_file" not in entry
    assert "no credentials file" in entry["hint"]
    assert (await stage.call("list_projects", {}, token=rotated.json()["token"])).ok


async def test_ac_pv_05_a_parallel_run_leaves_no_dead_token_in_the_file(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another server process rotates the token while this one writes the file."""
    real = project_provisioning.write_credentials

    def overtaken(path: Path, payload: dict[str, Any]) -> None:
        SqlAlchemyChatStore(stage.db_uri).rotate_agent_token(payload["account_id"], JENS)
        real(path, payload)

    card = {"bots": [bot("coder")]}
    with monkeypatch.context() as patched:
        patched.setattr(project_provisioning, "write_credentials", overtaken)
        overtaken_run = await stage.provision(**card)

    assert overtaken_run.code == "credentials_not_stored"
    assert not (stage.directory / "coder.credentials").exists()


async def test_ac_pv_05_setup_is_completed_after_an_early_error_and_a_rotation(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise OmnigentError("database is locked", code=ErrorCode.INTERNAL_ERROR)

    card = {"bots": [bot("coder", events=["ci.run_finished"])]}
    with monkeypatch.context() as patched:
        patched.setattr(bot_push.BotPushStore, "prepare_account", broken)
        assert not (await stage.provision(**card)).ok
    account_id = stage.push_account("coder").account_id
    SqlAlchemyChatStore(stage.db_uri).rotate_agent_token(account_id, JENS)

    repeated = await stage.provision(**card)

    (entry,) = repeated.payload["bots"]
    assert (entry["result"], entry["events"]) == ("existing", ["ci.run_finished"])
    assert "bot_push_rotate_secret" in entry["hint"]
    assert stage.push_account("coder").push_secret_version == 1


async def test_ac_pv_05_an_error_during_setup_does_not_strand_the_account(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise OmnigentError("database is locked", code=ErrorCode.INTERNAL_ERROR)

    card = {"bots": [bot("coder")], "answers": {"integration_branch": "staging"}}
    with monkeypatch.context() as patched:
        patched.setattr(bot_push.BotPushStore, "prepare_account", broken)
        assert not (await stage.provision(**card)).ok

    finished = await stage.provision(**card)

    (entry,) = finished.payload["bots"]
    assert entry["result"] == "finished", finished
    assert entry["events"] == sorted(project_provisioning.DEFAULT_EVENTS)
    guide = {"project_id": finished.payload["project"]["id"]}
    read = await stage.call("onboarding_get_guide", guide, token=stage.token("coder"))
    assert read.payload["prefilled_answers"] == card["answers"]


@pytest.mark.parametrize("obstacle", ["own", "foreign", "file"])
async def test_ac_pv_05_a_conflict_leaves_existing_accounts_and_files_alone(
    stage: Stage, obstacle: str
) -> None:
    before = None
    if obstacle == "file":
        stage.directory.mkdir(mode=0o700)
        (stage.directory / "coder.credentials").write_text("keep")
    else:
        owner = JENS if obstacle == "own" else ANNA
        taken = SqlAlchemyChatStore(stage.db_uri).create_agent_account(owner, "Coder", "coder")
        assert taken.issue is not None
        before = stage.push_account("coder")

    preview = await stage.provision(confirm=False)
    refused = await stage.provision()

    assert [entry["action"] for entry in preview.payload["plan"]["bots"]] == ["create", "conflict"]
    assert refused.code == "conflict" and "coder" in refused.text
    assert _project_names(stage) == [] and stage.store.account_by_ref("lead") is None
    if before is None:
        assert (stage.directory / "coder.credentials").read_text() == "keep"
    else:
        assert stage.push_account("coder") == before


async def test_the_account_limit_is_checked_before_anything_is_created(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_AGENT_ACCOUNT_LIMIT", "1")
    refused = await stage.provision()
    assert refused.code == "agent_account_limit"
    assert _project_names(stage) == [] and stage.store.account_by_ref("lead") is None


# ── AC-PV-06 ─────────────────────────────────────────────────────────


async def test_ac_pv_06_every_step_is_audited_with_bot_and_owner(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    lead = stage.store.account_by_ref("lead")
    assert (await stage.register("coder", project_id, 9480, token=stage.token("lead"))).ok
    revoke = {"action": "revoke", "project_id": project_id, "confirm": True}
    assert (await stage.call("onboarding_delegate", revoke)).ok

    entries = stage.audits("coder", project_id)
    account = stage.store.account_by_ref("coder")

    assert account is not None and lead is not None
    assert [entry.action for entry in entries] == [
        "start",
        "provision",
        "credentials_stored",
        "delegate",
        "callback_registered",
        "callback_test",
        "delegate_revoke",
    ]
    by_action = {entry.action: entry for entry in entries}
    for action in (
        "provision",
        "credentials_stored",
        "delegate",
        "callback_registered",
        "callback_test",
        "delegate_revoke",
    ):
        detail = by_action[action].detail
        assert (detail["principal_id"], detail["owner_id"]) == (account.principal_id, JENS)
    assert by_action["provision"].actor_id == JENS
    assert by_action["callback_registered"].actor_id == lead.principal_id
    text = json.dumps([entry.detail for entry in entries])
    assert all(stage.secrets("coder")[key] not in text for key in _SECRET_KEYS)
    assert "9480" not in text


async def test_a_revocation_wins_over_a_grant_from_a_faster_clock(stage: Stage) -> None:
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    account = stage.store.account_by_ref("coder")
    assert account is not None
    record = stage.store.get(account.id, project_id)
    assert record is not None
    states = {"delegate", "delegate_revoke"}

    stage.store.add_audit(
        record,
        at=1,
        actor_kind="user",
        actor_id=JENS,
        action="delegate_revoke",
        detail={},
        supersedes=states,
    )

    latest = stage.store.latest_audit(record.id, states)
    assert latest is not None and latest.action == "delegate_revoke"


# ── The switch ───────────────────────────────────────────────────────


async def test_the_tools_follow_the_switch_without_a_restart(stage: Stage) -> None:
    async def listed() -> set[str]:
        response = await rpc(stage.client, "tools/list", user=JENS)
        return {tool["name"] for tool in response.json()["result"]["tools"]}

    new = {"project_provision", "onboarding_delegate", "onboarding_register_callback"}
    project_id = (await stage.provision(orchestrator="lead")).payload["project"]["id"]
    on = await listed()
    config = stage.directory.parent / "provisioning-config.yaml"
    status = {"account": "coder", "project_id": project_id}
    assert "verification" in (await stage.call("onboarding_status", status)).payload
    config.write_text("provisioning:\n  enabled: false\n")
    assert "verification" not in (await stage.call("onboarding_status", status)).payload

    assert new <= on
    assert await listed() == on - new
    assert (await stage.provision()).code == "not_found"
    refused = await stage.register("coder", project_id, 9490, token=stage.token("lead"))
    assert refused.code == "not_found"


async def test_a_bot_cannot_provision(stage: Stage) -> None:
    unscoped = SqlAlchemyChatStore(stage.db_uri).create_agent_account(JENS, "Free", "free")
    assert unscoped.issue is not None

    refused = await stage.call(
        "project_provision",
        {"project_name": f"p-{uuid.uuid4().hex[:6]}", "bots": [bot("lead")], "confirm": True},
        token=unscoped.issue.token,
    )

    assert refused.code == "forbidden"
    assert _project_names(stage) == []
