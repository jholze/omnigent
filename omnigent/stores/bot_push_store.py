"""SQL store for the bot-push outbox and account callback settings (ADR-0012 3.7).

One ``chat_agent_outbox`` row per event x account. ``event_id`` is stable per
event x account, so an insert of the same event is a no-op and a redelivery
keeps the id. Status moves ``pending`` -> ``leased`` -> ``delivered`` or back
to ``pending`` with a later ``next_attempt_at``, and to ``dead_letter`` after
the last attempt. Times are epoch microseconds. Payloads carry no model text.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sqlalchemy import event, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlChatAgentAccount, SqlChatAgentOutbox, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.stores.approval_store import decode_push_events
from omnigent.stores.chat_store.sqlalchemy_store import decode_project_ids

_callback_account_generation = 0
_callback_account_generation_lock = threading.Lock()


def callback_account_generation() -> int:
    """Monotonic counter bumped when a chat agent account row changes."""
    with _callback_account_generation_lock:
        return _callback_account_generation


def _bump_callback_account_generation(*_args: object, **_kwargs: object) -> None:
    global _callback_account_generation
    with _callback_account_generation_lock:
        _callback_account_generation += 1


for _event_name in ("after_insert", "after_update", "after_delete"):
    event.listen(SqlChatAgentAccount, _event_name, _bump_callback_account_generation)


PENDING = "pending"
LEASED = "leased"
DELIVERED = "delivered"
DEAD_LETTER = "dead_letter"


@dataclass(frozen=True)
class PushAccount:
    """Callback settings of one agent account. ``callback_auth`` stays encrypted."""

    account_id: str
    handle: str
    owner_id: str
    principal_id: str
    webhook_url: str
    callback_type: str | None
    callback_auth: str | None
    push_events: tuple[str, ...] | None
    push_secret_version: int | None
    push_secret_previous_version: int | None
    push_secret_rotated_at: int | None
    revoked: bool
    project_ids: tuple[str, ...] | None = None


@dataclass(frozen=True)
class NewOutboxRow:
    """One delivery to insert."""

    event_id: str
    account_id: str
    event_type: str
    payload: str
    next_attempt_at: int
    status: str = PENDING
    lease_until: int | None = None


@dataclass(frozen=True)
class OutboxRow:
    """Detached ``chat_agent_outbox`` row."""

    event_id: str
    account_id: str
    sequence: int
    event_type: str
    payload: str
    status: str
    attempts: int
    next_attempt_at: int
    lease_until: int | None
    last_error_code: str | None
    last_http_code: int | None
    created_at: int
    delivered_at: int | None

    def log_view(self) -> dict[str, object]:
        """Delivery-log entry: no payload body and no secrets."""
        return {
            "event_id": self.event_id,
            "account_id": self.account_id,
            "event_type": self.event_type,
            "status": self.status,
            "attempts": self.attempts,
            "last_http_code": self.last_http_code,
            "last_error_code": self.last_error_code,
            "next_attempt_at": self.next_attempt_at if self.status == PENDING else None,
            "created_at": self.created_at,
            "delivered_at": self.delivered_at,
        }


class BotPushStore:
    """Persist bot-push deliveries and account callback settings.

    A subclass with its own status names keeps its rows out of this dispatcher.
    """

    pending_status = PENDING
    leased_status = LEASED

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.bot_push_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.bot_push_store",
            immediate=True,
        )

    # ── Accounts ─────────────────────────────────────────────────

    def has_callback_account(self) -> bool:
        """Return whether any non-revoked account has a callback URL."""
        with self._session("has_bot_push_callback") as session:
            found = session.scalar(
                select(SqlChatAgentAccount.id)
                .where(
                    SqlChatAgentAccount.workspace_id == current_workspace_id(),
                    SqlChatAgentAccount.revoked_at.is_(None),
                    SqlChatAgentAccount.webhook_url != "",
                )
                .limit(1)
            )
            return found is not None

    def get_account(self, account_id: str) -> PushAccount | None:
        """Return the callback settings of *account_id*, revoked or not."""
        with self._session("get_bot_push_account") as session:
            row = _account_row(session, account_id)
            return None if row is None else _to_account(row)

    def set_callback(
        self,
        account_id: str,
        *,
        webhook_url: str,
        callback_type: str,
        callback_auth: str | None,
        push_events: Iterable[str] | None,
        also: Callable[[Session, bool], None] | None = None,
    ) -> bool:
        """Store the callback of a live account. ``callback_auth`` is ciphertext.

        A ``None`` ``callback_auth`` keeps the stored value for the same callback.

        :param also: Runs in the same transaction after the write; gets whether
            the URL or type changed. If it raises, nothing is stored.
        """
        events = None if push_events is None else json.dumps(sorted(set(push_events)))

        def _write(session: Session) -> bool:
            row = _account_row(session, account_id)
            if row is None or row.revoked_at is not None:
                return False
            changed = row.webhook_url != webhook_url or row.callback_type != callback_type
            if callback_auth is not None or changed:
                row.callback_auth = callback_auth
            row.webhook_url = webhook_url
            row.callback_type = callback_type
            row.push_events = events
            session.flush()
            if also is not None:
                also(session, changed)
            return True

        return run_write_transaction(self._session_immediate, "set_bot_push_callback", _write)

    def clear_callback(
        self, account_id: str, *, webhook_url: str, also: Callable[[Session], None]
    ) -> bool:
        """Remove the callback and its Bearer value, unless it changed from *webhook_url*.

        :param also: Runs in the same transaction. If it raises, nothing is cleared.
        """

        def _write(session: Session) -> bool:
            row = _account_row(session, account_id)
            if row is None or row.webhook_url != webhook_url:
                return False
            row.webhook_url = ""
            row.callback_type = None
            row.callback_auth = None
            session.flush()
            also(session)
            return True

        return run_write_transaction(self._session_immediate, "clear_bot_push_callback", _write)

    def prepare_account(self, account_id: str, *, push_events: Iterable[str]) -> int | None:
        """Give a new account its event list and first signing secret, before any callback.

        :returns: The secret version, or ``None`` when the account is not live.
        """
        events = json.dumps(sorted(set(push_events)))

        def _write(session: Session) -> int | None:
            row = _account_row(session, account_id)
            if row is None or row.revoked_at is not None:
                return None
            row.push_events = events
            row.push_secret_version = row.push_secret_version or 1
            session.flush()
            return row.push_secret_version

        return run_write_transaction(self._session_immediate, "prepare_bot_push_account", _write)

    def set_callback_auth(self, account_id: str, *, callback_url: str, callback_auth: str) -> bool:
        """Store ciphertext only for a live account with the authorized callback URL."""

        def _write(session: Session) -> bool:
            updated_id = session.execute(
                update(SqlChatAgentAccount)
                .where(
                    SqlChatAgentAccount.workspace_id == current_workspace_id(),
                    SqlChatAgentAccount.id == account_id,
                    SqlChatAgentAccount.revoked_at.is_(None),
                    SqlChatAgentAccount.webhook_url == callback_url,
                )
                .values(callback_auth=callback_auth)
                .returning(SqlChatAgentAccount.id)
            ).scalar_one_or_none()
            return updated_id is not None

        return run_write_transaction(self._session_immediate, "set_bot_push_callback_auth", _write)

    def issue_push_secret(self, account_id: str) -> int | None:
        """Set the first signing-secret version.

        :returns: The new version, or ``None`` when one was issued before or
            the account is not live. The caller shows the secret only on a version.
        """

        def _write(session: Session) -> int | None:
            row = _account_row(session, account_id)
            if row is None or row.revoked_at is not None or row.push_secret_version is not None:
                return None
            row.push_secret_version = 1
            session.flush()
            return 1

        return run_write_transaction(self._session_immediate, "issue_bot_push_secret", _write)

    def rotate_push_secret(self, account_id: str, *, now_us: int) -> int | None:
        """Advance the secret version and keep the old one for the overlap window.

        :returns: The new version, or ``None`` when the account is not live.
        """

        def _write(session: Session) -> int | None:
            row = _account_row(session, account_id)
            if row is None or row.revoked_at is not None:
                return None
            current = row.push_secret_version
            row.push_secret_previous_version = current
            row.push_secret_version = (current or 0) + 1
            row.push_secret_rotated_at = now_us if current is not None else None
            session.flush()
            return row.push_secret_version

        return run_write_transaction(self._session_immediate, "rotate_bot_push_secret", _write)

    # ── Outbox ───────────────────────────────────────────────────

    def enqueue(self, rows: Iterable[NewOutboxRow], *, now_us: int) -> list[str]:
        """Insert deliveries; an ``event_id`` already present is skipped.

        :returns: The event ids that were inserted.
        """
        pending = list(rows)
        if not pending:
            return []

        def _write(session: Session) -> list[str]:
            inserted: list[str] = []
            for item in pending:
                if _outbox_row(session, item.event_id) is not None:
                    continue
                sequence = session.execute(
                    select(func.coalesce(func.max(SqlChatAgentOutbox.sequence), 0)).where(
                        SqlChatAgentOutbox.workspace_id == current_workspace_id(),
                        SqlChatAgentOutbox.account_id == item.account_id,
                    )
                ).scalar_one()
                session.add(
                    SqlChatAgentOutbox(
                        event_id=item.event_id,
                        account_id=item.account_id,
                        sequence=int(sequence) + 1,
                        event_type=item.event_type,
                        payload=item.payload,
                        status=item.status,
                        attempts=0,
                        next_attempt_at=item.next_attempt_at,
                        lease_until=item.lease_until,
                        created_at=now_us,
                    )
                )
                session.flush()
                inserted.append(item.event_id)
            return inserted

        try:
            return run_write_transaction(self._session_immediate, "enqueue_bot_push", _write)
        except IntegrityError:
            # A concurrent insert of the same event id; that row is delivered once.
            return []

    def claim_batch(
        self,
        *,
        limit: int,
        now_us: int,
        lease_us: int,
        account_ids: Iterable[str] | None = None,
    ) -> list[OutboxRow]:
        """Lease due rows: pending and due, or leased with an expired lease.

        :param account_ids: Claim only rows of these accounts; ``None`` is any.
        """
        only_accounts = (
            () if account_ids is None else (SqlChatAgentOutbox.account_id.in_(list(account_ids)),)
        )

        def _write(session: Session) -> list[OutboxRow]:
            rows = (
                session.execute(
                    select(SqlChatAgentOutbox)
                    .where(
                        SqlChatAgentOutbox.workspace_id == current_workspace_id(),
                        *only_accounts,
                        or_(
                            (SqlChatAgentOutbox.status == self.pending_status)
                            & (SqlChatAgentOutbox.next_attempt_at <= now_us),
                            (SqlChatAgentOutbox.status == self.leased_status)
                            & (SqlChatAgentOutbox.lease_until < now_us),
                        ),
                    )
                    .order_by(SqlChatAgentOutbox.next_attempt_at.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
                .scalars()
                .all()
            )
            claimed: list[OutboxRow] = []
            for row in rows:
                row.status = self.leased_status
                row.lease_until = now_us + lease_us
                row.attempts = row.attempts + 1
                claimed.append(_to_outbox(row))
            session.flush()
            return claimed

        return run_write_transaction(self._session_immediate, "claim_bot_push_batch", _write)

    def lease_one(self, event_id: str, *, now_us: int, lease_us: int) -> OutboxRow | None:
        """Lease one pending row now, regardless of ``next_attempt_at``."""

        def _write(session: Session) -> OutboxRow | None:
            row = _outbox_row(session, event_id, lock=True)
            if row is None or row.status != self.pending_status:
                return None
            row.status = self.leased_status
            row.lease_until = now_us + lease_us
            row.attempts = row.attempts + 1
            session.flush()
            return _to_outbox(row)

        return run_write_transaction(self._session_immediate, "lease_bot_push_row", _write)

    def mark_delivered(self, lease: OutboxRow, *, http_code: int, now_us: int) -> bool:
        """Record a 2xx answer if this worker still holds the lease."""

        def _write(session: Session) -> bool:
            row = _leased_outbox_row(session, lease, self.leased_status)
            if row is None:
                return False
            row.status = DELIVERED
            row.lease_until = None
            row.last_http_code = http_code
            row.last_error_code = None
            row.delivered_at = now_us
            return True

        return run_write_transaction(self._session_immediate, "mark_bot_push_delivered", _write)

    def mark_failed(
        self,
        lease: OutboxRow,
        *,
        http_code: int | None,
        error_code: str,
        next_attempt_at: int,
        dead_letter: bool,
    ) -> bool:
        """Record a failed attempt; schedule the next one or dead-letter the row."""

        def _write(session: Session) -> bool:
            row = _leased_outbox_row(session, lease, self.leased_status)
            if row is None:
                return False
            row.status = DEAD_LETTER if dead_letter else self.pending_status
            row.lease_until = None
            row.last_http_code = http_code
            row.last_error_code = error_code[:64]
            row.next_attempt_at = next_attempt_at
            return True

        return run_write_transaction(self._session_immediate, "mark_bot_push_failed", _write)

    def retry(self, event_id: str, *, account_ids: Iterable[str] | None, now_us: int) -> bool:
        """Move a dead-lettered row back to pending with a fresh attempt budget.

        :param account_ids: Accounts the caller may act for; ``None`` is any.
        """
        allowed = None if account_ids is None else set(account_ids)

        def _write(session: Session) -> bool:
            row = _outbox_row(session, event_id)
            if row is None or (allowed is not None and row.account_id not in allowed):
                return False
            if row.status != DEAD_LETTER:
                return False
            row.status = PENDING
            row.attempts = 0
            row.next_attempt_at = now_us
            row.lease_until = None
            session.flush()
            return True

        return run_write_transaction(self._session_immediate, "retry_bot_push", _write)

    def get_row(self, event_id: str) -> OutboxRow | None:
        """Return one outbox row."""
        with self._session("get_bot_push_row") as session:
            row = _outbox_row(session, event_id)
            return None if row is None else _to_outbox(row)

    def list_deliveries(
        self,
        *,
        account_ids: Iterable[str] | None,
        limit: int = 100,
        event_type: str | None = None,
    ) -> list[OutboxRow]:
        """Newest deliveries first. ``account_ids=None`` lists every account."""
        with self._session("list_bot_push_deliveries") as session:
            stmt = select(SqlChatAgentOutbox).where(
                SqlChatAgentOutbox.workspace_id == current_workspace_id(),
                # MCP Events keeps its log and deliveries here under other names.
                SqlChatAgentOutbox.status.in_((PENDING, LEASED, DELIVERED, DEAD_LETTER)),
            )
            if account_ids is not None:
                ids = list(account_ids)
                if not ids:
                    return []
                stmt = stmt.where(SqlChatAgentOutbox.account_id.in_(ids))
            if event_type is not None:
                stmt = stmt.where(SqlChatAgentOutbox.event_type == event_type)
            rows = session.execute(
                stmt.order_by(
                    SqlChatAgentOutbox.created_at.desc(), SqlChatAgentOutbox.sequence.desc()
                ).limit(max(1, min(limit, 500)))
            ).scalars()
            return [_to_outbox(row) for row in rows]


def _account_row(session: Session, account_id: str) -> SqlChatAgentAccount | None:
    try:
        return session.execute(
            select(SqlChatAgentAccount).where(
                SqlChatAgentAccount.workspace_id == current_workspace_id(),
                SqlChatAgentAccount.id == account_id,
            )
        ).scalar_one_or_none()
    except ValueError:
        return None


def _outbox_row(
    session: Session, event_id: str, *, lock: bool = False
) -> SqlChatAgentOutbox | None:
    try:
        statement = select(SqlChatAgentOutbox).where(
            SqlChatAgentOutbox.workspace_id == current_workspace_id(),
            SqlChatAgentOutbox.event_id == event_id,
        )
        return session.execute(
            statement.with_for_update() if lock else statement
        ).scalar_one_or_none()
    except ValueError:
        return None


def _leased_outbox_row(
    session: Session, lease: OutboxRow, leased_status: str = LEASED
) -> SqlChatAgentOutbox | None:
    row = _outbox_row(session, lease.event_id, lock=True)
    if (
        row is None
        or row.status != leased_status
        or row.attempts != lease.attempts
        or row.lease_until != lease.lease_until
    ):
        return None
    return row


def _to_account(row: SqlChatAgentAccount) -> PushAccount:
    return PushAccount(
        account_id=row.id,
        handle=row.handle,
        owner_id=row.owner_id,
        principal_id=row.principal_id,
        webhook_url=row.webhook_url or "",
        callback_type=row.callback_type,
        callback_auth=row.callback_auth,
        push_events=decode_push_events(row.push_events),
        push_secret_version=row.push_secret_version,
        push_secret_previous_version=row.push_secret_previous_version,
        push_secret_rotated_at=row.push_secret_rotated_at,
        revoked=row.revoked_at is not None,
        project_ids=decode_project_ids(row.project_ids),
    )


def _to_outbox(row: SqlChatAgentOutbox) -> OutboxRow:
    return OutboxRow(
        event_id=row.event_id,
        account_id=row.account_id,
        sequence=row.sequence,
        event_type=row.event_type,
        payload=row.payload,
        status=row.status,
        attempts=row.attempts,
        next_attempt_at=row.next_attempt_at,
        lease_until=row.lease_until,
        last_error_code=row.last_error_code,
        last_http_code=row.last_http_code,
        created_at=row.created_at,
        delivered_at=row.delivered_at,
    )
