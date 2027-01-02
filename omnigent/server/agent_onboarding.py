"""MCP agent onboarding: guide, answers, review, and owner approval.

Decisions for this version, where the spec left a question open:

* Guide files resolve from ``OMNIGENT_ONBOARDING_GUIDES_DIR/<project_id>.yaml``,
  then ``~/dev/omnigent-agents/<project_id>/onboarding.yaml``, then the bundled
  default. The hash is the file's SHA-256.
* ``onboarding_approve`` accepts a human owner or an admin. An ``ogc_`` token
  is forbidden. The orchestrator is a human owner or an agent whose handle is
  listed on the guide or in ``OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES``.
* Until the target project's row is ``active``, writes for that project are
  refused. A call names the project via ``project_id``, a filed session, or
  the account's only project. Several projects and no target stay fail-closed.
  ``chat_*`` stays allowed. Findings come back from ``onboarding_status``.
* A bot with no onboarding row for that project is not gated, so existing
  accounts keep working until ``onboarding_start`` or ``onboarding_import``.
* Clocks advance when status is read. ``now_us`` is accepted only when
  ``OMNIGENT_ONBOARDING_ALLOW_CLOCK`` is true. There is no chat scheduler.
* Host offline keeps status ``invited`` and refuses ``create_session`` without
  ``host_id``. A missing host store reports ``unknown`` and does not block.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from omnigent.db.utils import now_epoch_us
from omnigent.server.agent_onboarding_guide import (
    OnboardingGuide,
    guide_payload,
    load_guide,
)
from omnigent.server.agent_onboarding_secrets import contains_secret
from omnigent.server.chat_access import principal_kind
from omnigent.server.feature_flags import Feature
from omnigent.server.mcp_tool_meta import annotate_tools
from omnigent.stores.onboarding_store import (
    AccountRef,
    OnboardingRecord,
    OnboardingStore,
)

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

NOT_ONBOARDING = object()
_CLOCK_ENV = "OMNIGENT_ONBOARDING_ALLOW_CLOCK"
_HANDLES_ENV = "OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES"
_MAX_REWORK = 3

TOOL_NAMES = frozenset(
    {
        "onboarding_get_guide",
        "onboarding_status",
        "onboarding_start",
        "onboarding_submit_answers",
        "onboarding_review",
        "onboarding_approve",
        "onboarding_suspend",
        "onboarding_reset",
        "onboarding_import",
    }
)
# Offered only while ``provisioning.enabled`` is true (project_provisioning).
PROVISIONING_TOOL_NAMES = frozenset(
    {"project_provision", "onboarding_delegate", "onboarding_register_callback"}
)
# Audit actions that are also the stored state of a provisioned account.
PROVISIONED = "provision"
DELEGATED = "delegate"
DELEGATION_REVOKED = "delegate_revoke"
CALLBACK_TEST = "callback_test"
# A delegate whose own onboarding has one of these states may not use its delegation.
_DELEGATE_BLOCKED = frozenset({"suspended", "blocked", "access_failed"})
WRITE_TOOLS = TOOL_NAMES - {"onboarding_get_guide", "onboarding_status"}
CORE_WRITE_TOOLS = frozenset(
    {
        "create_session",
        "send_message",
        "interrupt_turn",
        "stop_session",
        "answer_elicitation",
    }
)
_WRITE_ACTIONS = frozenset(
    {
        "delete",
        "write",
        "edit",
        "shell",
        "set",
        "create",
        "update",
        "revoke",
        "remove",
        "add",
        "rename",
    }
)


class OnboardingError(Exception):
    """A refused onboarding call. ``code`` is safe to return to the client."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True)
class Caller:
    """The authenticated MCP principal."""

    principal_id: str
    kind: str
    is_admin: bool


class OnboardingService:
    """State machine over :class:`OnboardingStore`."""

    def __init__(
        self,
        storage_location: str,
        *,
        guides_dir: str | None = None,
        host_probe: Callable[[str], str] | None = None,
    ) -> None:
        self._store = OnboardingStore(storage_location)
        self._guides_dir = guides_dir
        self._host_probe = host_probe or (lambda _owner: "unknown")

    @property
    def storage_location(self) -> str:
        return self._store.storage_location

    @property
    def host_probe(self) -> Callable[[str], str]:
        return self._host_probe

    def get_guide(self, caller: Caller, project_id: str) -> dict[str, Any]:
        """Return the guide for a project the caller may see."""
        self._require_project_visible(caller, project_id)
        guide = self._guide(project_id)
        record = self._record_for_caller(caller, project_id)
        delta = record is not None and record.status == "refresh_required"
        payload = guide_payload(guide, project_id, delta=delta)
        if record is not None:
            payload["status"] = record.status
            draft = _draft_answers(record)
            if draft:
                payload["prefilled_answers"] = draft
        # Outside the guide file, so it does not change guide_hash.
        from omnigent.server.bot_push import CALLBACK_GUIDE

        payload["bot_push"] = CALLBACK_GUIDE
        return payload

    def status(
        self,
        caller: Caller,
        *,
        account_ref: str | None,
        project_id: str,
        now_us: int | None = None,
        persist_refresh: bool = True,
    ) -> dict[str, Any]:
        """Read one record, advancing clocks and the access checks."""
        from omnigent.server import project_provisioning

        account = self._target_account(caller, account_ref)
        self._require_can_read(caller, account, project_id)
        now = self._now(now_us)
        guide = self._guide(project_id)
        record = self._store.get(account.id, project_id)
        if record is None:
            payload = self._absent(caller, account, project_id, guide, now)
        else:
            changed = self._refresh(record, account, guide, now)
            if changed and persist_refresh:
                self._store.save(record)
            payload = self._view(caller, account, record, guide)
        if project_provisioning.enabled():
            payload["verification"] = self._verification(account, project_id)
        return payload

    def _verification(self, account: AccountRef, project_id: str) -> list[dict[str, Any]]:
        """What setup has to prove: scope, callback, connector, and a readable name."""
        from omnigent.server import bot_push

        scope: dict[str, Any] = {"name": "scope", "result": "ok"}
        if not _exact_scope(account, project_id):
            scope |= {"result": "scope_mismatch", "hint": "scope must be exactly this project"}
        elif not self._store.project_owned(account.owner_id, project_id):
            scope |= {"result": "project_missing", "hint": "the owner has no such project"}
        connector: dict[str, Any] = {"name": "connector", "result": "ok"}
        if account.last_seen_at is None:
            connector |= {"result": "not_seen", "hint": "no /mcp call with this account's token"}
        else:
            connector["last_seen_at"] = account.last_seen_at
        name = account.display_name.strip()
        identity = {
            "name": "identity",
            "result": "ok" if name else "missing",
            "display_name": name,
        }
        callback: dict[str, Any] = {"name": "callback", "result": "not_configured"}
        location_uri = self._store.storage_location
        pushes = bot_push.store_for(location_uri)
        target = None if pushes is None else pushes.get_account(account.id)
        if pushes is not None and target is not None and target.webhook_url:
            from omnigent.server.agent_account_tokens import webhook_host
            from omnigent.server.delegated_callbacks import delegated_callback

            callback["host"] = webhook_host(target.webhook_url, allow_http=True)
            delegated = delegated_callback(self._store, pushes, account)
            if delegated is not None:
                callback["set_by"] = delegated.setter_principal
            tested = bot_push.last_test_ping(pushes, target)
            if tested is None:
                callback |= {"result": "not_tested", "hint": "no bot_push.test to this callback"}
            elif tested.delivered_at is not None:
                callback |= {"result": "ok", "tested_at": tested.delivered_at}
            else:
                callback |= {"result": "failed", "hint": tested.last_error_code or tested.status}
        return [scope, callback, connector, identity]

    def start(
        self,
        caller: Caller,
        *,
        account_ref: str,
        project_id: str,
        predecessor: str | None = None,
        now_us: int | None = None,
    ) -> dict[str, Any]:
        """Open an invited record. A second call returns the same row."""
        account = self._require_account(account_ref, include_revoked=False)
        self._require_orchestrator(caller, account, project_id)
        if account.project_ids is None or project_id not in account.project_ids:
            raise OnboardingError("not_found")
        now = self._now(now_us)
        guide = self._guide(project_id)
        existing = self._store.get(account.id, project_id)
        if existing is not None:
            self._refresh(existing, account, guide, now)
            self._store.save(existing)
            view = self._view(caller, account, existing, guide)
            view["idempotent"] = True
            return view
        previous_id = self._predecessor_id(predecessor, project_id)
        record = OnboardingRecord(
            id=uuid.uuid4().hex,
            account_id=account.id,
            project_id=project_id,
            status="invited",
            guide_version=guide.version,
            guide_hash=guide.guide_hash,
            answers=None,
            answers_hash=None,
            rework_count=0,
            findings=[],
            owner_notices=[],
            bot_notices=[],
            review=None,
            archive=[],
            generation=1,
            previous_id=previous_id,
            opened_at=now,
            updated_at=now,
            submitted_at=None,
            approved_by=None,
            host_check=None,
        )
        saved = self._store.save(record)
        self._audit(caller, saved, "start", now, {"generation": saved.generation})
        _logger.info(
            "onboarding action=start account=%s project=%s status=%s",
            saved.account_id,
            saved.project_id,
            saved.status,
        )
        return self._view(caller, account, saved, guide)

    def submit(
        self,
        caller: Caller,
        *,
        project_id: str,
        guide_hash: str,
        answers: dict[str, str],
        callback: CallbackInput | None = None,
        now_us: int | None = None,
    ) -> dict[str, Any]:
        """Store answers for the caller's own account, or reject a secret.

        An optional callback (ADR-0012) becomes the account's bot-push target;
        the signing secret is issued and returned once, on the first callback.
        """
        account = self._require_subject(caller)
        if account.project_ids is None or project_id not in account.project_ids:
            raise OnboardingError("not_found")
        record = self._store.get(account.id, project_id)
        if record is None:
            raise OnboardingError("not_found")
        guide = self._guide(project_id)
        now = self._now(now_us)
        if guide_hash != guide.guide_hash:
            raise OnboardingError("guide_mismatch")
        answers = {**_draft_answers(record), **answers}
        if contains_secret(answers):
            self._reject_secret(caller, account, record, guide, now)
        questions = (
            guide.delta_questions if record.status == "refresh_required" else guide.questions
        )
        missing = [
            question.id
            for question in questions
            if question.required and not str(answers.get(question.id, "")).strip()
        ]
        if missing:
            raise OnboardingError("incomplete: " + ", ".join(missing))
        digest = _answers_hash(answers)
        idempotent = record.answers_hash == digest and record.status in {
            "submitted",
            "awaiting_owner",
            "active",
        }
        if not idempotent and record.status not in {
            "invited",
            "access_ok",
            "rework",
            "rejected_auto",
            "refresh_required",
        }:
            raise OnboardingError("invalid_status")
        # Store the callback only once the record may take this submission.
        push = self._apply_callback(
            account,
            _merge_callback(callback, answers),
            keep_events=self._has_card_events(record),
        )
        if idempotent:
            view = self._view(caller, account, record, guide)
            view["idempotent"] = True
            if push is not None:
                view["bot_push"] = push
                if push.get("callback_changed"):
                    # A changed target is audited even when the answers are unchanged.
                    self._audit(
                        caller,
                        record,
                        "callback_changed",
                        now,
                        {"callback_changed": True, "callback_type": push["callback_type"]},
                    )
            return view
        findings = _plausibility(guide, questions, answers)
        record.answers = dict(answers)
        record.answers_hash = digest
        record.findings = findings
        record.submitted_at = now
        record.updated_at = now
        record.guide_hash = guide.guide_hash
        record.guide_version = guide.version
        record.status = "awaiting_owner" if record.status == "refresh_required" else "submitted"
        saved = self._store.save(record)
        detail: dict[str, Any] = {"answers_hash": digest, "finding_count": len(findings)}
        if push is not None:
            detail["callback_set"] = True
            detail["callback_type"] = push["callback_type"]
            detail["callback_changed"] = bool(push.get("callback_changed"))
            detail["signing_secret_issued"] = "signing_secret" in push
        self._audit(caller, saved, "submit", now, detail)
        view = self._view(caller, account, saved, guide)
        if push is not None:
            view["bot_push"] = push
        return view

    def _apply_callback(
        self,
        account: AccountRef,
        callback: CallbackInput | None,
        *,
        keep_events: bool = False,
        also: Callable[[Session, bool], None] | None = None,
    ) -> dict[str, Any] | None:
        """Validate and store a callback; issue the signing secret on first use.

        :param keep_events: Omitted ``events`` keep the stored list instead of
            subscribing to every default event.
        :param also: See :meth:`BotPushStore.set_callback`.
        :returns: The bot-push view, with ``signing_secret`` only when issued now.
        """
        from omnigent.server import bot_push
        from omnigent.server.agent_account_tokens import (
            decrypt_callback_auth,
            derive_push_secret,
            encrypt_callback_auth,
        )

        url = None if callback is None else callback.url
        if callback is None or url is None:
            return None
        if bot_push.callback_url_rejected(url):
            raise OnboardingError("invalid_webhook", "callback_url is invalid")
        callback_type = callback.callback_type or bot_push.OMNIGENT_SIGNED
        if callback_type not in bot_push.CALLBACK_TYPES:
            raise OnboardingError("invalid_callback_type", "unknown callback_type")
        events = callback.events
        if events is not None and (not events or set(events) - set(bot_push.available_events())):
            raise OnboardingError("invalid_events", "events must name bot-push event types")
        location_uri = self._store.storage_location
        store = bot_push.store_for(location_uri)
        if store is None:
            raise OnboardingError("unavailable")
        current = store.get_account(account.id)
        if current is None or current.revoked:
            raise OnboardingError("not_found")
        if events is None and keep_events:
            events = current.push_events
        sealed = None
        if callback.auth:
            try:
                sealed = encrypt_callback_auth(account.id, callback.auth, callback_url=url)
            except RuntimeError:
                raise OnboardingError("unavailable", "callback_auth cannot be stored") from None
        updated = store.set_callback(
            account.id,
            webhook_url=url,
            callback_type=callback_type,
            callback_auth=sealed,
            push_events=events,
            also=also,
        )
        if not updated:
            raise OnboardingError("not_found")
        auth_stored = bool(
            sealed
            or (
                current.webhook_url == url
                and current.callback_type == callback_type
                and decrypt_callback_auth(account.id, current.callback_auth, callback_url=url)
            )
        )
        view: dict[str, Any] = {
            "callback_changed": (current.webhook_url or "") != url
            or (current.callback_type or bot_push.OMNIGENT_SIGNED) != callback_type,
            "callback_type": callback_type,
            "events": list(events) if events is not None else list(bot_push.EVENT_TYPES),
            "callback_auth_stored": auth_stored,
        }
        if callback_type == bot_push.GROKBOT_ROUTINE and not auth_stored:
            view["callback_auth_hint"] = (
                "Deliveries will fail until the account owner stores a Bearer token "
                "via PATCH /v1/agent-accounts/{id}/callback-auth with callback_url."
            )
        if callback_type == bot_push.OMNIGENT_SIGNED:
            version = store.issue_push_secret(account.id)
            if version is not None:
                try:
                    view["signing_secret"] = derive_push_secret(account.id, version)
                except RuntimeError:
                    raise OnboardingError("unavailable") from None
                view["signing_secret_version"] = version
                view["signing_secret_notice"] = "Shown once. Rotate with bot_push_rotate_secret."
            else:
                view["signing_secret_version"] = current.push_secret_version
        return view

    def review(
        self,
        caller: Caller,
        *,
        account_ref: str,
        project_id: str,
        verdict: str,
        findings: list[str],
        reviewer: str | None,
        fallback_for_claude: bool,
        now_us: int | None = None,
    ) -> dict[str, Any]:
        """Record PASS, REWORK, or ACCESS_FAILED. The third REWORK blocks."""
        account = self._require_account(account_ref, include_revoked=False)
        self._require_orchestrator(caller, account, project_id)
        if contains_secret(findings) or (reviewer is not None and contains_secret(reviewer)):
            raise OnboardingError("secret_detected")
        record = self._require_record(account.id, project_id)
        guide = self._guide(project_id)
        now = self._now(now_us)
        if verdict == "ACCESS_FAILED":
            return self._access_failed(caller, account, record, guide, now)
        if verdict == "PASS":
            return self._pass_review(
                caller, account, record, guide, now, reviewer, fallback_for_claude
            )
        if verdict != "REWORK":
            raise OnboardingError("invalid_status")
        if record.status != "submitted":
            raise OnboardingError("invalid_status")
        stored = [{"code": "rework", "message": text[:500]} for text in findings]
        record.findings = stored
        record.rework_count += 1
        record.updated_at = now
        if record.rework_count >= _MAX_REWORK:
            record.status = "blocked"
            _add_notice(
                record.owner_notices,
                "blocked",
                "review reached the rework limit",
                now,
            )
        else:
            record.status = "rework"
        _add_notice(
            record.bot_notices, f"rework_{record.rework_count}", "review requested changes", now
        )
        saved = self._store.save(record)
        self._audit(
            caller,
            saved,
            "review",
            now,
            {
                "verdict": "REWORK",
                "rework_count": saved.rework_count,
                "finding_count": len(stored),
            },
        )
        self._announce("onboarding.rework", account, saved)
        return self._view(caller, account, saved, guide)

    def approve(
        self,
        caller: Caller,
        *,
        account_ref: str,
        project_id: str,
        now_us: int | None = None,
        push_test: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Move ``awaiting_owner`` to ``active``. Agent tokens are forbidden.

        A provisioned account becomes ``active`` only with a delivered
        *push_test*; otherwise it goes to ``rework`` with a finding.
        """
        account = self._require_account(account_ref, include_revoked=False)
        record = self._require_record(account.id, project_id)
        guide = self._guide(project_id)
        now = self._now(now_us)
        if caller.kind == "agent_account" or not _is_owner(caller, account):
            self._audit(caller, record, "approve_forbidden", now, {"code": "forbidden"})
            raise OnboardingError("forbidden")
        if record.status == "active":
            view = self._view(caller, account, record, guide)
            view["idempotent"] = True
            return view
        if record.status != "awaiting_owner":
            raise OnboardingError("invalid_status")
        if self._provisioned(record):
            result = dict(push_test or {})
            self._audit_push_test(caller, account, record, result, now)
            if result.get("status") != "delivered":
                return self._hold_for_callback(caller, account, record, guide, now, result)
        record.status = "active"
        record.approved_by = caller.principal_id
        record.updated_at = now
        record.guide_hash = guide.guide_hash
        saved = self._store.save(record)
        self._audit(caller, saved, "approve", now, {})
        self._announce("onboarding.approved", account, saved)
        return self._view(caller, account, saved, guide)

    def needs_push_test(self, caller: Caller, *, account_ref: str, project_id: str) -> bool:
        """Whether this approval has to send ``bot_push.test`` before it may succeed."""
        account = self._require_account(account_ref, include_revoked=False)
        record = self._require_record(account.id, project_id)
        return (
            _is_owner(caller, account)
            and record.status == "awaiting_owner"
            and self._provisioned(record)
        )

    def _provisioned(self, record: OnboardingRecord) -> bool:
        """Whether ``project_provision`` created this account."""
        return self._store.latest_audit(record.id, {PROVISIONED}) is not None

    def _has_card_events(self, record: OnboardingRecord) -> bool:
        """Whether the account was provisioned, for this project or another one.

        The event list belongs to the account, so its card counts in every project.
        """
        return self._provisioned(record) or any(
            self._provisioned(other)
            for other in self._store.list_for_account(record.account_id)
            if other.id != record.id
        )

    def _audit_push_test(
        self,
        caller: Caller,
        account: AccountRef,
        record: OnboardingRecord,
        result: Mapping[str, Any],
        now: int,
    ) -> None:
        self._audit(
            caller,
            record,
            CALLBACK_TEST,
            now,
            {
                **audit_identity(account),
                **{
                    key: result.get(key)
                    for key in ("status", "reason", "http_code", "error_code", "event_id")
                    if result.get(key) is not None
                },
            },
        )

    def _hold_for_callback(
        self,
        caller: Caller,
        account: AccountRef,
        record: OnboardingRecord,
        guide: OnboardingGuide,
        now: int,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Refuse activation because the callback did not take ``bot_push.test``."""
        cause = result.get("reason") or result.get("error_code") or "not_sent"
        record.status = "rework"
        record.findings = [
            {
                "code": CALLBACK_TEST,
                "message": f"bot_push.test was not delivered: {cause}. Register a working "
                "callback; the approval can then be repeated.",
            }
        ]
        record.updated_at = now
        saved = self._store.save(record)
        self._audit(
            caller,
            saved,
            "approve_held",
            now,
            {**audit_identity(account), "code": CALLBACK_TEST},
        )
        self._announce("onboarding.rework", account, saved)
        return self._view(caller, account, saved, guide)

    def suspend(
        self,
        caller: Caller,
        *,
        account_ref: str,
        project_id: str,
        reason: str,
        now_us: int | None = None,
    ) -> dict[str, Any]:
        """Block the bot's write tools and leave an owner notice."""
        account = self._require_account(account_ref, include_revoked=False)
        self._require_orchestrator(caller, account, project_id)
        if contains_secret(reason):
            raise OnboardingError("secret_detected")
        record = self._require_record(account.id, project_id)
        guide = self._guide(project_id)
        now = self._now(now_us)
        if record.status == "suspended":
            view = self._view(caller, account, record, guide)
            view["idempotent"] = True
            return view
        record.status = "suspended"
        record.updated_at = now
        _add_notice(record.owner_notices, "suspended", reason[:200] or "suspended", now)
        saved = self._store.save(record)
        self._audit(caller, saved, "suspend", now, {"code": "suspended"})
        return self._view(caller, account, saved, guide)

    def reset(
        self,
        caller: Caller,
        *,
        account_ref: str,
        project_id: str,
        now_us: int | None = None,
    ) -> dict[str, Any]:
        """Return the row to ``invited`` and archive the previous answers."""
        account = self._require_account(account_ref, include_revoked=False)
        self._require_orchestrator(caller, account, project_id)
        record = self._require_record(account.id, project_id)
        guide = self._guide(project_id)
        now = self._now(now_us)
        record.archive.append(
            {
                "generation": record.generation,
                "status": record.status,
                "answers_hash": record.answers_hash,
                "at": now,
            }
        )
        record.generation += 1
        record.status = "invited"
        record.answers = None
        record.answers_hash = None
        record.findings = []
        record.rework_count = 0
        record.submitted_at = None
        record.approved_by = None
        record.opened_at = now
        record.updated_at = now
        record.guide_hash = guide.guide_hash
        record.guide_version = guide.version
        saved = self._store.save(record)
        self._audit(caller, saved, "reset", now, {"generation": saved.generation})
        return self._view(caller, account, saved, guide)

    def import_existing(
        self,
        caller: Caller,
        *,
        account_ref: str,
        project_id: str,
        now_us: int | None = None,
    ) -> dict[str, Any]:
        """Mark an existing bot ``refresh_required`` so it confirms the delta."""
        account = self._require_account(account_ref, include_revoked=False)
        self._require_orchestrator(caller, account, project_id)
        if account.project_ids is None or project_id not in account.project_ids:
            raise OnboardingError("not_found")
        guide = self._guide(project_id)
        now = self._now(now_us)
        existing = self._store.get(account.id, project_id)
        if existing is not None:
            view = self._view(caller, account, existing, guide)
            view["idempotent"] = True
            return view
        record = OnboardingRecord(
            id=uuid.uuid4().hex,
            account_id=account.id,
            project_id=project_id,
            status="refresh_required",
            guide_version=guide.version,
            guide_hash=guide.guide_hash,
            answers=None,
            answers_hash=None,
            rework_count=0,
            findings=[],
            owner_notices=[],
            bot_notices=[],
            review={"imported": True},
            archive=[],
            generation=1,
            previous_id=None,
            opened_at=now,
            updated_at=now,
            submitted_at=None,
            approved_by=None,
            host_check=None,
        )
        _add_notice(record.bot_notices, "delta", "confirm the guide delta", now)
        saved = self._store.save(record)
        self._audit(caller, saved, "import", now, {})
        view = self._view(caller, account, saved, guide)
        exception = guide.merge_exceptions.get(account.handle)
        if exception is not None:
            view["merge_exception"] = exception
        return view

    def _reject_secret(
        self,
        caller: Caller,
        account: AccountRef,
        record: OnboardingRecord,
        guide: OnboardingGuide,
        now: int,
    ) -> None:
        if record.status not in {"suspended", "blocked", "active"}:
            record.status = "rejected_auto"
            record.answers = None
            record.answers_hash = None
        record.updated_at = now
        _add_notice(
            record.owner_notices,
            "secret_detected",
            "secret detected in submitted answers; rotation recommended",
            now,
        )
        saved = self._store.save(record)
        self._audit(caller, saved, "secret_rejected", now, {"code": "secret_detected"})
        _logger.info(
            "onboarding action=secret_rejected account=%s project=%s",
            saved.account_id,
            saved.project_id,
        )
        del account, guide
        raise OnboardingError("secret_detected")

    def _pass_review(
        self,
        caller: Caller,
        account: AccountRef,
        record: OnboardingRecord,
        guide: OnboardingGuide,
        now: int,
        reviewer: str | None,
        fallback_for_claude: bool,
    ) -> dict[str, Any]:
        if record.status == "awaiting_owner":
            view = self._view(caller, account, record, guide)
            view["idempotent"] = True
            return view
        if record.status != "submitted":
            raise OnboardingError("invalid_status")
        record.status = "awaiting_owner"
        record.updated_at = now
        follow_up = "opus_rereview" if fallback_for_claude else None
        record.review = {
            "verdict": "PASS",
            "reviewer": reviewer or "",
            "fallback_for_claude": fallback_for_claude,
            "follow_up": follow_up or "",
        }
        saved = self._store.save(record)
        self._audit(
            caller,
            saved,
            "review",
            now,
            {
                "verdict": "PASS",
                "fallback_for_claude": fallback_for_claude,
                "follow_up": follow_up or "",
            },
        )
        return self._view(caller, account, saved, guide)

    def _access_failed(
        self,
        caller: Caller,
        account: AccountRef,
        record: OnboardingRecord,
        guide: OnboardingGuide,
        now: int,
    ) -> dict[str, Any]:
        if record.status == "access_failed":
            view = self._view(caller, account, record, guide)
            view["idempotent"] = True
            return view
        record.status = "access_failed"
        record.updated_at = now
        _add_notice(record.owner_notices, "access_failed", "owner must rotate the token", now)
        saved = self._store.save(record)
        self._audit(caller, saved, "access_failed", now, {"code": "access_failed"})
        return self._view(caller, account, saved, guide)

    def _refresh(
        self,
        record: OnboardingRecord,
        account: AccountRef,
        guide: OnboardingGuide,
        now: int,
    ) -> bool:
        changed = False
        host = self._host_probe(account.owner_id)
        if host != record.host_check:
            record.host_check = host
            changed = True
        scope_ok = _exact_scope(account, record.project_id)
        if not scope_ok:
            before = len(record.owner_notices)
            _add_notice(
                record.owner_notices,
                "scope_mismatch",
                "account project scope is not exactly this project",
                now,
            )
            changed = changed or len(record.owner_notices) != before
        elif record.status == "invited" and host != "offline":
            record.status = "access_ok"
            changed = True
        if record.status == "active" and record.guide_hash != guide.guide_hash:
            record.status = "refresh_required"
            record.guide_hash = guide.guide_hash
            record.guide_version = guide.version
            _add_notice(record.bot_notices, "delta", "confirm the guide delta", now)
            _add_notice(record.owner_notices, "guide_changed", "guide hash changed", now)
            changed = True
        before_bot = len(record.bot_notices)
        before_owner = len(record.owner_notices)
        before_status = record.status
        _advance_clock(record, guide, now)
        if (
            record.status != before_status
            or len(record.bot_notices) != before_bot
            or len(record.owner_notices) != before_owner
        ):
            changed = True
        if changed:
            record.updated_at = now
        return changed

    def _absent(
        self,
        caller: Caller,
        account: AccountRef,
        project_id: str,
        guide: OnboardingGuide,
        now: int,
    ) -> dict[str, Any]:
        del now, guide
        payload = {
            "status": "absent",
            "account": account.handle,
            "project_id": project_id,
            "checks": _checks(account, project_id, self._host_probe(account.owner_id)),
            "token_prefix_ok": True,
        }
        if _can_see_owner(caller, account):
            payload["owner_notices"] = []
        return payload

    def _view(
        self,
        caller: Caller,
        account: AccountRef,
        record: OnboardingRecord,
        guide: OnboardingGuide,
    ) -> dict[str, Any]:
        host = record.host_check or self._host_probe(account.owner_id)
        payload: dict[str, Any] = {
            "status": record.status,
            "account": account.handle,
            "project_id": record.project_id,
            "guide_version": record.guide_version,
            "guide_hash": record.guide_hash,
            "rework_count": record.rework_count,
            "findings": record.findings,
            "bot_notices": record.bot_notices,
            "checks": _checks(account, record.project_id, host),
            "token_prefix_ok": True,
            "answers_stored": record.answers_hash is not None,
            "generation": record.generation,
            "previous_id": record.previous_id,
            "host": host,
        }
        if record.status == "refresh_required":
            payload["delta"] = True
        if record.status == "awaiting_owner":
            payload["review_passed"] = True
        exception = guide.merge_exceptions.get(account.handle)
        if exception is not None:
            payload["merge_exception"] = exception
        if _can_see_owner(caller, account):
            payload["owner_notices"] = record.owner_notices
            payload["approved_by"] = record.approved_by
            payload["audit"] = [
                {
                    "action": entry.action,
                    "at": entry.at,
                    "actor_kind": entry.actor_kind,
                    "status_after": entry.status_after,
                    "detail": entry.detail,
                }
                for entry in self._store.audits(record.id)
            ]
            payload["archive"] = [
                {
                    "generation": item.get("generation"),
                    "status": item.get("status"),
                    "answers_hash": item.get("answers_hash"),
                }
                for item in record.archive
            ]
        return payload

    def _guide(self, project_id: str) -> OnboardingGuide:
        return load_guide(project_id, guides_dir=self._guides_dir)

    def _now(self, now_us: int | None) -> int:
        if now_us is None:
            return now_epoch_us()
        if not clock_allowed():
            raise OnboardingError("forbidden")
        return now_us

    def _require_record(self, account_id: str, project_id: str) -> OnboardingRecord:
        record = self._store.get(account_id, project_id)
        if record is None:
            raise OnboardingError("not_found")
        return record

    def _require_account(self, ref: str, *, include_revoked: bool) -> AccountRef:
        account = self._store.account_by_ref(ref, include_revoked=include_revoked)
        if account is None or account.revoked:
            raise OnboardingError("not_found")
        return account

    def _require_subject(self, caller: Caller) -> AccountRef:
        if caller.kind != "agent_account":
            raise OnboardingError("forbidden")
        account = self._store.account_by_principal(caller.principal_id)
        if account is None:
            raise OnboardingError("not_found")
        return account

    def _target_account(self, caller: Caller, account_ref: str | None) -> AccountRef:
        if account_ref:
            return self._require_account(account_ref, include_revoked=False)
        return self._require_subject(caller)

    def _require_can_read(self, caller: Caller, account: AccountRef, project_id: str) -> None:
        if caller.kind == "agent_account" and caller.principal_id == account.principal_id:
            if account.project_ids is not None and project_id not in account.project_ids:
                raise OnboardingError("not_found")
            return
        record = self._store.get(account.id, project_id)
        if record is not None and self._delegated(caller, account, record):
            return
        self._require_orchestrator(caller, account, project_id)

    def _delegated(self, caller: Caller, account: AccountRef, record: OnboardingRecord) -> bool:
        """Whether *caller* holds the owner's live delegation for this account.

        Owner, scope and suspension are checked on every call, so a moved account
        or a narrowed or suspended orchestrator loses the right at once.
        """
        agent = self._same_owner_agent(caller, account, record.project_id)
        if agent is None or not _in_account_scope(account, record.project_id):
            return False
        if not scope_covers(agent, account):
            return False
        own = self._store.get(agent.id, record.project_id)
        if own is not None and own.status in _DELEGATE_BLOCKED:
            return False
        entry = self._store.latest_audit(record.id, {DELEGATED, DELEGATION_REVOKED})
        return (
            entry is not None
            and entry.action == DELEGATED
            and entry.detail.get("orchestrator_id") == agent.id
        )

    def _same_owner_agent(
        self, caller: Caller, account: AccountRef, project_id: str
    ) -> AccountRef | None:
        """The calling agent account, if it has the account's owner and reaches the project."""
        if caller.kind != "agent_account":
            return None
        agent = self._store.account_by_principal(caller.principal_id)
        if agent is None or agent.owner_id != account.owner_id:
            return None
        return agent if _in_account_scope(agent, project_id) else None

    def _require_project_visible(self, caller: Caller, project_id: str) -> None:
        if caller.kind == "agent_account":
            account = self._store.account_by_principal(caller.principal_id)
            if account is None or account.project_ids is None:
                raise OnboardingError("not_found")
            if project_id in account.project_ids:
                return
            raise OnboardingError("not_found")
        if caller.is_admin or self._store.project_owned(caller.principal_id, project_id):
            return
        raise OnboardingError("not_found")

    def _require_orchestrator(self, caller: Caller, account: AccountRef, project_id: str) -> None:
        if _is_owner(caller, account):
            return
        if caller.kind != "agent_account":
            raise OnboardingError("not_found")
        agent = self._store.account_by_principal(caller.principal_id)
        if agent is None or agent.id == account.id:
            raise OnboardingError("not_found")
        if agent.project_ids is None or project_id not in agent.project_ids:
            raise OnboardingError("not_found")
        handles = set(self._guide(project_id).orchestrator_handles) | extra_orchestrator_handles()
        if agent.handle not in handles:
            raise OnboardingError("forbidden")

    def _record_for_caller(self, caller: Caller, project_id: str) -> OnboardingRecord | None:
        if caller.kind != "agent_account":
            return None
        account = self._store.account_by_principal(caller.principal_id)
        if account is None:
            return None
        return self._store.get(account.id, project_id)

    def _predecessor_id(self, predecessor: str | None, project_id: str) -> str | None:
        if not predecessor:
            return None
        previous = self._store.account_by_ref(predecessor, include_revoked=True)
        if previous is None:
            return None
        row = self._store.get(previous.id, project_id)
        return row.id if row is not None else None

    def _announce(self, event_type: str, account: AccountRef, record: OnboardingRecord) -> None:
        """Offer a decided onboarding step as an event; ids and counts, no findings."""
        from omnigent.server import bot_push

        try:
            location_uri = self._store.storage_location
            bot_push.publish(
                event_type=event_type,
                project_id=record.project_id,
                session_id=None,
                data={
                    "account_id": account.id,
                    "handle": account.handle,
                    "status": record.status,
                    "rework_count": record.rework_count,
                },
                dedupe_key=f"onboarding:{record.id}:{record.generation}:{record.updated_at}",
                message=record.status,
                location=location_uri,
            )
        except Exception:  # the decision is stored; the event is extra
            _logger.exception("Onboarding event for %s failed", account.id)

    def _audit(
        self,
        caller: Caller,
        record: OnboardingRecord,
        action: str,
        now: int,
        detail: dict[str, object],
        supersedes: frozenset[str] = frozenset(),
    ) -> None:
        self._store.add_audit(
            record,
            at=now,
            actor_kind=caller.kind,
            actor_id=caller.principal_id,
            action=action,
            detail=detail,
            supersedes=supersedes,
        )


def _draft_answers(record: OnboardingRecord) -> dict[str, str]:
    """Answers the project card filled in, until the bot submits its own."""
    return dict(record.answers or {}) if record.answers_hash is None else {}


def clock_allowed() -> bool:
    """Whether callers may pass ``now_us`` to move the onboarding clock."""
    return os.environ.get(_CLOCK_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def extra_orchestrator_handles() -> set[str]:
    """Handles from the environment that may review, in addition to the guide."""
    raw = os.environ.get(_HANDLES_ENV, "")
    return {part.strip() for part in raw.split(",") if part.strip()}


def onboarding_enabled(request: Any) -> bool:
    """Whether this process enabled the agent_onboarding feature."""
    flags = getattr(getattr(request, "app", None), "state", None)
    feature_flags = getattr(flags, "feature_flags", None)
    enabled = getattr(feature_flags, "enabled", None)
    if enabled is None:
        return False
    return bool(enabled(Feature.AGENT_ONBOARDING))


def onboarding_tool_definitions() -> list[dict[str, Any]]:
    """Tool descriptors added to ``tools/list`` when onboarding is enabled."""
    confirm = {
        "type": "boolean",
        "description": "true performs the change; false (default) only previews it.",
    }
    account = {"type": "string", "description": "Agent account handle or id."}
    project = {"type": "string", "description": "Project id in the account scope."}
    now = {
        "type": "integer",
        "description": "Epoch microseconds. Accepted only on a test server.",
    }
    return [
        _tool(
            "onboarding_get_guide",
            "Read the onboarding guide for a project in the caller scope. "
            "Includes version and guide_hash. Other projects are not_found.",
            {"project_id": project},
            ["project_id"],
        ),
        _tool(
            "onboarding_status",
            "Read onboarding status, access checks, findings, and owner notices. "
            "Owner notices are omitted for the bot. Nothing is posted to chat.",
            {"account": account, "project_id": project, "now_us": now},
            ["project_id"],
        ),
        _tool(
            "onboarding_start",
            "Open onboarding for an account and project; repeating it is safe. Orchestrator or "
            "owner only. Dry-run unless confirm is true.",
            {
                "account": account,
                "project_id": project,
                "predecessor_account": {"type": "string"},
                "now_us": now,
                "confirm": confirm,
            },
            ["account", "project_id"],
        ),
        _tool(
            "onboarding_submit_answers",
            "Submit the caller's own questionnaire answers; a secret in them is rejected. "
            "Optional callback_url (https) receives bot pushes; the first one returns the "
            "signing secret once. Dry-run unless confirm is true.",
            {
                "project_id": project,
                "guide_hash": {"type": "string"},
                "answers": {"type": "object", "additionalProperties": {"type": "string"}},
                "callback_url": {
                    "type": "string",
                    "description": "https URL for bot pushes; also accepted as an answer.",
                },
                "callback_type": {
                    "type": "string",
                    "enum": ["omnigent_signed", "grokbot_routine"],
                    "description": "Default omnigent_signed (HMAC v1 signature).",
                },
                "events": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Event subscriptions; omitted means all events.",
                },
                "now_us": now,
                "confirm": confirm,
            },
            ["project_id", "guide_hash", "answers"],
        ),
        _tool(
            "onboarding_review",
            "Orchestrator verdict PASS, REWORK, or ACCESS_FAILED. "
            "The third REWORK sets blocked. Dry-run unless confirm is true.",
            {
                "account": account,
                "project_id": project,
                "verdict": {"type": "string", "enum": ["PASS", "REWORK", "ACCESS_FAILED"]},
                "findings": {"type": "array", "items": {"type": "string"}},
                "reviewer": {"type": "string"},
                "fallback_for_claude": {"type": "boolean"},
                "now_us": now,
                "confirm": confirm,
            },
            ["account", "project_id", "verdict"],
        ),
        _tool(
            "onboarding_approve",
            "Owner approval from awaiting_owner to active. An agent token is forbidden. "
            "Dry-run unless confirm is true.",
            {"account": account, "project_id": project, "now_us": now, "confirm": confirm},
            ["account", "project_id"],
        ),
        _tool(
            "onboarding_suspend",
            "Set suspended and tell the owner through onboarding_status. "
            "Write tools then return suspended. Dry-run unless confirm is true.",
            {
                "account": account,
                "project_id": project,
                "reason": {"type": "string"},
                "now_us": now,
                "confirm": confirm,
            },
            ["account", "project_id", "reason"],
        ),
        _tool(
            "onboarding_reset",
            "Archive the current answers and return to invited. Dry-run unless confirm is true.",
            {"account": account, "project_id": project, "now_us": now, "confirm": confirm},
            ["account", "project_id"],
        ),
        _tool(
            "onboarding_import",
            "Create a refresh_required row for a bot that has no onboarding record. "
            "Dry-run unless confirm is true.",
            {
                "account": account,
                "project_id": project,
                "existing": {"type": "boolean"},
                "now_us": now,
                "confirm": confirm,
            },
            ["account", "project_id"],
        ),
    ]


def _in_account_scope(account: AccountRef, project_id: str) -> bool:
    if account.project_ids is None:
        return True
    return project_id in account.project_ids


def scope_covers(agent: AccountRef, account: AccountRef) -> bool:
    """Whether *agent* reaches every project that *account* reaches.

    A callback gets the events of all of the account's projects, so setting it
    needs access to each of them.
    """
    if agent.project_ids is None:
        return True
    return account.project_ids is not None and set(account.project_ids) <= set(agent.project_ids)


def audit_identity(account: AccountRef) -> dict[str, object]:
    """The bot and its owner, on every provisioning audit row."""
    return {"principal_id": account.principal_id, "owner_id": account.owner_id}


def _only_account_project(account: AccountRef) -> frozenset[str] | None:
    ids = account.project_ids
    if ids is not None and len(set(ids)) == 1:
        return frozenset(ids)
    return None


def _resolve_gate_projects(
    account: AccountRef, name: str, args: Mapping[str, Any]
) -> frozenset[str] | None:
    """Return the projects a write lands in, or ``None`` to keep every row.

    A ``session_id`` write follows that session's root project and ignores
    ``project_id``, except a ``manage_session`` update that moves the session
    into a named project. A sub-agent create adds its parent's root project to
    a named ``project_id``. An unresolved or foreign target keeps every row.
    """
    if args.get("session_id") is not None:
        moved_to = None
        if name in {"manage_session", "manage_session_write"} and args.get("action") == "update":
            moved_to = _text(args.get("project_id"))
            if moved_to is not None and not _in_account_scope(account, moved_to):
                return None
        root = _session_root_project_id(args.get("session_id"))
        if root is not None and _in_account_scope(account, root):
            return frozenset({root} if moved_to is None else {root, moved_to})
        return _only_account_project(account)
    targets: set[str] = set()
    if args.get("parent_session_id") is not None:
        root = _session_root_project_id(args.get("parent_session_id"))
        if root is None or not _in_account_scope(account, root):
            return None
        targets.add(root)
    named = _text(args.get("project_id"))
    if named is not None:
        if not _in_account_scope(account, named):
            return None
        targets.add(named)
    if targets:
        return frozenset(targets)
    return _only_account_project(account)


def _gate_conversation_store() -> ConversationStore | None:
    from omnigent.server.agent_project_scope import current_project_scope

    scope = current_project_scope()
    if scope is not None and scope.conversation_store is not None:
        return scope.conversation_store
    try:
        from omnigent.runtime import get_conversation_store

        return get_conversation_store()
    except RuntimeError:
        return None


def session_and_root_project(session_id: object) -> tuple[str | None, str | None]:
    """Return the stored id of *session_id* and its root session's project.

    The project is read as ``session_in_scope`` reads it.
    """
    from omnigent.server.agent_project_scope import _root_conversation

    session_text = _text(session_id)
    if session_text is None:
        return None, None
    store = _gate_conversation_store()
    if store is None:
        return None, None
    try:
        conversation = store.get_conversation(session_text)
        root = None if conversation is None else _root_conversation(store, conversation)
    except Exception:  # noqa: BLE001 — a lookup failure stays fail-closed
        _logger.info("could not read the project of a session")
        return None, None
    project_id = getattr(root, "project_id", None)
    return getattr(conversation, "id", None), project_id or None


def _session_root_project_id(session_id: object) -> str | None:
    return session_and_root_project(session_id)[1]


def reject_blocked_write(
    request: Any,
    auth_provider: Any,
    name: str,
    args: Mapping[str, Any],
) -> None:
    """Refuse a write while the target project's onboarding row is not active.

    The target is the root project of ``session_id``; else ``project_id``
    plus the root project of ``parent_session_id``; else the account's only
    project. Several projects and no target keep every row. Chat and
    onboarding tools are not gated. No row means not gated.
    """
    from omnigent.server.mcp_endpoint import ToolFailure

    if not onboarding_enabled(request):
        return
    if name.startswith(("onboarding_", "chat_")):
        return
    user_id = _caller_principal(request, auth_provider)
    if user_id is None or principal_kind(user_id) != "agent_account":
        return
    store = _store_for_request(request)
    if store is None:
        return
    account = store.account_by_principal(user_id)
    if account is None:
        return
    rows = store.list_for_account(account.id)
    if not rows:
        return
    targets = _resolve_gate_projects(account, name, args)
    relevant = rows
    if targets is not None:
        relevant = tuple(row for row in rows if row.project_id in targets)
        if not relevant:
            return
    if name == "create_session" and not _text(args.get("host_id")):
        if any(row.host_check == "offline" for row in relevant):
            raise ToolFailure("host offline", code="host_offline")
    if not _write_attempt(name, args):
        return
    if any(row.status == "suspended" for row in relevant):
        raise ToolFailure("suspended", code="suspended")
    if any(row.status != "active" for row in relevant):
        raise ToolFailure("onboarding_required", code="onboarding_required")


async def call_onboarding_tool(
    request: Any,
    auth_provider: Any,
    name: str,
    args: dict[str, Any],
) -> Any:
    """Run one onboarding tool, or :data:`NOT_ONBOARDING` when ``name`` is not one."""
    from omnigent.server.mcp_endpoint import ToolFailure, _preview

    if name not in TOOL_NAMES | PROVISIONING_TOOL_NAMES:
        return NOT_ONBOARDING
    if not onboarding_enabled(request):
        raise ToolFailure("not_found", code="not_found")
    if name in PROVISIONING_TOOL_NAMES:
        from omnigent.server.project_provisioning import call_provisioning_tool

        return await call_provisioning_tool(request, auth_provider, name, args)
    if name in WRITE_TOOLS and args.get("confirm") is not True:
        body = {
            key: value
            for key, value in args.items()
            if key not in {"answers", "findings", "reason", "confirm"}
        }
        return _preview("ONBOARDING", f"/mcp/{name}", body)
    push_test: dict[str, Any] | None = None
    try:
        if name == "onboarding_approve" and _service(request).needs_push_test(
            _caller(request, auth_provider),
            account_ref=_required_str(args, "account"),
            project_id=_required_str(args, "project_id"),
        ):
            push_test = await _send_activation_ping(request, args)
        result = _dispatch(request, auth_provider, name, args, push_test=push_test)
    except OnboardingError as exc:
        _logger.info("onboarding tool=%s code=%s", name, exc.code)
        raise ToolFailure(str(exc), code=exc.code) from None
    if push_test is not None:
        result["push_test"] = push_test
    elif name == "onboarding_approve" and result.get("status") == "active":
        if not result.get("idempotent"):
            result["push_test"] = await _send_activation_ping(request, args)
    return result


async def _send_activation_ping(request: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """Send one signed ``bot_push.test`` to the approved bot only (ADR-0012)."""
    store = _store_for_request(request)
    account_ref = _text(args.get("account"))
    if store is None or account_ref is None:
        return {"status": "skipped", "reason": "no_account"}
    account = store.account_by_ref(account_ref, include_revoked=False)
    if account is None:
        return {"status": "skipped", "reason": "no_account"}
    location_uri = store.storage_location
    return await send_ping(account.id, location_uri)


async def send_ping(account_id: str, location: str) -> dict[str, Any]:
    """Send ``bot_push.test``; an unexpected error is a failed ping, not a failed call."""
    from omnigent.server import bot_push

    try:
        return await bot_push.send_test_ping(account_id, location=location)
    except Exception:
        _logger.exception("bot_push test ping failed for account %s", account_id)
        return {"status": "failed", "reason": "internal_error"}


def read_onboarding_resource(request: Any, auth_provider: Any, uri: str) -> dict[str, Any]:
    """Read ``omnigent://onboarding/<project_id>`` as the guide JSON."""
    prefix = "omnigent://onboarding/"
    if not uri.startswith(prefix) or uri == prefix:
        raise OnboardingError("not_found")
    project_id = uri[len(prefix) :]
    if any(char in project_id for char in " /?#\\"):
        raise OnboardingError("not_found")
    payload = _service(request).get_guide(_caller(request, auth_provider), project_id)
    text = json.dumps(payload, sort_keys=True)
    return {
        "contents": [
            {"uri": uri, "mimeType": "application/json", "text": text},
        ]
    }


def list_onboarding_resources() -> list[dict[str, str]]:
    """The single guide resource template advertised by ``resources/list``."""
    return [
        {
            "uri": "omnigent://onboarding/guide",
            "name": "agent-onboarding-guide",
            "mimeType": "application/json",
            "description": "Read omnigent://onboarding/<project_id> for one project in scope.",
        }
    ]


def _dispatch(
    request: Any,
    auth_provider: Any,
    name: str,
    args: dict[str, Any],
    *,
    push_test: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from omnigent.server.mcp_endpoint import read_only_requested

    service = _service(request)
    caller = _caller(request, auth_provider)
    project_id = _required_str(args, "project_id")
    now_us = _optional_int(args.get("now_us"))
    if name == "onboarding_get_guide":
        return service.get_guide(caller, project_id)
    if name == "onboarding_status":
        return service.status(
            caller,
            account_ref=_optional_str(args.get("account")),
            project_id=project_id,
            now_us=now_us,
            persist_refresh=not read_only_requested(request),
        )
    if name == "onboarding_start":
        return service.start(
            caller,
            account_ref=_required_str(args, "account"),
            project_id=project_id,
            predecessor=_optional_str(args.get("predecessor_account")),
            now_us=now_us,
        )
    if name == "onboarding_submit_answers":
        return service.submit(
            caller,
            project_id=project_id,
            guide_hash=_required_str(args, "guide_hash"),
            answers=_string_map(args.get("answers")),
            callback=_callback_args(args),
            now_us=now_us,
        )
    if name == "onboarding_review":
        return service.review(
            caller,
            account_ref=_required_str(args, "account"),
            project_id=project_id,
            verdict=_required_str(args, "verdict"),
            findings=_string_list(args.get("findings")),
            reviewer=_optional_str(args.get("reviewer")),
            fallback_for_claude=bool(args.get("fallback_for_claude") is True),
            now_us=now_us,
        )
    if name == "onboarding_approve":
        return service.approve(
            caller,
            account_ref=_required_str(args, "account"),
            project_id=project_id,
            now_us=now_us,
            push_test=push_test,
        )
    if name == "onboarding_suspend":
        return service.suspend(
            caller,
            account_ref=_required_str(args, "account"),
            project_id=project_id,
            reason=_required_str(args, "reason"),
            now_us=now_us,
        )
    if name == "onboarding_reset":
        return service.reset(
            caller,
            account_ref=_required_str(args, "account"),
            project_id=project_id,
            now_us=now_us,
        )
    if name == "onboarding_import":
        return service.import_existing(
            caller,
            account_ref=_required_str(args, "account"),
            project_id=project_id,
            now_us=now_us,
        )
    raise OnboardingError("not_found")


def _service(request: Any) -> OnboardingService:
    store = _store_for_request(request)
    if store is None:
        raise OnboardingError("not_found")

    def probe(owner_id: str) -> str:
        host_store = getattr(request.app.state, "host_store", None)
        if host_store is None:
            return "unknown"
        try:
            from omnigent.stores.host_store import host_is_live

            hosts = host_store.list_hosts(owner_id)
        except Exception:  # noqa: BLE001 — a probe failure is offline, not a crash
            _logger.info("onboarding host probe failed")
            return "offline"
        if any(host_is_live(host) for host in hosts):
            return "online"
        return "offline"

    location_uri = store.storage_location
    return OnboardingService(location_uri, host_probe=probe)


def _store_for_request(request: Any) -> OnboardingStore | None:
    chat = getattr(getattr(request.app, "state", None), "team_chat_store", None)
    location = getattr(chat, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    return OnboardingStore(location)


def _caller(request: Any, auth_provider: Any) -> Caller:
    from omnigent.server.routes._auth_helpers import require_user

    principal = require_user(request, auth_provider)
    if not isinstance(principal, str) or not principal:
        raise OnboardingError("forbidden")
    kind = principal_kind(principal)
    is_admin = False
    if kind == "user":
        permission_store = getattr(request.app.state, "permission_store", None)
        checker = getattr(permission_store, "is_admin", None)
        if checker is not None:
            try:
                is_admin = bool(checker(principal))
            except Exception:  # noqa: BLE001 — admin lookup must not widen access
                _logger.info("onboarding admin check failed")
                is_admin = False
    return Caller(principal_id=principal, kind=kind, is_admin=is_admin)


def _caller_principal(request: Any, auth_provider: Any) -> str | None:
    from omnigent.server.routes._auth_helpers import require_user

    provider = auth_provider
    if provider is None:
        provider = getattr(getattr(request.app, "state", None), "mcp_registry_auth", None)
    try:
        principal = require_user(request, provider)
    except Exception:  # noqa: BLE001 — an auth failure is an anonymous caller
        return None
    return principal if isinstance(principal, str) else None


def _exact_scope(account: AccountRef, project_id: str) -> bool:
    if account.project_ids is None:
        return False
    return set(account.project_ids) == {project_id}


def _is_owner(caller: Caller, account: AccountRef) -> bool:
    return caller.kind == "user" and (caller.is_admin or caller.principal_id == account.owner_id)


def _can_see_owner(caller: Caller, account: AccountRef) -> bool:
    if _is_owner(caller, account):
        return True
    return caller.kind == "agent_account" and caller.principal_id != account.principal_id


def _checks(account: AccountRef, project_id: str, host: str) -> list[dict[str, str]]:
    scope = "ok" if _exact_scope(account, project_id) else "scope_mismatch"
    host_result = host if host in {"online", "offline", "unknown"} else "unknown"
    hint = ""
    if host_result == "offline":
        hint = "host is offline; do not create a session without host_id"
    return [
        {"name": "token", "result": "ok"},
        {"name": "scope", "result": scope},
        {"name": "host", "result": host_result, "hint": hint},
    ]


def _advance_clock(record: OnboardingRecord, guide: OnboardingGuide, now: int) -> None:
    if record.status in {"invited", "access_ok"} and record.submitted_at is None:
        age = now - record.opened_at
        if age >= guide.stall_us:
            record.status = "stalled"
            _add_notice(
                record.owner_notices, "stalled", "no answers before the stall threshold", now
            )
            _add_notice(record.bot_notices, "stalled", "onboarding stalled before submit", now)
        elif age >= guide.remind_2_us:
            _add_notice(record.bot_notices, "remind_48", "submit is still missing", now)
        elif age >= guide.remind_1_us:
            _add_notice(record.bot_notices, "remind_24", "submit is still missing", now)
    if record.status != "awaiting_owner":
        return
    last_digest = _notice_at(record.owner_notices, "owner_digest")
    anchor = last_digest if last_digest is not None else record.updated_at
    if now - anchor >= guide.owner_digest_us:
        record.owner_notices.append(
            {"code": "owner_digest", "message": "approval is still waiting", "at": now}
        )
    if now - record.updated_at >= guide.owner_wait_us:
        _add_notice(
            record.owner_notices,
            "owner_wait",
            "approval has waited past the owner threshold",
            now,
        )


def _add_notice(notices: list[dict[str, object]], code: str, message: str, now: int) -> None:
    if any(item.get("code") == code for item in notices):
        return
    notices.append({"code": code, "message": message, "at": now})


def _notice_at(notices: list[dict[str, object]], code: str) -> int | None:
    found = [item.get("at") for item in notices if item.get("code") == code]
    last = found[-1] if found else None
    return last if isinstance(last, int) else None


def _plausibility(
    guide: OnboardingGuide,
    questions: tuple[Any, ...],
    answers: Mapping[str, str],
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for question in questions:
        answer = answers.get(question.id, "")
        expected = None
        if question.matches == "integration_branch":
            expected = guide.integration_branch
        elif question.matches_const is not None:
            expected = question.matches_const
        if expected is not None and answer.strip() != expected:
            findings.append(
                {
                    "code": "plausibility",
                    "field": question.id,
                    "message": f"{question.id} does not match the guide",
                }
            )
    return findings


@dataclass(frozen=True)
class CallbackInput:
    """Bot-push callback settings from ``onboarding_submit_answers`` (ADR-0012)."""

    url: str | None = None
    callback_type: str | None = None
    auth: str | None = None
    events: tuple[str, ...] | None = None


def _callback_args(args: Mapping[str, Any]) -> CallbackInput | None:
    events = args.get("events")
    parsed = CallbackInput(
        url=_text(args.get("callback_url")),
        callback_type=_text(args.get("callback_type")),
        auth=None,
        events=tuple(_string_list(events)) if events is not None else None,
    )
    return None if parsed == CallbackInput() else parsed


def _merge_callback(
    callback: CallbackInput | None, answers: Mapping[str, str]
) -> CallbackInput | None:
    """Tool arguments win; ``callback_url``/``callback_type`` answers fill gaps."""
    given = callback or CallbackInput()
    url = given.url or _text(answers.get("callback_url"))
    if url is None:
        if given != CallbackInput():
            raise OnboardingError("invalid_webhook", "callback settings need callback_url")
        return None
    return CallbackInput(
        url=url,
        callback_type=given.callback_type or _text(answers.get("callback_type")),
        auth=given.auth,
        events=given.events,
    )


def _answers_hash(answers: Mapping[str, str]) -> str:
    encoded = json.dumps(dict(answers), sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _write_attempt(name: str, args: Mapping[str, Any]) -> bool:
    if name in CORE_WRITE_TOOLS:
        return True
    if args.get("confirm") is True:
        return True
    action = args.get("action")
    return isinstance(action, str) and action in _WRITE_ACTIONS


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def _required_str(args: Mapping[str, Any], name: str) -> str:
    value = _text(args.get(name))
    if value is None:
        raise OnboardingError("incomplete: " + name)
    return value


def _optional_str(value: object) -> str | None:
    return _text(value)


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise OnboardingError("incomplete: now_us")
    return value


def _string_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise OnboardingError("incomplete: answers")
    mapped: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise OnboardingError("incomplete: answers")
        mapped[key] = item
    return mapped


def _string_list(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise OnboardingError("incomplete: findings")
    return list(value)


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return annotate_tools([{"name": name, "description": description, "inputSchema": schema}])[0]
