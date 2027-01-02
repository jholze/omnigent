"""SQL store for approval escalations, approval audit, and project membership.

Backs ADR-0012. ``claim`` is an atomic compare-and-set on
``status = 'pending_bot'`` so the first answer wins across processes.
Approval members must be enabled, non-revoked and scoped to the project.
Bot push ignores approval membership and also includes unscoped accounts
with usable callbacks for projects their owner owns. Both paths exclude
accounts whose onboarding for the project is inactive.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import Select, false, select, update
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlAgentOnboarding,
    SqlApprovalAudit,
    SqlApprovalEscalation,
    SqlChatAgentAccount,
    SqlProject,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.server.feature_flags import agent_approval_membership_state
from omnigent.stores.chat_store.sqlalchemy_store import decode_project_ids, owner_has_projects

if TYPE_CHECKING:
    from omnigent.stores.bot_push_store import PushAccount

_logger = logging.getLogger(__name__)

PENDING_BOT = "pending_bot"
TIMEOUT = "timeout"
FINAL_STATUSES = frozenset({"accept", "decline", "cancel", TIMEOUT})


@dataclass(frozen=True)
class ProjectMember:
    """An agent account that may answer approvals for one project.

    The token hash is not loaded. ``webhook_url`` is empty when unset.
    """

    account_id: str
    handle: str
    principal_id: str
    owner_id: str
    webhook_url: str
    secret_version: int
    callback_usable: bool
    # Bot-push subscriptions; ``None`` means every event (ADR-0012 3.7).
    push_events: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Escalation:
    """Detached ``approval_escalations`` row."""

    id: str
    session_id: str
    project_id: str
    tool_name: str
    args_summary: str
    risk_class: str
    rule_id: str
    policy_hash: str
    status: str
    decided_by: str | None
    created_at: int
    deadline_at: int
    decided_at: int | None
    call_fingerprint: str | None = None


@dataclass(frozen=True)
class AuditRow:
    """Detached ``approval_audit`` row."""

    id: str
    at: int
    session_id: str
    elicitation_id: str | None
    project_id: str | None
    tool_name: str
    risk_class: str
    rule_id: str
    outcome: str
    decided_by: str
    policy_hash: str


class ApprovalStore:
    """Persist approval escalations and audit rows in the Omnigent database."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.approval_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.approval_store",
            immediate=True,
        )

    # ── Escalations ──────────────────────────────────────────────

    def create_escalation(self, escalation: Escalation) -> tuple[Escalation, bool]:
        """Insert *escalation*, or return the existing row for the same id.

        :returns: ``(row, created)``. A hook retry with the same id gets
            ``created=False`` and the stored row, so bots are notified once.
        """

        def _write(session: Session) -> tuple[Escalation, bool]:
            existing = _escalation_row(session, escalation.id)
            if existing is not None:
                return _to_escalation(existing), False
            row = SqlApprovalEscalation(
                id=escalation.id,
                session_id=escalation.session_id,
                project_id=escalation.project_id,
                tool_name=escalation.tool_name[:128],
                args_summary=escalation.args_summary,
                risk_class=escalation.risk_class,
                rule_id=escalation.rule_id[:160],
                policy_hash=escalation.policy_hash,
                status=PENDING_BOT,
                created_at=escalation.created_at,
                deadline_at=escalation.deadline_at,
                call_fingerprint=escalation.call_fingerprint,
            )
            session.add(row)
            session.flush()
            return _to_escalation(row), True

        try:
            return run_write_transaction(self._session_immediate, "create_escalation", _write)
        except IntegrityError:
            found = self.get_escalation(escalation.id)
            if found is None:
                raise
            return found, False

    def reopen_escalation(
        self, escalation: Escalation, *, previous_fingerprint: str | None
    ) -> Escalation | None:
        """Reuse a final row whose id came back for a different call.

        Compare-and-set on session, a final status and *previous_fingerprint*;
        the row becomes ``pending_bot`` with the new call's fields. The old
        decision stays in ``approval_audit``.

        :returns: The reopened row, or ``None`` when the row changed meanwhile.
        """

        def _write(session: Session) -> Escalation | None:
            row = _escalation_row(session, escalation.id)
            if (
                row is None
                or str(row.session_id) != str(escalation.session_id)
                or row.status == PENDING_BOT
                or row.call_fingerprint != previous_fingerprint
            ):
                return None
            row.project_id = escalation.project_id
            row.tool_name = escalation.tool_name[:128]
            row.args_summary = escalation.args_summary
            row.risk_class = escalation.risk_class
            row.rule_id = escalation.rule_id[:160]
            row.policy_hash = escalation.policy_hash
            row.status = PENDING_BOT
            row.decided_by = None
            row.decided_at = None
            row.created_at = escalation.created_at
            row.deadline_at = escalation.deadline_at
            row.call_fingerprint = escalation.call_fingerprint
            session.flush()
            return _to_escalation(row)

        return run_write_transaction(self._session_immediate, "reopen_escalation", _write)

    def get_escalation(self, escalation_id: str) -> Escalation | None:
        """Return one escalation by elicitation id."""
        with self._session("get_escalation") as session:
            row = _escalation_row(session, escalation_id)
            return _to_escalation(row) if row is not None else None

    def claim(
        self,
        escalation_id: str,
        *,
        status: str,
        decided_by: str,
        now: int,
        call_fingerprint: str | None = None,
    ) -> bool:
        """Move a ``pending_bot`` row to *status*. Only the first caller succeeds.

        :param status: ``accept`` / ``decline`` / ``cancel`` / ``timeout``.
        :param call_fingerprint: When set, the row must still be for this call.
        :returns: ``True`` when this call made the transition.
        """
        if status not in FINAL_STATUSES:
            raise ValueError(f"unknown escalation status {status!r}")

        def _write(session: Session) -> bool:
            statement = update(SqlApprovalEscalation).where(
                SqlApprovalEscalation.workspace_id == current_workspace_id(),
                SqlApprovalEscalation.id == escalation_id,
                SqlApprovalEscalation.status == PENDING_BOT,
            )
            if call_fingerprint is not None:
                statement = statement.where(
                    SqlApprovalEscalation.call_fingerprint == call_fingerprint
                )
            result = session.execute(
                statement.values(status=status, decided_by=decided_by[:192], decided_at=now)
            )
            return bool(getattr(result, "rowcount", 0))

        return run_write_transaction(self._session_immediate, "claim_escalation", _write)

    def list_pending(self, project_ids: Iterable[str]) -> list[Escalation]:
        """Return ``pending_bot`` rows for *project_ids*, oldest first."""
        ids = sorted(set(project_ids))
        if not ids:
            return []
        with self._session("list_pending_escalations") as session:
            rows = session.execute(
                select(SqlApprovalEscalation)
                .where(
                    SqlApprovalEscalation.workspace_id == current_workspace_id(),
                    SqlApprovalEscalation.status == PENDING_BOT,
                    SqlApprovalEscalation.project_id.in_(ids),
                )
                .order_by(SqlApprovalEscalation.created_at, SqlApprovalEscalation.id)
            ).scalars()
            return [_to_escalation(row) for row in rows]

    def list_pending_for_any_project(self, project_id: str | None = None) -> list[Escalation]:
        """Return every ``pending_bot`` row, optionally for one project, oldest first."""
        with self._session("list_all_pending_escalations") as session:
            statement = select(SqlApprovalEscalation).where(
                SqlApprovalEscalation.workspace_id == current_workspace_id(),
                SqlApprovalEscalation.status == PENDING_BOT,
            )
            if project_id is not None:
                statement = statement.where(SqlApprovalEscalation.project_id == project_id)
            rows = session.execute(
                statement.order_by(SqlApprovalEscalation.created_at, SqlApprovalEscalation.id)
            ).scalars()
            return [_to_escalation(row) for row in rows]

    # ── Audit ────────────────────────────────────────────────────

    def add_audit(
        self,
        *,
        at: int,
        session_id: str,
        elicitation_id: str | None,
        project_id: str | None,
        tool_name: str,
        risk_class: str,
        rule_id: str,
        outcome: str,
        decided_by: str,
        policy_hash: str,
    ) -> AuditRow:
        """Append one audit row. Arguments must not carry secrets or contents."""
        row_id = uuid.uuid4().hex

        def _write(session: Session) -> AuditRow:
            row = SqlApprovalAudit(
                id=row_id,
                at=at,
                session_id=session_id,
                elicitation_id=elicitation_id[:128] if elicitation_id else None,
                project_id=project_id,
                tool_name=tool_name[:128],
                risk_class=risk_class,
                rule_id=rule_id[:160],
                outcome=outcome[:32],
                decided_by=decided_by[:192],
                policy_hash=policy_hash,
            )
            session.add(row)
            session.flush()
            return _to_audit(row)

        return run_write_transaction(self._session_immediate, "add_approval_audit", _write)

    def list_audit(
        self, *, session_id: str | None = None, elicitation_id: str | None = None
    ) -> list[AuditRow]:
        """Return audit rows filtered by session or elicitation, oldest first."""
        with self._session("list_approval_audit") as session:
            statement = select(SqlApprovalAudit).where(
                SqlApprovalAudit.workspace_id == current_workspace_id()
            )
            if session_id is not None:
                statement = statement.where(SqlApprovalAudit.session_id == session_id)
            if elicitation_id is not None:
                statement = statement.where(SqlApprovalAudit.elicitation_id == elicitation_id)
            rows = session.execute(
                statement.order_by(SqlApprovalAudit.at, SqlApprovalAudit.id)
            ).scalars()
            return [_to_audit(row) for row in rows]

    # ── Projects and membership ──────────────────────────────────

    def project_workspace(self, project_id: str) -> str | None:
        """Return the project's configured default ``workspace`` path, if any."""
        with self._session("get_project_workspace") as session:
            try:
                config = session.execute(
                    select(SqlProject.config).where(
                        SqlProject.workspace_id == current_workspace_id(),
                        SqlProject.id == project_id,
                    )
                ).scalar_one_or_none()
            except StatementError:
                return None
        if not config:
            return None
        try:
            parsed = json.loads(config)
        except ValueError:
            return None
        workspace = parsed.get("workspace") if isinstance(parsed, dict) else None
        return workspace if isinstance(workspace, str) and workspace else None

    def project_members(
        self, project_id: str, *, include_unscoped: bool = False
    ) -> list[ProjectMember]:
        """Return every member bot of *project_id*, oldest account first.

        For bot push, *include_unscoped* ignores the approval flag and
        also returns non-revoked accounts whose
        ``project_ids`` is NULL when they have a usable callback and their
        owner owns *project_id*: an unscoped account has its owner's rights,
        not server-wide ones. The default leaves those accounts out.
        """
        with self._session("list_project_member_bots") as session:
            statement = _active_accounts(require_approval=not include_unscoped)
            if not include_unscoped:
                statement = statement.where(SqlChatAgentAccount.project_ids.is_not(None))
            accounts = session.execute(
                statement.order_by(SqlChatAgentAccount.created_at, SqlChatAgentAccount.id)
            ).scalars()
            candidates = [
                row
                for row in accounts
                if project_id in (decode_project_ids(row.project_ids) or ())
                or (include_unscoped and _is_unscoped_recipient(session, row, project_id))
            ]
            if not candidates:
                return []
            blocked = _blocked_accounts(session, project_id, [row.id for row in candidates])
            members = [row for row in candidates if row.id not in blocked]
            if include_unscoped:
                for row in members:
                    push_callback_usable(row.id, row)
            return [_to_member(row) for row in members]

    def member_for_account(self, account_id: str, project_id: str) -> ProjectMember | None:
        """Return the account when it is a member of *project_id*, else ``None``."""
        with self._session("get_project_member_bot") as session:
            row = session.execute(
                _active_accounts(require_approval=True).where(SqlChatAgentAccount.id == account_id)
            ).scalar_one_or_none()
            if row is None or project_id not in (decode_project_ids(row.project_ids) or ()):
                return None
            if _blocked_accounts(session, project_id, [row.id]):
                return None
            return _to_member(row)

    def member_project_ids(self, account_id: str) -> list[str]:
        """Return projects where the account can act on approvals."""
        return self._active_project_ids(account_id, require_approval=True)

    def scoped_project_ids(self, account_id: str) -> list[str]:
        """Return active scoped projects regardless of approval rights."""
        return self._active_project_ids(account_id, require_approval=False)

    def _active_project_ids(self, account_id: str, *, require_approval: bool) -> list[str]:
        operation = "list_member_projects" if require_approval else "list_scoped_projects"
        with self._session(operation) as session:
            row = session.execute(
                _active_accounts(require_approval=require_approval).where(
                    SqlChatAgentAccount.id == account_id
                )
            ).scalar_one_or_none()
            if row is None:
                return []
            projects = decode_project_ids(row.project_ids) or ()
            inactive = {
                onboarding.project_id
                for onboarding in session.execute(
                    select(SqlAgentOnboarding).where(
                        SqlAgentOnboarding.workspace_id == current_workspace_id(),
                        SqlAgentOnboarding.account_id == account_id,
                        SqlAgentOnboarding.status != "active",
                    )
                ).scalars()
            }
            return [project for project in projects if project not in inactive]


def _active_accounts(*, require_approval: bool) -> Select[tuple[SqlChatAgentAccount]]:
    statement = select(SqlChatAgentAccount).where(
        SqlChatAgentAccount.workspace_id == current_workspace_id(),
        SqlChatAgentAccount.revoked_at.is_(None),
    )
    if not require_approval:
        return statement
    membership = agent_approval_membership_state()
    if membership is None:
        # Deny even pending approvals without assuming the column exists.
        return statement.where(false())
    if membership:
        statement = statement.where(SqlChatAgentAccount.approval_member.is_(True))
    return statement


def _callback_gap(row: SqlChatAgentAccount | PushAccount) -> str | None:
    """What the callback lacks (URL or stored credentials), without decrypting them."""
    if not row.webhook_url:
        return "no_callback"
    if row.callback_type == "grokbot_routine":
        return None if row.callback_auth else "callback_auth_missing"
    # Delivery treats a NULL type as ``omnigent_signed``.
    return None if row.push_secret_version is not None else "no_signing_secret"


def has_usable_callback(row: SqlChatAgentAccount | PushAccount) -> bool:
    """Check for a callback URL and stored credentials without decrypting them."""
    return _callback_gap(row) is None


# custom-lint: disable-next=workspace-scoped-cache -- key includes workspace id
_logged_callback_gaps: dict[tuple[str, str], str] = {}


def push_callback_usable(account_id: str, row: SqlChatAgentAccount | PushAccount) -> bool:
    """:func:`has_usable_callback` for bot push; logs a skipped account once per reason.

    A callback that works again is logged anew the next time it breaks.
    """
    key = (str(current_workspace_id()), account_id)
    gap = _callback_gap(row)
    if gap is None:
        _logged_callback_gaps.pop(key, None)
        return True
    if _logged_callback_gaps.get(key) != gap:
        _logged_callback_gaps[key] = gap
        # An account without a URL may only pull; missing credentials are a setup error.
        level = logging.INFO if gap == "no_callback" else logging.WARNING
        _logger.log(level, "bot_push skips account=%s reason=%s", account_id, gap)
    return False


def _is_unscoped_recipient(session: Session, row: SqlChatAgentAccount, project_id: str) -> bool:
    """True for an unscoped account with a usable callback whose owner owns *project_id*."""
    return (
        row.project_ids is None
        and push_callback_usable(row.id, row)
        and owner_has_projects(session, row.owner_id, (project_id,))
    )


def _blocked_accounts(session: Session, project_id: str, account_ids: list[str]) -> set[str]:
    """Accounts whose onboarding row for *project_id* exists and is not active."""
    rows = session.execute(
        select(SqlAgentOnboarding.account_id).where(
            SqlAgentOnboarding.workspace_id == current_workspace_id(),
            SqlAgentOnboarding.project_id == project_id,
            SqlAgentOnboarding.account_id.in_(account_ids),
            SqlAgentOnboarding.status != "active",
        )
    ).scalars()
    return set(rows)


def _escalation_row(session: Session, escalation_id: str) -> SqlApprovalEscalation | None:
    return session.execute(
        select(SqlApprovalEscalation).where(
            SqlApprovalEscalation.workspace_id == current_workspace_id(),
            SqlApprovalEscalation.id == escalation_id,
        )
    ).scalar_one_or_none()


def _to_escalation(row: SqlApprovalEscalation) -> Escalation:
    return Escalation(
        id=row.id,
        session_id=row.session_id,
        project_id=row.project_id,
        tool_name=row.tool_name,
        args_summary=row.args_summary,
        risk_class=row.risk_class,
        rule_id=row.rule_id,
        policy_hash=row.policy_hash,
        status=row.status,
        decided_by=row.decided_by,
        created_at=row.created_at,
        deadline_at=row.deadline_at,
        decided_at=row.decided_at,
        call_fingerprint=row.call_fingerprint,
    )


def _to_audit(row: SqlApprovalAudit) -> AuditRow:
    return AuditRow(
        id=row.id,
        at=row.at,
        session_id=row.session_id,
        elicitation_id=row.elicitation_id,
        project_id=row.project_id,
        tool_name=row.tool_name,
        risk_class=row.risk_class,
        rule_id=row.rule_id,
        outcome=row.outcome,
        decided_by=row.decided_by,
        policy_hash=row.policy_hash,
    )


def _to_member(row: SqlChatAgentAccount) -> ProjectMember:
    return ProjectMember(
        account_id=row.id,
        handle=row.handle,
        principal_id=row.principal_id,
        owner_id=row.owner_id,
        webhook_url=row.webhook_url or "",
        secret_version=row.secret_version,
        callback_usable=has_usable_callback(row),
        push_events=decode_push_events(row.push_events),
    )


def decode_push_events(raw: str | None) -> tuple[str, ...] | None:
    """Decode the stored JSON event list. ``None`` or unreadable means all events."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, list):
        return None
    return tuple(item for item in value if isinstance(item, str))
