"""Provision a project and its bots from one card the owner approves.

``project_provision`` creates the project, one project-scoped agent account per
bot, and its pre-filled onboarding row. Secrets go only into 0600 files on the
server's machine (:mod:`omnigent.server.bot_credentials`), never into a result.
``onboarding_delegate`` lets one orchestrator bot register callbacks for these
accounts through ``onboarding_register_callback`` until the owner revokes it.

Which accounts were provisioned, and who holds a delegation, is read from the
append-only onboarding audit log, so there is no second record to keep in step.
Everything is off unless ``provisioning.enabled`` is true in the server config.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import bot_push, event_catalog
from omnigent.server.agent_account_tokens import (
    agent_account_limit,
    agent_account_secret,
    decrypt_callback_auth,
    derive_push_secret,
    derive_webhook_secret,
    webhook_host,
)
from omnigent.server.agent_onboarding import (
    CALLBACK_TEST,
    DELEGATED,
    DELEGATION_REVOKED,
    PROVISIONED,
    CallbackInput,
    Caller,
    OnboardingError,
    OnboardingService,
    _caller,
    _in_account_scope,
    _is_owner,
    _required_str,
    _service,
    _string_list,
    _string_map,
    _text,
    _tool,
    audit_identity,
    scope_covers,
    send_ping,
)
from omnigent.server.agent_onboarding_secrets import contains_secret
from omnigent.server.bot_credentials import (
    DEFAULT_DIRECTORY,
    CredentialsError,
    callback_auth_path,
    credentials_path,
    read_callback_auth,
    require_private_directory,
    write_credentials,
)
from omnigent.server.delegated_callbacks import (
    CALLBACK_REGISTERED,
    clear_delegated_callback,
    delegated_callback,
)
from omnigent.server.mcp_tool_meta import MCP_PRESETS, preset_allows
from omnigent.stores.chat_store import AccountStatus, AgentTokenIssue, ChatStore
from omnigent.stores.onboarding_store import AccountRef, OnboardingRecord, append_audit

_logger = logging.getLogger(__name__)

#: What a provisioned bot is told about unless its card names other events.
DEFAULT_EVENTS = (
    event_catalog.SESSION_COMPLETED,
    event_catalog.SESSION_FAILED,
    event_catalog.AWAITING_DECISION,
    event_catalog.CI_RUN_FINISHED,
    event_catalog.CHAT_MENTION,
)
MAX_BOTS = 20
_NO_PROJECT = "0" * 32
_CREDENTIALS_STORED = "credentials_stored"
_TOKEN_REISSUED = "token_reissued"
_CARD_KEYS = {"project_name", "project_id", "bots", "orchestrator", "answers"}
_BOT_KEYS = {"handle", "display_name", "mcp_preset", "events"}
# One provisioning at a time in this process; the unique handle covers the rest.
_provision_lock = threading.Lock()


def enabled() -> bool:
    """Read ``provisioning.enabled`` from the server config, on every use."""
    return _settings().get("enabled") is True


def _settings() -> Mapping[str, Any]:
    from omnigent.server.server_config import load_server_config

    raw = load_server_config().get("provisioning")
    return raw if isinstance(raw, Mapping) else {}


def credentials_directory() -> Path:
    """``provisioning.credentials_dir``, or the directory the admin CLI uses."""
    configured = _settings().get("credentials_dir")
    path = Path(configured if isinstance(configured, str) and configured else DEFAULT_DIRECTORY)
    path = path.expanduser()
    if not path.is_absolute():
        raise OnboardingError("unavailable", "provisioning.credentials_dir must be absolute")
    return path


# ── The card ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class BotCard:
    """One bot of a project card."""

    handle: str
    display_name: str
    mcp_preset: str | None
    events: tuple[str, ...]


@dataclass(frozen=True)
class ProjectCard:
    """What the owner approves: a project, its bots, and who may set up callbacks."""

    project_name: str | None
    project_id: str | None
    bots: tuple[BotCard, ...]
    orchestrator: str | None
    answers: dict[str, str] = field(default_factory=dict)


def parse_card(args: Mapping[str, Any]) -> ProjectCard:
    """Validate a project card. Refuses one that contains a token or key."""
    card = {key: args[key] for key in _CARD_KEYS if args.get(key) is not None}
    if contains_secret(card):
        raise OnboardingError("secret_detected")
    name, project_id = _text(card.get("project_name")), _text(card.get("project_id"))
    if (name is None) == (project_id is None):
        raise _invalid("pass project_name or project_id, not both")
    raw_bots = card.get("bots")
    if not isinstance(raw_bots, list) or not 1 <= len(raw_bots) <= MAX_BOTS:
        raise _invalid(f"bots must list 1 to {MAX_BOTS} bots")
    bots = tuple(_parse_bot(item) for item in raw_bots)
    if len({bot.handle for bot in bots}) != len(bots):
        raise _invalid("bots must have different handles")
    return ProjectCard(
        project_name=name,
        project_id=project_id,
        bots=bots,
        orchestrator=_text(card.get("orchestrator")),
        answers=_string_map(card.get("answers") or {}),
    )


def _parse_bot(raw: object) -> BotCard:
    from omnigent.server.routes.agent_accounts import _validate_display_name, _validate_handle

    if not isinstance(raw, Mapping) or set(raw) - _BOT_KEYS:
        raise _invalid(f"a bot has only {', '.join(sorted(_BOT_KEYS))}")
    handle, display_name = raw.get("handle"), raw.get("display_name")
    if not isinstance(handle, str) or not isinstance(display_name, str):
        raise _invalid("every bot needs handle and display_name")
    try:
        handle, display_name = _validate_handle(handle), _validate_display_name(display_name)
    except OmnigentError as exc:
        raise _invalid(str(exc)) from None
    preset = raw.get("mcp_preset")
    if preset is not None and preset not in MCP_PRESETS:
        raise _invalid(f"mcp_preset must be one of {', '.join(MCP_PRESETS)}")
    raw_events = raw.get("events")
    events = DEFAULT_EVENTS if raw_events is None else tuple(_string_list(raw_events))
    if not events or set(events) - set(event_catalog.EVENTS_BY_NAME):
        raise OnboardingError("invalid_events", "events must name events of the catalog")
    return BotCard(handle, display_name, preset, events)


def _invalid(message: str) -> OnboardingError:
    return OnboardingError("invalid_card", message)


# ── The service ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class BotPlan:
    """What provisioning does for one bot: ``create``, ``finish`` or ``existing``."""

    bot: BotCard
    action: str
    problem: str | None = None


class ProvisioningService(OnboardingService):
    """Creates provisioned accounts and handles their callback delegation."""

    def __init__(
        self, storage_location: str, chat_store: ChatStore, directory: Path, **kwargs: Any
    ) -> None:
        super().__init__(storage_location, **kwargs)
        self._chat = chat_store
        self._directory = directory

    # ── project_provision ────────────────────────────────────────

    def plan(self, caller: Caller, card: ProjectCard, project_id: str | None) -> list[BotPlan]:
        """Decide per bot what a run would do. Writes nothing.

        :param project_id: The project if it exists already.
        """
        _require_human(caller)
        # A project that does not exist yet has the default guide.
        guide = self._guide(project_id or _NO_PROJECT)
        unknown = set(card.answers) - {question.id for question in guide.questions}
        if unknown:
            raise _invalid(f"answers has unknown questions: {', '.join(sorted(unknown))}")
        plans = [self._plan_bot(caller, bot, project_id) for bot in card.bots]
        self._require_room(caller, sum(plan.action == "create" for plan in plans))
        self._require_orchestrator_candidate(caller, card, project_id)
        return plans

    def _plan_bot(self, caller: Caller, bot: BotCard, project_id: str | None) -> BotPlan:
        account = self._store.account_by_ref(bot.handle, include_revoked=True)
        if account is None:
            path = credentials_path(self._directory, bot.handle)
            if path.exists() or path.is_symlink():
                return BotPlan(bot, "create", f"{path} already exists; move it away first")
            return BotPlan(bot, "create")
        if account.handle != bot.handle or account.owner_id != caller.principal_id:
            return BotPlan(bot, "existing", "the handle is taken")
        if account.revoked:
            return BotPlan(bot, "existing", "the handle belongs to a revoked account")
        record = None if project_id is None else self._store.get(account.id, project_id)
        if record is None or not self._provisioned(record):
            return BotPlan(
                bot,
                "existing",
                "the account exists and was not provisioned for this project; it is left alone, "
                "so use another handle or onboard it with onboarding_start",
            )
        if not _in_account_scope(account, record.project_id) or account.project_ids is None:
            return BotPlan(bot, "existing", "the account is no longer scoped to this project")
        if not self._handed_over(account, record):
            path = credentials_path(self._directory, bot.handle)
            if path.exists() or path.is_symlink():
                return BotPlan(bot, "finish", f"{path} is left from an interrupted run; delete it")
            return BotPlan(bot, "finish")
        return BotPlan(bot, "existing")

    def _handed_over(self, account: AccountRef, record: OnboardingRecord) -> bool:
        """Whether someone may hold the token: written to the file, or rotated elsewhere."""
        issued = self._store.latest_audit(record.id, {PROVISIONED, _TOKEN_REISSUED})
        version = None if issued is None else issued.detail.get("secret_version")
        if version != account.secret_version:
            return True
        stored = self._store.latest_audit(record.id, {_CREDENTIALS_STORED})
        return stored is not None and stored.detail.get("secret_version") == version

    def _require_room(self, caller: Caller, needed: int) -> None:
        active = sum(
            account.owner_id == caller.principal_id
            for account in self._chat.list_active_agent_accounts()
        )
        if needed and active + needed > agent_account_limit():
            raise OnboardingError(
                ErrorCode.AGENT_ACCOUNT_LIMIT,
                f"{needed} new accounts would exceed the limit of {agent_account_limit()} "
                f"active accounts ({active} in use); raise OMNIGENT_AGENT_ACCOUNT_LIMIT",
            )

    def _require_orchestrator_candidate(
        self, caller: Caller, card: ProjectCard, project_id: str | None
    ) -> None:
        if card.orchestrator is None:
            return
        for bot in card.bots:
            if bot.handle == card.orchestrator:
                _require_callback_preset(bot.mcp_preset)
                return
        self._orchestrator(caller.principal_id, card.orchestrator, project_id or _NO_PROJECT)

    def _orchestrator(self, owner_id: str, ref: str, project_id: str) -> AccountRef:
        """The owner's live account *ref*, if its own scope reaches the project."""
        agent = self._store.account_by_ref(ref)
        if agent is None or agent.owner_id != owner_id:
            raise OnboardingError("not_found", "orchestrator is not one of your agent accounts")
        if not _in_account_scope(agent, project_id):
            raise OnboardingError(
                "orchestrator_out_of_scope",
                "the orchestrator's scope excludes this project",
            )
        _require_callback_preset(agent.mcp_preset)
        return agent

    def provision(
        self, caller: Caller, card: ProjectCard, project_id: str, *, project_created: bool
    ) -> list[dict[str, Any]]:
        """Create what is missing. A finished bot is never changed or re-issued."""
        with _provision_lock:
            # Planned again: another run may have finished since the preview.
            plans = self.plan(caller, card, project_id)
            refuse_conflicts(plans)
            for plan in plans:
                if plan.action == "create":
                    self._create_bot(caller, card, plan.bot, project_id, project_created)
                elif plan.action == "finish":
                    self._finish_bot(caller, card, plan.bot, project_id)
                else:
                    self._complete_setup(card, plan.bot, project_id)
            if card.orchestrator is not None:
                self._delegate_new(caller, card, project_id)
            return [self._bot_view(plan, project_id) for plan in plans]

    def _create_bot(
        self,
        caller: Caller,
        card: ProjectCard,
        bot: BotCard,
        project_id: str,
        project_created: bool,
    ) -> None:
        result = self._chat.create_agent_account(
            caller.principal_id,
            bot.display_name,
            bot.handle,
            project_ids=(project_id,),
            mcp_preset=bot.mcp_preset,
        )
        if result.issue is None:
            if result.status is AccountStatus.PROJECT_NOT_FOUND:
                raise OnboardingError("not_found", "project not found")
            raise OnboardingError(str(result.status), f"{bot.handle} was not created")
        account = self._require_account(result.issue.account.id, include_revoked=False)
        self.start(caller, account_ref=account.id, project_id=project_id)
        # Marked first: from here on, repeating the card can finish the account.
        self._audit(
            caller,
            self._require_record(account.id, project_id),
            PROVISIONED,
            self._now(None),
            {
                **audit_identity(account),
                "project_id": project_id,
                "project_created": project_created,
                "mcp_preset": bot.mcp_preset or "",
                "events": list(bot.events),
                "prefilled": sorted(card.answers),
                "secret_version": account.secret_version,
            },
        )
        self._set_up(caller, card, bot, project_id, result.issue)

    def _finish_bot(
        self, caller: Caller, card: ProjectCard, bot: BotCard, project_id: str
    ) -> None:
        """Issue a token again after a run stopped before it was handed over."""
        account = self._require_account(bot.handle, include_revoked=False)
        result = self._chat.rotate_agent_token(account.id, caller.principal_id)
        if result.issue is None:
            raise OnboardingError("not_found")
        self._audit(
            caller,
            self._require_record(account.id, project_id),
            _TOKEN_REISSUED,
            self._now(None),
            {**audit_identity(account), "secret_version": result.issue.account.secret_version},
            supersedes=frozenset({PROVISIONED, _TOKEN_REISSUED}),
        )
        self._set_up(caller, card, bot, project_id, result.issue)

    def _set_up(
        self,
        caller: Caller,
        card: ProjectCard,
        bot: BotCard,
        project_id: str,
        issue: AgentTokenIssue,
    ) -> None:
        """Store events and pre-filled answers, then hand over the secrets."""
        self._complete_setup(card, bot, project_id)
        record = self._require_record(issue.account.id, project_id)
        self._store_credentials(caller, record, issue)

    def _complete_setup(self, card: ProjectCard, bot: BotCard, project_id: str) -> None:
        """Store events and answers once; an account with a signing secret has them."""
        account = self._require_account(bot.handle, include_revoked=False)
        target = self._pushes().get_account(account.id)
        if target is None or target.push_secret_version is not None:
            return
        record = self._require_record(account.id, project_id)
        if card.answers and record.answers is None:
            record.answers = dict(card.answers)
            self._store.save(record)
        self._pushes().prepare_account(account.id, push_events=bot.events)

    def _store_credentials(
        self, caller: Caller, record: OnboardingRecord, issue: AgentTokenIssue
    ) -> None:
        """Write the token and signing secrets to the host file, once."""
        from omnigent.util.public_base_url import configured_public_base_url

        account = issue.account
        target = self._pushes().get_account(account.id)
        if target is None or target.push_secret_version is None:
            raise OnboardingError("unavailable", f"{account.handle} has no signing secret")
        path = credentials_path(self._directory, account.handle)
        payload = {
            "server": configured_public_base_url(),
            "account_id": account.id,
            "handle": account.handle,
            "owner_id": account.owner_id,
            "project_ids": list(account.project_ids or ()),
            "mcp_preset": account.mcp_preset,
            "token": issue.token,
            "webhook_secret": derive_webhook_secret(account.id, account.secret_version),
            "push_signing_secret": derive_push_secret(account.id, target.push_secret_version),
        }
        try:
            write_credentials(path, payload)
        except OSError as exc:
            raise OnboardingError(
                "credentials_not_stored",
                f"could not write {path}: {exc.strerror}; repeat the call to finish",
            ) from None
        current = self._store.account_by_id(account.id)
        if current is None or current.secret_version != account.secret_version:
            path.unlink(missing_ok=True)
            raise OnboardingError(
                "credentials_not_stored",
                f"another run issued a new token for {account.handle}; repeat the call",
            )
        self._audit(
            caller,
            record,
            _CREDENTIALS_STORED,
            self._now(None),
            {
                "principal_id": account.principal_id,
                "owner_id": account.owner_id,
                "file": path.name,
                "secret_version": account.secret_version,
            },
            supersedes=frozenset({_CREDENTIALS_STORED}),
        )

    def _delegate_new(self, caller: Caller, card: ProjectCard, project_id: str) -> None:
        """Delegate accounts without any delegation history; a revoked one stays revoked."""
        orchestrator = self._orchestrator(caller.principal_id, card.orchestrator or "", project_id)
        for bot in card.bots:
            account = self._require_account(bot.handle, include_revoked=False)
            record = self._require_record(account.id, project_id)
            if self._delegation(record) is None and scope_covers(orchestrator, account):
                self._record_delegation(caller, account, record, orchestrator)

    def _bot_view(self, plan: BotPlan, project_id: str) -> dict[str, Any]:
        account = self._require_account(plan.bot.handle, include_revoked=False)
        record = self._require_record(account.id, project_id)
        target = self._pushes().get_account(account.id)
        events = list((target.push_events if target is not None else None) or ())
        available = set(bot_push.available_events())
        view: dict[str, Any] = {
            "handle": account.handle,
            "account_id": account.id,
            "display_name": account.display_name,
            "result": {"create": "created", "finish": "finished"}.get(plan.action, "existing"),
            "mcp_preset": account.mcp_preset,
            "onboarding": record.status,
            "events": events,
            "orchestrator": self._delegate_handle(record),
        }
        hints = []
        stored = self._store.latest_audit(record.id, {_CREDENTIALS_STORED})
        if stored is None:
            hints.append(
                "no credentials file: the token was rotated since; if nobody has it, rotate it "
                "again, and get the signing secret with bot_push_rotate_secret"
            )
        else:
            view["credentials_file"] = str(credentials_path(self._directory, account.handle))
            if stored.detail.get("secret_version") != account.secret_version:
                hints.append("the token was rotated after credentials_file was written")
        inactive = [event for event in events if event not in available]
        if inactive:
            view["inactive_events"] = inactive
            hints.append("inactive_events need mcp_events.enabled in the server config")
        if hints:
            view["hint"] = "; ".join(hints)
        return view

    # ── onboarding_delegate ──────────────────────────────────────

    def delegate(
        self,
        caller: Caller,
        *,
        project_id: str,
        orchestrator: str | None,
        account_ref: str | None,
        revoke: bool,
    ) -> dict[str, Any]:
        """Grant or revoke callback registration for the project's provisioned accounts."""
        _require_human(caller)
        rows: list[tuple[AccountRef, OnboardingRecord]] = []
        for record in self._store.list_for_project(project_id):
            account = self._store.account_by_id(record.account_id)
            if account is None or not _is_owner(caller, account):
                continue
            if account_ref not in (None, account.id, account.handle):
                continue
            if self._provisioned(record):
                rows.append((account, record))
        if not rows:
            raise OnboardingError("not_found", "no provisioned account of yours matches")
        agents = [
            None if revoke else self._delegate_for(account, orchestrator or "", project_id)
            for account, _record in rows
        ]
        changed: list[str] = []
        for (account, record), agent in zip(rows, agents, strict=True):
            if self._delegate_id(record) != (None if agent is None else agent.id):
                self._record_delegation(caller, account, record, agent)
                changed.append(account.handle)
        return {
            "project_id": project_id,
            "action": "revoke" if revoke else "grant",
            "changed": changed,
            "accounts": [
                {
                    "handle": account.handle,
                    "orchestrator": self._delegate_handle(record),
                    **self._callback_origin(account),
                }
                for account, record in rows
            ],
        }

    def _callback_origin(self, account: AccountRef) -> dict[str, Any]:
        """Name a delegate's callback: it stays when the delegation is revoked."""
        found = delegated_callback(self._store, self._pushes(), account)
        if found is None:
            return {}
        return {
            "callback_set_by": found.setter_principal
            if found.setter is None
            else found.setter.handle,
            "callback_host": webhook_host(found.url, allow_http=True),
        }

    def _delegate_for(self, account: AccountRef, ref: str, project_id: str) -> AccountRef:
        agent = self._orchestrator(account.owner_id, ref, project_id)
        if not scope_covers(agent, account):
            raise OnboardingError(
                "orchestrator_out_of_scope",
                f"the orchestrator does not reach every project of {account.handle}",
            )
        return agent

    def _delegation(self, record: OnboardingRecord) -> Any | None:
        return self._store.latest_audit(record.id, {DELEGATED, DELEGATION_REVOKED})

    def _delegate_id(self, record: OnboardingRecord) -> str | None:
        entry = self._delegation(record)
        if entry is None or entry.action != DELEGATED:
            return None
        found = entry.detail.get("orchestrator_id")
        return found if isinstance(found, str) else None

    def _delegate_handle(self, record: OnboardingRecord) -> str | None:
        found = self._delegate_id(record)
        agent = None if found is None else self._store.account_by_id(found)
        return None if agent is None else agent.handle

    def _record_delegation(
        self,
        caller: Caller,
        account: AccountRef,
        record: OnboardingRecord,
        orchestrator: AccountRef | None,
    ) -> None:
        detail: dict[str, object] = audit_identity(account)
        if orchestrator is not None:
            detail |= {
                "orchestrator_id": orchestrator.id,
                "orchestrator_principal": orchestrator.principal_id,
            }
        self._audit(
            caller,
            record,
            DELEGATION_REVOKED if orchestrator is None else DELEGATED,
            self._now(None),
            detail,
            supersedes=frozenset({DELEGATED, DELEGATION_REVOKED}),
        )

    # ── onboarding_register_callback ─────────────────────────────

    def register_callback(
        self, caller: Caller, *, account_ref: str, project_id: str, callback: CallbackInput
    ) -> tuple[AccountRef, dict[str, Any]]:
        """Store a callback for a provisioned account, as its owner or its delegate."""
        account, record = self._registrable(caller, account_ref, project_id)
        callback_type = callback.callback_type or bot_push.OMNIGENT_SIGNED
        auth_file: Path | None = None
        if callback_type == bot_push.GROKBOT_ROUTINE:
            auth_file = callback_auth_path(self._directory, account.handle)
            callback = CallbackInput(
                url=callback.url,
                callback_type=callback_type,
                auth=self._callback_auth(account, callback, auth_file),
                events=callback.events,
            )

        def audit(session: Session, changed: bool) -> None:
            detail: dict[str, object] = {
                **audit_identity(account),
                "registered_by": caller.principal_id,
                "callback_type": callback_type,
                "callback_changed": changed,
                "callback_auth_changed": bool(callback.auth),
            }
            # Names who set the callback; a delegate that repeats one did not set it.
            if changed or caller.kind == "user":
                detail["callback"] = bot_push.callback_fingerprint(
                    callback_type, callback.url or ""
                )
            append_audit(
                session,
                record,
                at=self._now(None),
                actor_kind=caller.kind,
                actor_id=caller.principal_id,
                action=CALLBACK_REGISTERED,
                detail=detail,
                supersedes={CALLBACK_REGISTERED},
            )

        view = self._apply_callback(account, callback, keep_events=True, also=audit) or {}
        # The signing secret never leaves through here; normally the file has it.
        view.pop("signing_secret_notice", None)
        if view.pop("signing_secret", None) is not None:
            view["signing_secret_notice"] = "Nobody has it yet: use bot_push_rotate_secret."
        if auth_file is not None and callback.auth:
            auth_file.unlink(missing_ok=True)
        try:
            # Again after storing: the owner may have changed a scope meanwhile.
            self._registrable(caller, account_ref, project_id)
        except Exception:  # also when the check itself fails: never keep an unchecked callback
            found = delegated_callback(self._store, self._pushes(), account)
            if found is not None and found.setter_principal == caller.principal_id:
                clear_delegated_callback(
                    self._pushes(),
                    account,
                    found,
                    actor_kind=caller.kind,
                    actor_id=caller.principal_id,
                )
            raise
        return account, view

    def _registrable(
        self, caller: Caller, account_ref: str, project_id: str
    ) -> tuple[AccountRef, OnboardingRecord]:
        account = self._require_account(account_ref, include_revoked=False)
        record = self._store.get(account.id, project_id)
        if not _is_owner(caller, account):
            if record is None or self._same_owner_agent(caller, account, project_id) is None:
                raise OnboardingError("not_found")
            if not self._delegated(caller, account, record):
                raise OnboardingError(
                    "delegation_required",
                    "no usable delegation: the owner has not granted it, the account reaches "
                    "a project you do not, or your own onboarding is suspended",
                )
        if record is None or not self._provisioned(record):
            raise OnboardingError(
                "not_provisioned", "project_provision did not create this account"
            )
        return account, record

    def _callback_auth(
        self, account: AccountRef, callback: CallbackInput, path: Path
    ) -> str | None:
        """The routine's Bearer value from the host file; ``None`` keeps the stored one."""
        from omnigent.server.routes.agent_accounts import validate_callback_auth

        try:
            left = read_callback_auth(path)
            if left is not None:
                url, auth = left
                if url != callback.url:
                    raise OnboardingError(
                        "callback_auth_mismatch", f"{path} is for another callback_url"
                    )
                return validate_callback_auth(auth)
        except CredentialsError as exc:
            raise OnboardingError("callback_auth_unreadable", str(exc)) from None
        except OmnigentError as exc:
            raise OnboardingError("callback_auth_unreadable", f"{path}: {exc}") from None
        current = self._pushes().get_account(account.id)
        if (
            current is not None
            and callback.url is not None
            and (current.webhook_url, current.callback_type)
            == (callback.url, bot_push.GROKBOT_ROUTINE)
            and decrypt_callback_auth(account.id, current.callback_auth, callback_url=callback.url)
        ):
            return None
        raise OnboardingError(
            "callback_auth_missing",
            f"write JSON with callback_url and callback_auth to {path} (0600) on the server's "
            "machine, then repeat the call; never pass the Bearer value as an argument",
        )

    def record_callback_test(
        self, caller: Caller, account: AccountRef, project_id: str, result: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Audit a ping, and return a record held only for it to the owner's approval."""
        record = self._require_record(account.id, project_id)
        now = self._now(None)
        self._audit_push_test(caller, account, record, result, now)
        held = record.status == "rework" and [f.get("code") for f in record.findings] == [
            CALLBACK_TEST
        ]
        if held and result.get("status") == "delivered":
            record.status = "awaiting_owner"
            record.findings = []
            record.updated_at = now
            record = self._store.save(record)
            self._audit(caller, record, "callback_repaired", now, audit_identity(account))
        return self._view(caller, account, record, self._guide(project_id))

    def _pushes(self) -> bot_push.BotPushStore:
        location_uri = self._store.storage_location
        store = bot_push.store_for(location_uri)
        if store is None:
            raise OnboardingError("unavailable")
        return store


def _require_human(caller: Caller) -> None:
    if caller.kind != "user":
        raise OnboardingError("forbidden", "only the human owner can do this")


def _require_callback_preset(preset: str | None) -> None:
    """A delegation is useless to a bot whose role preset refuses the tool."""
    if not preset_allows(preset, "onboarding_register_callback"):
        raise OnboardingError(
            "orchestrator_preset",
            f"mcp_preset {preset} cannot call onboarding_register_callback; "
            "the orchestrator needs admin or no preset",
        )


def refuse_conflicts(plans: list[BotPlan]) -> None:
    """Stop before the first write when any bot of the card cannot be provisioned."""
    problems = [f"{plan.bot.handle}: {plan.problem}" for plan in plans if plan.problem]
    if problems:
        raise OnboardingError("conflict", "; ".join(problems))


# ── MCP tools ────────────────────────────────────────────────────────


async def call_provisioning_tool(
    request: Any, auth_provider: Any, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    """Run one provisioning tool."""
    from omnigent.server.mcp_endpoint import ToolFailure, _preview

    if not enabled():
        raise ToolFailure("not_found", code="not_found")
    confirmed = args.get("confirm") is True
    try:
        caller = _caller(request, auth_provider)
        service = _provisioning_service(request)
        if name == "project_provision":
            return await _provision(request, auth_provider, service, caller, args, confirmed)
        if not confirmed:
            body = {key: value for key, value in args.items() if key != "confirm"}
            return _preview("ONBOARDING", f"/mcp/{name}", body)
        if name == "onboarding_delegate":
            return await _delegate(service, caller, args)
        return await _register_callback(service, caller, args)
    except OnboardingError as exc:
        _logger.info("provisioning tool=%s code=%s", name, exc.code)
        raise ToolFailure(str(exc), code=exc.code) from None
    except OmnigentError as exc:
        raise ToolFailure(str(exc), code=exc.code) from None


async def _provision(
    request: Any,
    auth_provider: Any,
    service: ProvisioningService,
    caller: Caller,
    args: dict[str, Any],
    confirmed: bool,
) -> dict[str, Any]:
    from omnigent.server.mcp_endpoint import ToolFailure, _Api, _preview

    _require_human(caller)
    card = parse_card(args)
    if agent_account_secret() is None:
        raise OnboardingError(
            ErrorCode.AGENT_ACCOUNTS_UNCONFIGURED, "agent accounts are not configured"
        )
    api = _Api(request, auth_provider)
    project = await _find_project(api, card)
    project_id = None if project is None else str(project["id"])
    plans = await asyncio.to_thread(service.plan, caller, card, project_id)
    if not confirmed:
        body = {key: value for key, value in args.items() if key != "confirm"}
        return _preview(
            "ONBOARDING", "/mcp/project_provision", body, {"plan": _plan_view(project, plans)}
        )
    refuse_conflicts(plans)
    try:
        await asyncio.to_thread(require_private_directory, credentials_directory())
    except CredentialsError as exc:
        raise OnboardingError("unavailable", str(exc)) from None
    created = project is None
    if project is None:
        try:
            project = await api.call("POST", "/v1/projects", {"name": card.project_name})
        except ToolFailure as exc:
            # A parallel run may have created it since the lookup.
            project = await _find_project(api, card)
            created = False
            if project is None:
                raise exc from None
    bots = await asyncio.to_thread(
        service.provision, caller, card, str(project["id"]), project_created=created
    )
    return {
        "project": {"id": project["id"], "name": project["name"], "created": created},
        "bots": bots,
        "next": "Each bot reads its credentials_file, connects to /mcp and submits its answers. "
        "Its callback must take bot_push.test before onboarding_approve makes it active.",
    }


async def _find_project(api: Any, card: ProjectCard) -> dict[str, Any] | None:
    """The owner's project the card names, or ``None`` when it has to be created."""
    listed = await api.call("GET", "/v1/projects")
    rows = [row for row in listed.get("data", []) if isinstance(row, dict)]
    if card.project_id is not None:
        found = [row for row in rows if row.get("id") == card.project_id]
        if not found:
            raise OnboardingError("not_found", "project not found")
        return found[0]
    found = [row for row in rows if row.get("name") == card.project_name]
    if len(found) > 1:
        raise OnboardingError("conflict", "several projects have this name; pass project_id")
    return found[0] if found else None


def _plan_view(project: Mapping[str, Any] | None, plans: list[BotPlan]) -> dict[str, Any]:
    return {
        "project": "create" if project is None else "existing",
        "bots": [
            {
                "handle": plan.bot.handle,
                "action": "conflict" if plan.problem else plan.action,
                "events": list(plan.bot.events),
                **({"problem": plan.problem} if plan.problem else {}),
            }
            for plan in plans
        ],
    }


async def _delegate(
    service: ProvisioningService, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    action = _text(args.get("action"))
    if action not in ("grant", "revoke"):
        raise OnboardingError("invalid_action", "action must be grant or revoke")
    return await asyncio.to_thread(
        service.delegate,
        caller,
        project_id=_required_str(args, "project_id"),
        orchestrator=_required_str(args, "orchestrator") if action == "grant" else None,
        account_ref=_text(args.get("account")),
        revoke=action == "revoke",
    )


async def _register_callback(
    service: ProvisioningService, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    events = args.get("events")
    project_id = _required_str(args, "project_id")
    account, push = await asyncio.to_thread(
        service.register_callback,
        caller,
        account_ref=_required_str(args, "account"),
        project_id=project_id,
        callback=CallbackInput(
            url=_required_str(args, "callback_url"),
            callback_type=_text(args.get("callback_type")),
            events=None if events is None else tuple(_string_list(events)),
        ),
    )
    ping = await send_ping(account.id, service.storage_location)
    view = await asyncio.to_thread(service.record_callback_test, caller, account, project_id, ping)
    return {
        "account": account.handle,
        "project_id": project_id,
        "status": view["status"],
        "bot_push": push,
        "push_test": ping,
    }


def _provisioning_service(request: Any) -> ProvisioningService:
    base = _service(request)
    return ProvisioningService(
        base.storage_location,
        request.app.state.team_chat_store,
        credentials_directory(),
        host_probe=base.host_probe,
    )


def provisioning_tool_definitions() -> list[dict[str, Any]]:
    """Tool descriptors added to ``tools/list`` while provisioning is enabled."""
    confirm = {
        "type": "boolean",
        "description": "true performs the change; false (default) only previews it.",
    }
    project = {"type": "string", "description": "Project id."}
    strings = {"type": "array", "items": {"type": "string"}}
    bot = {
        "type": "object",
        "properties": {
            "handle": {"type": "string"},
            "display_name": {"type": "string"},
            "mcp_preset": {"type": "string", "enum": list(MCP_PRESETS)},
            "events": {**strings, "description": "Omitted: the default event set."},
        },
        "required": ["handle", "display_name"],
        "additionalProperties": False,
    }
    return [
        _tool(
            "project_provision",
            "Owner only: create a project, its scoped bot accounts and onboarding from one card. "
            "Tokens go to 0600 files on the server, never here. Safe to repeat. "
            "Dry-run unless confirm is true.",
            {
                "project_name": {"type": "string", "description": "New or existing name."},
                "project_id": {"type": "string", "description": "Instead of project_name."},
                "bots": {"type": "array", "items": bot, "minItems": 1, "maxItems": MAX_BOTS},
                "orchestrator": {
                    "type": "string",
                    "description": "Handle that may register the bots' callbacks.",
                },
                "answers": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Onboarding answers to pre-fill, by question id.",
                },
                "confirm": confirm,
            },
            ["bots"],
        ),
        _tool(
            "onboarding_delegate",
            "Owner only: let an orchestrator bot register callbacks for a project's provisioned "
            "accounts, or revoke that. Dry-run unless confirm is true.",
            {
                "action": {"type": "string", "enum": ["grant", "revoke"]},
                "project_id": project,
                "orchestrator": {"type": "string", "description": "Handle or id; for grant."},
                "account": {"type": "string", "description": "Omitted: every such account."},
                "confirm": confirm,
            },
            ["action", "project_id"],
        ),
        _tool(
            "onboarding_register_callback",
            "Set a provisioned account's callback as its owner or delegated orchestrator, and "
            "send bot_push.test. Secrets are never arguments. Dry-run unless confirm is true.",
            {
                "account": {"type": "string", "description": "Agent account handle or id."},
                "project_id": project,
                "callback_url": {"type": "string", "description": "https URL for bot pushes."},
                "callback_type": {"type": "string", "enum": list(bot_push.CALLBACK_TYPES)},
                "events": {**strings, "description": "Omitted: keep the current events."},
                "confirm": confirm,
            },
            ["account", "project_id", "callback_url"],
        ),
    ]
