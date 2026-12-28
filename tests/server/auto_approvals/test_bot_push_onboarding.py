"""Bot push through MCP onboarding (ADR-0012, AC-AAP-019, 026, 032..039).

Reuses the guide and answer helpers of ``test_mcp_onboarding.py``. Receivers
are local ``httpx.MockTransport`` endpoints.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlChatAgentAccount
from omnigent.db.utils import get_or_create_engine
from omnigent.server import bot_push
from omnigent.server.agent_account_tokens import decrypt_callback_auth, derive_push_secret
from omnigent.stores.approval_store import ApprovalStore
from tests.server.auto_approvals.testkit import (
    Bot,
    Outcome,
    World,
)
from tests.server.chat_testkit import JENS, headers_for, tools_call
from tests.server.test_mcp_onboarding import _answers, _write_guide

pytestmark = pytest.mark.asyncio

CURL = {"command": "curl https://example.com/health"}
HOOK = "https://127.0.0.1:{port}/hook"


@dataclass
class Flow:
    world: World
    orchestrator: Bot
    guides: Path

    async def call(self, name: str, args: dict[str, Any], *, bot: Bot | None = None) -> Outcome:
        response = await tools_call(
            self.world.client,
            name,
            args,
            token=None if bot is None else bot.token,
            user=JENS if bot is None else None,
        )
        return Outcome.of(response)

    async def guide(self, bot: Bot) -> dict[str, Any]:
        outcome = await self.call(
            "onboarding_get_guide", {"project_id": self.world.project_id}, bot=bot
        )
        assert outcome.ok, outcome
        return outcome.payload

    async def start(self, bot: Bot) -> Outcome:
        return await self.call(
            "onboarding_start",
            {"account": bot.handle, "project_id": self.world.project_id, "confirm": True},
        )

    async def submit(
        self, bot: Bot, *, answers: dict[str, str] | None = None, **extra: Any
    ) -> Outcome:
        guide = await self.guide(bot)
        return await self.call(
            "onboarding_submit_answers",
            {
                "project_id": self.world.project_id,
                "guide_hash": guide["guide_hash"],
                "answers": answers or _answers(),
                "confirm": True,
                **extra,
            },
            bot=bot,
        )

    async def approve(self, bot: Bot) -> Outcome:
        reviewed = await self.call(
            "onboarding_review",
            {
                "account": bot.handle,
                "project_id": self.world.project_id,
                "verdict": "PASS",
                "reviewer": "deepseek",
                "fallback_for_claude": True,
                "confirm": True,
            },
            bot=self.orchestrator,
        )
        assert reviewed.ok, reviewed
        return await self.call(
            "onboarding_approve",
            {"account": bot.handle, "project_id": self.world.project_id, "confirm": True},
        )

    async def onboard(self, handle: str, port: int, **extra: Any) -> tuple[Bot, Outcome, Outcome]:
        """start -> submit with callback -> approve. Returns ``(bot, submit, approve)``."""
        bot = self.world.make_bot(handle, callback=False)
        assert (await self.start(bot)).ok
        submitted = await self.submit(bot, callback_url=HOOK.format(port=port), **extra)
        assert submitted.ok, submitted
        bot.port = port
        approved = await self.approve(bot)
        assert approved.ok, approved
        return bot, submitted, approved


@pytest_asyncio.fixture()
async def flow(world: World, monkeypatch: pytest.MonkeyPatch) -> Flow:
    guides = world.tmp_path / "guides"
    _write_guide(guides, world.project_id)
    monkeypatch.setenv("OMNIGENT_ONBOARDING_GUIDES_DIR", str(guides))
    bot_push.set_transport_for_tests(httpx.MockTransport(world.receivers.handle))
    orchestrator = world.make_bot("onboarding-orchestrator", callback=False)
    return Flow(world, orchestrator, guides)


def _account_row(world: World, bot: Bot) -> SqlChatAgentAccount:
    with Session(get_or_create_engine(world.db_uri)) as session:
        row = session.execute(
            select(SqlChatAgentAccount).where(SqlChatAgentAccount.id == bot.account_id)
        ).scalar_one()
        session.expunge(row)
        return row


# ── AC-AAP-039 / 036 / 037: the whole flow ───────────────────────────


async def test_ac_aap_039_full_onboarding_flow_through_pushed_escalation_and_answer(
    flow: Flow,
) -> None:
    """AC-AAP-039: onboarding start to a pushed, answered escalation, end to end."""
    world = flow.world
    bot = world.make_bot("flow-bot", callback=False)
    port = 9301

    started = await flow.start(bot)
    assert started.ok and started.payload["status"] == "invited"
    submitted = await flow.submit(bot, callback_url=HOOK.format(port=port))
    secret = submitted.payload["bot_push"]["signing_secret"]
    bot.port = port
    approved = await flow.approve(bot)

    assert secret == derive_push_secret(bot.account_id, 1)
    assert approved.payload["status"] == "active"
    assert approved.payload["push_test"]["status"] == "delivered"
    (ping,) = world.receivers.events(port, "bot_push.test")
    assert bot_push.verify_signature(
        secrets=[secret],
        timestamp=ping.headers["x-omnigent-timestamp"],
        signature_header=ping.headers["x-omnigent-signature"],
        body=ping.content,
    )

    eid, task = world.post_hook("Bash", CURL)
    row = await world.wait_pending(bot, eid)
    await world.wait_queued(bot, eid)
    await world.deliver()
    answered = await world.resolve(bot, eid, "accept")
    hook_response = await asyncio.wait_for(task, 20)
    await world.deliver()

    assert row["status"] == "pending_bot"
    (pushed,) = world.receivers.events(port, "approval.requested")
    assert json.loads(pushed.content)["data"]["elicitation_id"] == eid
    assert answered.ok
    assert hook_response.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    assert len(world.receivers.events(port, "approval.resolved")) == 1


async def test_ac_aap_036_active_bot_sees_pushes_and_answers_within_its_project(
    flow: Flow,
) -> None:
    """AC-AAP-036: right after activation: approvals_pending, push, and answer_elicitation work."""
    world = flow.world
    bot, _submitted, _approved = await flow.onboard("fresh-bot", 9302)
    eid, task = world.post_hook("Bash", CURL)
    await world.wait_pending(bot, eid)
    await world.wait_queued(bot, eid)
    await world.deliver()
    answered = await world.resolve(bot, eid, "decline")
    await task

    assert answered.ok
    assert len(world.receivers.events(9302, "approval.requested")) == 1


# ── AC-AAP-019 / 026 / 032: callback input ───────────────────────────


async def test_ac_aap_019_callback_url_answer_sets_the_account_webhook(flow: Flow) -> None:
    """AC-AAP-019: ``callback_url`` as an onboarding answer becomes the account webhook_url."""
    bot = flow.world.make_bot("answer-bot", callback=False)
    await flow.start(bot)
    url = HOOK.format(port=9303)

    submitted = await flow.submit(bot, answers={**_answers(), "callback_url": url})

    assert submitted.ok, submitted
    assert flow.world.push_store.get_account(bot.account_id).webhook_url == url


async def test_ac_aap_019_invalid_callback_url_is_rejected_and_not_stored(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-AAP-019 / 026: a non-https or internal callback_url is invalid_webhook (FR-065)."""
    monkeypatch.delenv(bot_push.ALLOW_LOCALHOST_ENV)
    bot = flow.world.make_bot("bad-url-bot", callback=False)
    await flow.start(bot)

    for url in ("http://bot.example.com/hook", "https://169.254.169.254/x", "https://10.1.1.1/x"):
        rejected = await flow.submit(bot, callback_url=url)
        assert (rejected.ok, rejected.code) == (False, "invalid_webhook"), url

    assert flow.world.push_store.get_account(bot.account_id).webhook_url == ""


async def test_ac_aap_026_callback_type_auth_and_events_are_validated(flow: Flow) -> None:
    """AC-AAP-026: unknown type/events are refused; grokbot_routine without bearer is allowed
    but reports callback_auth_stored:false with a hint to use the REST route."""
    bot = flow.world.make_bot("validate-bot", callback=False)
    await flow.start(bot)
    url = HOOK.format(port=9304)

    unknown_type = await flow.submit(bot, callback_url=url, callback_type="carrier_pigeon")
    unknown_event = await flow.submit(bot, callback_url=url, events=["nope.event"])
    empty_events = await flow.submit(bot, callback_url=url, events=[])
    no_auth = await flow.submit(bot, callback_url=url, callback_type="grokbot_routine")

    assert unknown_type.code == "invalid_callback_type"
    assert unknown_event.code == empty_events.code == "invalid_events"
    # grokbot_routine without a bearer is now accepted; deliveries will fail until set.
    assert no_auth.ok, no_auth
    bp = no_auth.payload["bot_push"]
    assert bp["callback_auth_stored"] is False
    assert "callback_auth_hint" in bp
    assert "/callback-auth" in bp["callback_auth_hint"]


async def test_ac_aap_026_callback_auth_is_encrypted_at_rest_and_never_returned_or_logged(
    flow: Flow, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-AAP-026: Bearer is AES-GCM sealed via REST route; never returned, logged, or echoed."""
    plaintext = "routine-bearer-value-xyz"
    bot = flow.world.make_bot("auth-bot", callback=False)
    await flow.start(bot)
    url = HOOK.format(port=9305)

    # Submit without bearer — now allowed; callback_auth_stored is false until owner sets it.
    submitted = await flow.submit(
        bot,
        callback_url=url,
        callback_type="grokbot_routine",
    )
    assert submitted.ok, submitted
    assert submitted.payload["bot_push"]["callback_auth_stored"] is False

    # Owner stores the bearer via the REST route.
    with caplog.at_level(logging.DEBUG):
        rest = await flow.world.client.patch(
            f"/v1/agent-accounts/{bot.account_id}/callback-auth",
            json={"callback_url": url, "callback_auth": plaintext},
            headers=headers_for(JENS),
        )
        assert rest.status_code == 200, rest.text
        assert rest.json()["callback_auth_stored"] is True
        status = await flow.call(
            "onboarding_status", {"project_id": flow.world.project_id, "account": bot.handle}
        )
        guide = await flow.guide(bot)

    stored = _account_row(flow.world, bot).callback_auth
    assert stored and stored.startswith("v2:") and plaintext not in stored
    assert decrypt_callback_auth(bot.account_id, stored, callback_url=url) == plaintext
    assert decrypt_callback_auth("another-account", stored, callback_url=url) is None
    moved_url = HOOK.format(port=9306)
    assert decrypt_callback_auth(bot.account_id, stored, callback_url=moved_url) is None
    everything = json.dumps([submitted.payload, rest.json(), status.payload, guide]) + caplog.text
    assert plaintext not in everything
    assert plaintext not in rest.text
    moved = await flow.submit(bot, callback_url=moved_url, callback_type="grokbot_routine")
    assert moved.ok
    assert moved.payload["bot_push"]["callback_auth_stored"] is False
    assert not flow.world.push_store.set_callback_auth(
        bot.account_id, callback_url=url, callback_auth=stored
    )
    assert _account_row(flow.world, bot).callback_auth is None


async def test_ac_aap_026_dry_run_preview_never_echoes_callback_auth(flow: Flow) -> None:
    """AC-AAP-026: callback_auth sent to MCP is rejected as unknown; value never echoed."""
    bot = flow.world.make_bot("preview-bot", callback=False)
    await flow.start(bot)
    guide = await flow.guide(bot)
    secret = "preview-secret-value"

    # callback_auth was removed from the MCP schema; callers that still send it get
    # invalid_arguments so the value is never processed, echoed, or logged.
    rejected = await flow.call(
        "onboarding_submit_answers",
        {
            "project_id": flow.world.project_id,
            "guide_hash": guide["guide_hash"],
            "answers": _answers(),
            "callback_url": HOOK.format(port=9306),
            "callback_type": "grokbot_routine",
            "callback_auth": secret,
        },
        bot=bot,
    )

    assert rejected.code == "invalid_arguments", rejected
    assert secret not in rejected.text


async def test_ac_aap_032_events_subscription_filters_pushes_and_default_is_all(
    flow: Flow,
) -> None:
    """AC-AAP-032: ``events`` narrows what is enqueued; omitted means every 3.7 event."""
    world = flow.world
    narrow, narrow_submit, _ = await flow.onboard(
        "narrow-bot", 9307, events=["approval.requested"]
    )
    wide, wide_submit, _ = await flow.onboard("wide-bot", 9308)

    for event_type in bot_push.EVENT_TYPES:
        bot_push.publish(
            event_type=event_type,
            project_id=world.project_id,
            session_id=world.session_id,
            data={},
            dedupe_key=f"sub-{event_type}",
            location=world.db_uri,
        )

    narrow_types = {r.event_type for r in world.deliveries(narrow)} - {"bot_push.test"}
    wide_types = {r.event_type for r in world.deliveries(wide)} - {"bot_push.test"}
    assert narrow_submit.payload["bot_push"]["events"] == ["approval.requested"]
    assert narrow_types == {"approval.requested"}
    assert wide_submit.payload["bot_push"]["events"] == list(bot_push.EVENT_TYPES)
    assert wide_types == set(bot_push.EVENT_TYPES)


# ── AC-AAP-033 / 034: signing secret ─────────────────────────────────


async def test_ac_aap_033_signing_secret_is_returned_once_and_never_stored_or_logged(
    flow: Flow, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-AAP-033: shown in the submit response only; DB holds a version, not the value."""
    bot = flow.world.make_bot("once-bot", callback=False)
    await flow.start(bot)

    with caplog.at_level(logging.DEBUG):
        first = await flow.submit(bot, callback_url=HOOK.format(port=9309))
        again = await flow.submit(bot, callback_url=HOOK.format(port=9309))
        status = await flow.call(
            "onboarding_status", {"project_id": flow.world.project_id, "account": bot.handle}
        )

    secret = first.payload["bot_push"]["signing_secret"]
    assert secret == derive_push_secret(bot.account_id, 1)
    assert "signing_secret" not in again.payload.get("bot_push", {})
    assert secret not in json.dumps([again.payload, status.payload]) + caplog.text
    row = _account_row(flow.world, bot)
    assert row.push_secret_version == 1
    assert all(secret != value for value in vars(row).values() if isinstance(value, str))
    assert not any(secret in str(value) for value in vars(row).values())


async def test_ac_aap_034_rotation_shows_a_new_secret_once_and_overlaps_the_old_one(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-AAP-034: rotation shows the new secret once; both verify during the overlap."""
    from omnigent.db.utils import now_epoch_us

    world = flow.world
    audited: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "omnigent.server.routes.agent_accounts.add_audit_attrs",
        lambda **attrs: audited.append(attrs),
    )
    bot, submitted, _ = await flow.onboard("rotate-bot", 9310)
    old_secret = submitted.payload["bot_push"]["signing_secret"]

    preview = await flow.call("bot_push_rotate_secret", {}, bot=bot)
    assert preview.payload["dry_run"] is True
    assert world.push_store.get_account(bot.account_id).push_secret_version == 1

    rotated = await flow.call("bot_push_rotate_secret", {"confirm": True}, bot=bot)
    new_secret = rotated.payload["signing_secret"]
    assert new_secret == derive_push_secret(bot.account_id, 2) != old_secret
    assert (
        rotated.payload["signing_secret_version"],
        rotated.payload["previous_valid_seconds"],
    ) == (2, 600)

    bot_push.publish(
        event_type="approval.resolved",
        project_id=world.project_id,
        session_id=world.session_id,
        data={},
        dedupe_key="rot-1",
        location=world.db_uri,
    )
    await world.deliver()
    request = world.receivers.events(9310, "approval.resolved")[0]
    header = request.headers["x-omnigent-signature"]
    assert header.count("v1=") == 2
    for secret in (new_secret, old_secret):
        assert bot_push.verify_signature(
            secrets=[secret],
            timestamp=request.headers["x-omnigent-timestamp"],
            signature_header=header,
            body=request.content,
        )

    account = world.push_store.get_account(bot.account_id)
    later = now_epoch_us() + 601 * 1_000_000
    assert len(bot_push.account_secrets(account, now_us=later, overlap_seconds=600)) == 1
    assert [a for a in audited if a.get("action") == "chat.agent_account.push_secret_rotate"]
    assert new_secret not in json.dumps(audited, default=str)


# ── AC-AAP-035: membership comes from the onboarding gate ────────────


async def test_ac_aap_035_membership_follows_scope_and_active_onboarding_only(flow: Flow) -> None:
    """AC-AAP-035: project_ids + active onboarding decide membership; no separate registry."""
    world = flow.world
    store = ApprovalStore(world.db_uri)
    bot = world.make_bot("gate-bot", callback=False)
    out_of_scope = world.make_bot(
        "gate-out", callback=False, project_ids=("44444444444444444444444444444444",)
    )

    def members() -> set[str]:
        return {m.account_id for m in store.project_members(world.project_id)}

    assert bot.account_id in members()  # no onboarding row: same rule as the onboarding gate
    await flow.start(bot)
    assert bot.account_id not in members()  # invited is not active
    await flow.submit(bot)
    assert bot.account_id not in members()
    await flow.approve(bot)
    assert bot.account_id in members()
    assert out_of_scope.account_id not in members()


# ── AC-AAP-037: ping to the new bot only ─────────────────────────────


async def test_ac_aap_037_ping_goes_to_the_new_bot_only_and_is_in_its_delivery_log(
    flow: Flow,
) -> None:
    """AC-AAP-037: one signed bot_push.test at approval, result in the response and own log."""
    world = flow.world
    existing = world.make_bot("existing-member")
    bot, _submitted, approved = await flow.onboard("ping-bot", 9311)

    log = await flow.call("bot_push_deliveries", {}, bot=bot)
    entries = [e for e in log.payload["data"] if e["event_type"] == "bot_push.test"]

    assert approved.payload["push_test"]["status"] == "delivered"
    assert approved.payload["push_test"]["http_code"] == 200
    assert len(world.receivers.events(9311, "bot_push.test")) == 1
    assert world.receivers.requests[existing.port] == []
    assert [(e["status"], e["last_http_code"]) for e in entries] == [("delivered", 200)]
    assert [r for r in world.deliveries(existing) if r.event_type == "bot_push.test"] == []


async def test_ac_aap_037_failed_ping_is_reported_but_does_not_block_activation(
    flow: Flow,
) -> None:
    """AC-AAP-037: a receiver that answers 500 -> push_test failed + HTTP code; bot is active."""
    flow.world.receivers.status[9312] = 500
    _bot, _submitted, approved = await flow.onboard("failing-ping-bot", 9312)

    assert approved.payload["status"] == "active"
    assert approved.payload["push_test"]["status"] == "failed"
    assert approved.payload["push_test"]["http_code"] == 500


# ── AC-AAP-038: guide and docs ───────────────────────────────────────


async def test_ac_aap_038_guide_and_docs_explain_callback_setup_and_verification(
    flow: Flow,
) -> None:
    """AC-AAP-038: onboarding_get_guide carries bot_push steps; docs have the receiver sample."""
    bot = flow.world.make_bot("guide-bot", callback=False)
    await flow.start(bot)
    guide = await flow.guide(bot)

    steps = " ".join(guide["bot_push"]["steps"])
    for needle in (
        "callback_url",
        "X-Omnigent-Signature",
        "300",
        "X-Omnigent-Event-Id",
        "bot_push.test",
    ):
        assert needle in steps, needle
    raw = (flow.guides / f"{flow.world.project_id}.yaml").read_bytes()
    assert guide["guide_hash"] == hashlib.sha256(raw).hexdigest()  # guide file is unchanged (0.15)

    docs = (Path(__file__).resolve().parents[3] / "docs" / "APPROVAL_POLICY.md").read_text()
    for needle in ("callback_url", "signing_secret", "hmac.compare_digest", "bot_push.test"):
        assert needle in docs, needle


async def test_ac_aap_032_rejected_submission_does_not_change_the_callback(flow: Flow) -> None:
    """AC-AAP-032: a submit refused by the status guard stores no callback and no secret."""
    bot, _submitted, _approved = await flow.onboard("status-guard-bot", 9341)
    before = flow.world.push_store.get_account(bot.account_id)

    refused = await flow.submit(
        bot, answers=_answers(branch="other-branch"), callback_url=HOOK.format(port=9342)
    )

    after = flow.world.push_store.get_account(bot.account_id)
    assert (refused.ok, refused.code) == (False, "invalid_status")
    assert after.webhook_url == HOOK.format(port=9341)
    assert after.push_secret_version == before.push_secret_version


async def test_ac_aap_032_idempotent_resubmit_with_a_new_callback_is_audited_without_the_url(
    flow: Flow,
) -> None:
    """AC-AAP-032: same answers with a changed callback write a callback_changed audit row."""
    from omnigent.stores.onboarding_store import OnboardingStore

    bot, _submitted, _approved = await flow.onboard("callback-move-bot", 9351)
    new_url = HOOK.format(port=9352)

    again = await flow.submit(bot, callback_url=new_url)

    assert again.ok, again
    assert flow.world.push_store.get_account(bot.account_id).webhook_url == new_url
    store = OnboardingStore(flow.world.db_uri)
    record = store.get(bot.account_id, flow.world.project_id)
    changed = [a for a in store.audits(record.id) if a.action == "callback_changed"]
    assert [a.detail.get("callback_changed") for a in changed] == [True]
    assert "9352" not in json.dumps([a.detail for a in store.audits(record.id)])


# ── MCP Events ───────────────────────────────────────────────────────


async def test_a_bot_learns_the_outcome_of_its_onboarding(flow: Flow, events_on: None) -> None:
    from tests.server.auto_approvals.mcp_events_kit import Events

    bot = flow.world.make_bot("applicant", callback=False)
    other = flow.world.make_bot("bystander", project_ids=(), callback=False)
    applicant, bystander = (Events(flow.world, token=item.token) for item in (bot, other))
    cursor = (await applicant.poll(name="onboarding.rework"))["cursor"]

    async def outcomes(caller: Events) -> list[tuple[str, dict[str, Any]]]:
        pages = [
            await caller.poll(cursor, name=name)
            for name in ("onboarding.rework", "onboarding.approved")
        ]
        return [(event["name"], event["data"]) for page in pages for event in page["events"]]

    assert (await flow.start(bot)).ok
    assert (await flow.submit(bot)).ok
    reviewed = await flow.call(
        "onboarding_review",
        {
            "account": bot.handle,
            "project_id": flow.world.project_id,
            "verdict": "REWORK",
            "findings": ["a finding only the status tool shows"],
            "confirm": True,
        },
        bot=flow.orchestrator,
    )
    assert reviewed.ok, reviewed
    fields = {
        "project_id": flow.world.project_id,
        "session_id": None,
        "account_id": bot.account_id,
        "handle": bot.handle,
        "rework_count": 1,
    }
    assert await outcomes(applicant) == [("onboarding.rework", {**fields, "status": "rework"})]

    assert (await flow.submit(bot)).ok
    assert (await flow.approve(bot)).ok
    assert (
        await flow.call(
            "onboarding_approve",
            {"account": bot.handle, "project_id": flow.world.project_id, "confirm": True},
        )
    ).ok
    assert (await outcomes(applicant))[1:] == [
        ("onboarding.approved", {**fields, "status": "active"})
    ]
    assert await outcomes(bystander) == []


async def test_new_event_names_are_accepted_only_with_mcp_events(
    flow: Flow, config_file: Path
) -> None:
    from omnigent.server import mcp_events

    bot = flow.world.make_bot("chooser", callback=False)
    assert (await flow.start(bot)).ok
    wanted = {"callback_url": HOOK.format(port=9190), "events": ["provider.failover"]}
    refused = await flow.submit(bot, **wanted)
    assert refused.code == "invalid_events"
    config_file.write_text("mcp_events:\n  enabled: true\n")
    mcp_events.reset_for_tests()
    assert (await flow.submit(bot, **wanted)).ok
