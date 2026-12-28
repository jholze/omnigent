"""SQL store for MCP Events: the replayable log, webhook subscriptions, and deliveries.

The log lives in ``chat_agent_outbox`` under synthetic account ids, one per
event name, with the status ``mcp_log`` that no dispatcher claims. A head row
holds the last sequence number. Every append locks it, so sequence order is
commit order and a reader that saw sequence N has seen everything before it.

A webhook delivery is an outbox row whose account id is the subscription id. It
is written in the transaction that appends the event, carries the event's
sequence, and is deleted once it is acknowledged or given up. Its own status
names keep it away from the bot-push dispatcher, also one on older code.
Times are epoch microseconds.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlChatAgentOutbox,
    SqlMcpEventSubscription,
    current_workspace_id,
)
from omnigent.db.utils import run_write_transaction
from omnigent.stores.bot_push_store import (
    BotPushStore,
    OutboxRow,
    _leased_outbox_row,
    _to_outbox,
)

LOG_STATUS = "mcp_log"
#: How long an event can be replayed.
RETENTION_US = 7 * 86_400 * 1_000_000
#: The most log rows one poll reads and one new subscription replays.
SCAN_LIMIT = 200
REPLAY_LIMIT = 500
#: More waiting deliveries than this become one gap notice.
MAX_WAITING = 1000
#: Appends between two prunes of the log.
_PRUNE_EVERY = 100
_NAMESPACE = uuid.UUID("5d0b7c0e-6a0f-4c1c-8a51-0f7d3c2b9e64")
_HEAD_TYPE = "mcp.log_head"
_GAP = "gap"


def _log_account(event_name: str) -> str:
    return uuid.uuid5(_NAMESPACE, f"log:{event_name}").hex


def log_event_id(event_name: str, dedupe_key: str) -> str:
    """Stable id of one event, so recording it twice keeps one entry."""
    return uuid.uuid5(_NAMESPACE, f"{current_workspace_id()}:{event_name}:{dedupe_key}").hex


def _head_id() -> str:
    return uuid.uuid5(_NAMESPACE, f"{current_workspace_id()}:head").hex


@dataclass(frozen=True)
class NewEvent:
    """One event to append.

    :param principal_id: The only principal that may see it, or ``None``.
    """

    event_id: str
    name: str
    project_id: str | None
    session_id: str | None
    data: Mapping[str, Any]
    principal_id: str | None = None


@dataclass(frozen=True)
class LoggedEvent:
    """One entry of the log."""

    sequence: int
    event_id: str
    name: str
    project_id: str | None
    session_id: str | None
    principal_id: str | None
    data: dict[str, Any]
    created_at: int


@dataclass(frozen=True)
class LogPage:
    """Entries after a cursor.

    :param cursor: Position after the page: its last entry, or the head.
    :param truncated: Entries after the caller's cursor are no longer there.
    :param more: The scan stopped at its limit.
    """

    events: list[LoggedEvent]
    cursor: int
    truncated: bool
    more: bool


@dataclass(frozen=True)
class Subscription:
    """One webhook subscription. The secrets are ciphertext."""

    id: str
    principal_id: str
    account_generation: str | None
    event_name: str
    url: str
    project_id: str | None
    session_id: str | None
    secret: str
    previous_secret: str | None
    secret_rotated_at: int | None
    refresh_before: int


@dataclass(frozen=True)
class SubscribeOutcome:
    """Result of an upsert; ``None`` in place of it means the quota is used up."""

    cursor: int
    truncated: bool


class McpEventStore(BotPushStore):
    """The event log and its webhook lane on top of the bot-push outbox."""

    pending_status = "mcp_pending"
    leased_status = "mcp_leased"

    # ── Log ──────────────────────────────────────────────────────

    def append(self, event: NewEvent, *, now_us: int, after_gap: bool = False) -> int | None:
        """Append *event* and queue it for every matching live subscription.

        :param after_gap: Events before this one were not recorded, so older
            cursors are told that something is missing.
        :returns: Its sequence, or ``None`` when it was recorded before.
        """

        def _write(session: Session) -> int | None:
            head = _lock_head(session, now_us)
            if after_gap:
                _mark_gap(session, head, now_us)
            if _exists(session, event.event_id):
                return None
            head.sequence += 1
            sequence = head.sequence
            payload = {
                "project_id": event.project_id,
                "session_id": event.session_id,
                "principal_id": event.principal_id,
                "data": dict(event.data),
            }
            session.add(
                _outbox(
                    event_id=event.event_id,
                    account_id=_log_account(event.name),
                    sequence=sequence,
                    event_type=event.name,
                    payload=payload,
                    status=LOG_STATUS,
                    now_us=now_us,
                )
            )
            logged = LoggedEvent(
                sequence=sequence,
                event_id=event.event_id,
                name=event.name,
                project_id=event.project_id,
                session_id=event.session_id,
                principal_id=event.principal_id,
                data=dict(event.data),
                created_at=now_us,
            )
            for subscription_id in _matching(session, logged, now_us):
                _queue(session, subscription_id, logged, now_us)
            if sequence % _PRUNE_EVERY == 0:
                _prune(session, head, now_us)
            return sequence

        return self._with_head("append_mcp_event", _write)

    def record_gap(self, *, now_us: int) -> None:
        """Note that events were missed, for cursors and live subscriptions."""

        def _write(session: Session) -> None:
            _mark_gap(session, _lock_head(session, now_us), now_us)

        self._with_head("record_mcp_event_gap", _write)

    def _with_head(self, name: str, write: Any) -> Any:
        try:
            return run_write_transaction(self._session_immediate, name, write)
        except IntegrityError:
            # Another writer created the head row, or this event, first.
            return run_write_transaction(self._session_immediate, name, write)

    def head(self) -> int:
        """The current end of the log."""
        with self._session("get_mcp_event_head") as session:
            return _read_head(session)[0]

    def read(
        self, name: str, *, after: int, max_age_us: int | None, now_us: int, limit: int
    ) -> LogPage:
        """Entries of *name* after a cursor, oldest first."""
        with self._session("read_mcp_events") as session:
            head, start, truncated = _start(session, name, after, max_age_us, now_us)
            rows = _log_rows(session, name, start, limit + 1)
            more = len(rows) > limit
            events = [_to_event(row) for row in rows[:limit]]
            last = events[-1].sequence if events else start
            cursor = last if more else max(head, last)
            return LogPage(events, cursor, truncated, more)

    # ── Subscriptions ────────────────────────────────────────────

    def get_subscription(self, subscription_id: str) -> Subscription | None:
        """One subscription, expired or not."""
        with self._session("get_mcp_event_subscription") as session:
            row = _subscription_row(session, subscription_id)
            return None if row is None else _to_subscription(row)

    def url_verified(self, principal_id: str, url: str, *, now_us: int) -> bool:
        """Whether *principal_id* has a live subscription for *url*.

        A subscription is stored only after its endpoint answered the handshake.
        """
        with self._session("check_mcp_event_url") as session:
            return (
                session.execute(
                    select(SqlMcpEventSubscription.id)
                    .where(
                        SqlMcpEventSubscription.workspace_id == current_workspace_id(),
                        SqlMcpEventSubscription.principal_id == principal_id,
                        SqlMcpEventSubscription.url == url,
                        SqlMcpEventSubscription.refresh_before > now_us,
                    )
                    .limit(1)
                ).first()
                is not None
            )

    def upsert_subscription(
        self,
        wanted: Subscription,
        *,
        rotated: bool,
        cursor: int | None,
        max_age_us: int | None,
        limit: int,
        now_us: int,
    ) -> SubscribeOutcome | None:
        """Create *wanted*, or refresh it when it is live.

        :param rotated: ``wanted.secret`` differs from the stored one, which
            keeps signing during the overlap.
        :param cursor: Where a new subscription starts; a live one ignores it.
        :param limit: The most live subscriptions one principal may hold.
        :returns: ``None`` when the principal is at *limit*.
        """

        def _write(session: Session) -> SubscribeOutcome | None:
            head = _lock_head(session, now_us)
            _lock_subscriptions(session, [wanted.id])
            row = _subscription_row(session, wanted.id)
            if row is not None and row.refresh_before > now_us:
                if rotated:
                    row.previous_secret = row.secret
                    row.secret_rotated_at = now_us
                    row.secret = wanted.secret
                row.refresh_before = wanted.refresh_before
                row.account_generation = wanted.account_generation
                return SubscribeOutcome(_watermark(session, wanted.id, head.sequence), False)
            _drop_expired(session, wanted.principal_id, now_us)
            if _live_count(session, wanted.principal_id) >= limit:
                return None
            session.add(
                SqlMcpEventSubscription(
                    id=wanted.id,
                    principal_id=wanted.principal_id,
                    account_generation=wanted.account_generation,
                    event_name=wanted.event_name,
                    url=wanted.url,
                    project_id=wanted.project_id,
                    session_id=wanted.session_id,
                    secret=wanted.secret,
                    refresh_before=wanted.refresh_before,
                    created_at=now_us,
                )
            )
            if cursor is None:
                return SubscribeOutcome(head.sequence, False)
            _head, start, truncated = _start(
                session, wanted.event_name, cursor, max_age_us, now_us
            )
            rows = _log_rows(session, wanted.event_name, start, REPLAY_LIMIT + 1, newest=True)
            if len(rows) > REPLAY_LIMIT:
                rows, truncated = rows[1:], True
            for item in rows:
                event = _to_event(item)
                if _wants(wanted, event):
                    _queue(session, wanted.id, event, now_us)
            return SubscribeOutcome(_watermark(session, wanted.id, head.sequence), truncated)

        return self._with_head("upsert_mcp_event_subscription", _write)

    def delete_subscription(self, subscription_id: str) -> bool:
        """Remove a subscription and its queued deliveries."""

        def _write(session: Session) -> bool:
            row = _subscription_row(session, subscription_id)
            _delete_subscriptions(session, [subscription_id])
            return row is not None

        return run_write_transaction(
            self._session_immediate, "delete_mcp_event_subscription", _write
        )

    # ── Deliveries ───────────────────────────────────────────────

    def claim_due(
        self, *, limit: int, per_principal: int, now_us: int, lease_us: int
    ) -> list[OutboxRow]:
        """Lease the oldest due delivery of up to *limit* subscriptions.

        A subscription with a delivery under way, or waiting to reach its endpoint
        again, is left out. Principals with the fewest deliveries under way go first.

        :param per_principal: The most deliveries one principal has under way.
        """
        row, owner = SqlChatAgentOutbox, SqlMcpEventSubscription
        # The sum keeps SQLite off the workspace index, which would read the whole log;
        # the status index holds only the open deliveries.
        here = row.workspace_id + 0 == current_workspace_id()
        due = or_(
            (row.status == self.pending_status) & (row.next_attempt_at <= now_us),
            (row.status == self.leased_status) & (row.lease_until < now_us),
        )
        owned = (owner.workspace_id == row.workspace_id) & (owner.id == row.account_id)

        def _write(session: Session) -> list[OutboxRow]:
            waiting = session.execute(
                select(
                    row.account_id,
                    owner.principal_id,
                    func.min(row.next_attempt_at).label("since"),
                    func.count().label("rows"),
                )
                .outerjoin(owner, owned)
                .where(here, due)
                .group_by(row.account_id, owner.principal_id)
            ).all()
            if not waiting:
                return []
            under_way = session.execute(
                select(row.account_id, owner.principal_id)
                .outerjoin(owner, owned)
                .where(here, row.status == self.leased_status, row.lease_until >= now_us)
            ).all()
            unreachable = session.execute(
                select(row.account_id).where(
                    here,
                    row.status == self.pending_status,
                    row.next_attempt_at > now_us,
                    row.attempts > 0,
                    row.last_http_code.is_(None),
                )
            ).scalars()
            skip = {item.account_id for item in under_way} | set(unreachable)
            running = Counter(item.principal_id for item in under_way)
            ready = [item for item in waiting if item.account_id not in skip]
            claimed: list[OutboxRow] = []
            while ready and len(claimed) < limit:
                item = min(ready, key=lambda each: (running[each.principal_id], each.since))
                if running[item.principal_id] >= per_principal:
                    break
                ready.remove(item)
                if not _claimable(session, item.account_id, now_us):
                    continue
                if item.rows > MAX_WAITING:
                    _collapse(session, item.account_id, now_us)
                found = session.execute(
                    select(row)
                    .where(here, due, row.account_id == item.account_id)
                    .order_by(row.sequence)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                ).scalar_one_or_none()
                if found is None:
                    continue
                found.status = self.leased_status
                found.lease_until = now_us + lease_us
                found.attempts = found.attempts + 1
                running[item.principal_id] += 1
                claimed.append(_to_outbox(found))
            session.flush()
            return claimed

        return run_write_transaction(self._session_immediate, "claim_mcp_events", _write)

    def give_up_endpoint(self, lease: OutboxRow, *, now_us: int) -> bool:
        """Replace a delivery and all that wait behind it by one gap notice."""

        def _write(session: Session) -> bool:
            _lock_subscriptions(session, [lease.account_id])
            row = _leased_outbox_row(session, lease, self.leased_status)
            if row is None:
                return False
            row.status = self.pending_status
            session.flush()
            _collapse(session, lease.account_id, now_us)
            return True

        return run_write_transaction(self._session_immediate, "give_up_mcp_endpoint", _write)

    def watermark(self, subscription_id: str, sequence: int) -> int:
        """Up to where everything is settled once the delivery at *sequence* is."""
        with self._session("get_mcp_event_watermark") as session:
            return _watermark(session, subscription_id, sequence, before=sequence)

    def settle(self, lease: OutboxRow) -> bool:
        """Delete a delivery that was acknowledged or given up."""

        def _write(session: Session) -> bool:
            row = _leased_outbox_row(session, lease, self.leased_status)
            if row is None:
                return False
            session.delete(row)
            return True

        return run_write_transaction(self._session_immediate, "settle_mcp_event", _write)


def _outbox(
    *,
    event_id: str,
    account_id: str,
    sequence: int,
    event_type: str,
    payload: Mapping[str, Any],
    status: str,
    now_us: int,
) -> SqlChatAgentOutbox:
    return SqlChatAgentOutbox(
        event_id=event_id,
        account_id=account_id,
        sequence=sequence,
        event_type=event_type,
        payload=json.dumps(payload, separators=(",", ":"), default=str),
        status=status,
        attempts=0,
        next_attempt_at=now_us,
        created_at=now_us,
    )


def _exists(session: Session, event_id: str) -> bool:
    return (
        session.execute(
            select(SqlChatAgentOutbox.sequence).where(
                SqlChatAgentOutbox.workspace_id == current_workspace_id(),
                SqlChatAgentOutbox.event_id == event_id,
            )
        ).first()
        is not None
    )


def _lock_head(session: Session, now_us: int) -> SqlChatAgentOutbox:
    """Lock the head row, creating it for the first event of a workspace."""
    head = session.execute(
        select(SqlChatAgentOutbox)
        .where(
            SqlChatAgentOutbox.workspace_id == current_workspace_id(),
            SqlChatAgentOutbox.event_id == _head_id(),
        )
        .with_for_update()
    ).scalar_one_or_none()
    if head is None:
        head = _outbox(
            event_id=_head_id(),
            account_id=_head_id(),
            sequence=0,
            event_type=_HEAD_TYPE,
            payload={"floor": 0},
            status=LOG_STATUS,
            now_us=now_us,
        )
        session.add(head)
        session.flush()
    return head


def _read_head(session: Session) -> tuple[int, int, int]:
    """``(last sequence, last pruned sequence, last gap)``."""
    row = session.execute(
        select(SqlChatAgentOutbox.sequence, SqlChatAgentOutbox.payload).where(
            SqlChatAgentOutbox.workspace_id == current_workspace_id(),
            SqlChatAgentOutbox.event_id == _head_id(),
        )
    ).first()
    if row is None:
        return 0, 0, 0
    notes = json.loads(row.payload)
    return int(row.sequence), int(notes.get("floor", 0)), int(notes.get(_GAP, 0))


def _note(head: SqlChatAgentOutbox, key: str, value: int) -> None:
    head.payload = json.dumps({**json.loads(head.payload), key: value}, separators=(",", ":"))


def _mark_gap(session: Session, head: SqlChatAgentOutbox, now_us: int) -> None:
    """Take a sequence for the gap and tell every live subscription."""
    head.sequence += 1
    _note(head, _GAP, head.sequence)
    live = session.execute(
        select(SqlMcpEventSubscription.id, SqlMcpEventSubscription.event_name).where(
            SqlMcpEventSubscription.workspace_id == current_workspace_id(),
            SqlMcpEventSubscription.refresh_before > now_us,
        )
    ).all()
    for subscription_id, event_name in live:
        _queue_gap(session, subscription_id, event_name, head.sequence, now_us)


def _queue_gap(
    session: Session, subscription_id: str, event_name: str, sequence: int, now_us: int
) -> None:
    session.add(
        _outbox(
            event_id=uuid.uuid4().hex,
            account_id=subscription_id,
            sequence=sequence,
            event_type=event_name,
            payload={"message_id": f"msg_gap_{secrets.token_hex(16)}", _GAP: True},
            status=McpEventStore.pending_status,
            now_us=now_us,
        )
    )


def _claimable(session: Session, subscription_id: str, now_us: int) -> bool:
    """Lock the subscription and check that no other server delivers to it by now."""
    locked = session.execute(
        select(SqlMcpEventSubscription.id)
        .where(
            SqlMcpEventSubscription.workspace_id == current_workspace_id(),
            SqlMcpEventSubscription.id == subscription_id,
        )
        .with_for_update(skip_locked=True)
    ).first()
    if locked is None:
        # Held by another claim, or removed: then its leftover rows are still taken.
        return _subscription_row(session, subscription_id) is None
    return (
        session.execute(
            select(SqlChatAgentOutbox.event_id)
            .where(
                SqlChatAgentOutbox.workspace_id == current_workspace_id(),
                SqlChatAgentOutbox.account_id == subscription_id,
                SqlChatAgentOutbox.status == McpEventStore.leased_status,
                SqlChatAgentOutbox.lease_until >= now_us,
            )
            .limit(1)
        ).first()
        is None
    )


def _collapse(session: Session, subscription_id: str, now_us: int) -> None:
    """Replace the waiting deliveries by a gap notice in front of them.

    The events stay in the log, so polling from the notice's cursor returns them.
    """
    waiting = (
        SqlChatAgentOutbox.workspace_id == current_workspace_id(),
        SqlChatAgentOutbox.account_id == subscription_id,
        SqlChatAgentOutbox.status == McpEventStore.pending_status,
    )
    first = session.execute(
        select(SqlChatAgentOutbox.sequence, SqlChatAgentOutbox.payload)
        .where(*waiting)
        .order_by(SqlChatAgentOutbox.sequence)
        .limit(1)
    ).first()
    subscription = _subscription_row(session, subscription_id)
    session.execute(delete(SqlChatAgentOutbox).where(*waiting))
    if first is not None and subscription is not None:
        # An earlier notice already stands in front of the events it replaced.
        position = first.sequence if json.loads(first.payload).get(_GAP) else first.sequence - 1
        _queue_gap(session, subscription_id, subscription.event_name, position, now_us)


def _start(
    session: Session, name: str, after: int, max_age_us: int | None, now_us: int
) -> tuple[int, int, bool]:
    """``(head, first position to read after, truncated)`` for a caller's cursor."""
    head, floor, gap = _read_head(session)
    if after > head:
        # The log was reset, for example by a restored database.
        return head, head, True
    start = max(after, floor)
    truncated = after < max(floor, gap)
    if max_age_us is not None:
        too_old = session.execute(
            select(func.max(SqlChatAgentOutbox.sequence)).where(
                SqlChatAgentOutbox.workspace_id == current_workspace_id(),
                SqlChatAgentOutbox.account_id == _log_account(name),
                SqlChatAgentOutbox.sequence > start,
                SqlChatAgentOutbox.created_at < now_us - max_age_us,
            )
        ).scalar_one()
        if too_old is not None:
            start, truncated = int(too_old), True
    return head, start, truncated


def _log_rows(
    session: Session, name: str, after: int, limit: int, *, newest: bool = False
) -> list[SqlChatAgentOutbox]:
    """Log rows of *name* after a position, ascending; *newest* keeps the latest ones."""
    order = SqlChatAgentOutbox.sequence
    rows = list(
        session.execute(
            select(SqlChatAgentOutbox)
            .where(
                SqlChatAgentOutbox.workspace_id == current_workspace_id(),
                SqlChatAgentOutbox.account_id == _log_account(name),
                SqlChatAgentOutbox.sequence > after,
            )
            .order_by(order.desc() if newest else order.asc())
            .limit(limit)
        ).scalars()
    )
    return rows[::-1] if newest else rows


def _prune(session: Session, head: SqlChatAgentOutbox, now_us: int) -> None:
    """Delete log entries past their retention and move the floor behind them."""
    in_log = (
        SqlChatAgentOutbox.workspace_id == current_workspace_id(),
        SqlChatAgentOutbox.status == LOG_STATUS,
        # A log entry is never due, so this is its creation time, which has an index.
        SqlChatAgentOutbox.next_attempt_at < now_us - RETENTION_US,
        SqlChatAgentOutbox.event_id != _head_id(),
    )
    floor = session.execute(
        select(func.max(SqlChatAgentOutbox.sequence)).where(*in_log)
    ).scalar_one()
    if floor is not None:
        session.execute(
            delete(SqlChatAgentOutbox).where(*in_log, SqlChatAgentOutbox.sequence <= floor)
        )
        _note(head, "floor", int(floor))
    _drop_expired(session, None, now_us)


def _to_event(row: SqlChatAgentOutbox) -> LoggedEvent:
    payload = json.loads(row.payload)
    return LoggedEvent(
        sequence=row.sequence,
        event_id=row.event_id,
        name=row.event_type,
        project_id=payload["project_id"],
        session_id=payload["session_id"],
        principal_id=payload["principal_id"],
        data=payload["data"],
        created_at=row.created_at,
    )


def queued_event(row: OutboxRow) -> LoggedEvent | None:
    """The event of a queued delivery, or ``None`` for a gap notice."""
    payload = json.loads(row.payload)
    if payload.get(_GAP):
        return None
    return LoggedEvent(sequence=row.sequence, name=row.event_type, **payload["event"])


def _queue(session: Session, subscription_id: str, event: LoggedEvent, now_us: int) -> None:
    session.add(
        _outbox(
            event_id=uuid.uuid4().hex,
            account_id=subscription_id,
            sequence=event.sequence,
            event_type=event.name,
            payload={
                # Kept across retries, and unrelated to the event id.
                "message_id": f"msg_{secrets.token_hex(16)}",
                "event": {
                    "event_id": event.event_id,
                    "project_id": event.project_id,
                    "session_id": event.session_id,
                    "principal_id": event.principal_id,
                    "data": event.data,
                    "created_at": event.created_at,
                },
            },
            status=McpEventStore.pending_status,
            now_us=now_us,
        )
    )


def _matching(session: Session, event: LoggedEvent, now_us: int) -> list[str]:
    """Live subscriptions whose arguments match *event*. Access is checked at delivery."""
    table = SqlMcpEventSubscription
    statement = select(table.id).where(
        table.workspace_id == current_workspace_id(),
        table.event_name == event.name,
        table.refresh_before > now_us,
        or_(table.project_id.is_(None), table.project_id == event.project_id),
        or_(table.session_id.is_(None), table.session_id == event.session_id),
    )
    if event.principal_id is not None:
        statement = statement.where(table.principal_id == event.principal_id)
    return list(session.execute(statement).scalars())


def _wants(subscription: Subscription, event: LoggedEvent) -> bool:
    return (
        subscription.project_id in (None, event.project_id)
        and subscription.session_id in (None, event.session_id)
        and event.principal_id in (None, subscription.principal_id)
    )


def _watermark(
    session: Session, subscription_id: str, settled: int, *, before: int | None = None
) -> int:
    """*settled*, or the position in front of the oldest delivery still open.

    A notice that replaced the first event of the log stands at 0 itself.
    """
    statement = select(func.min(SqlChatAgentOutbox.sequence)).where(
        SqlChatAgentOutbox.workspace_id == current_workspace_id(),
        SqlChatAgentOutbox.account_id == subscription_id,
    )
    if before is not None:
        statement = statement.where(SqlChatAgentOutbox.sequence < before)
    oldest = session.execute(statement).scalar_one()
    return settled if oldest is None else min(settled, max(0, int(oldest) - 1))


def _subscription_row(session: Session, subscription_id: str) -> SqlMcpEventSubscription | None:
    return session.execute(
        select(SqlMcpEventSubscription).where(
            SqlMcpEventSubscription.workspace_id == current_workspace_id(),
            SqlMcpEventSubscription.id == subscription_id,
        )
    ).scalar_one_or_none()


def _live_count(session: Session, principal_id: str) -> int:
    return session.execute(
        select(func.count())
        .select_from(SqlMcpEventSubscription)
        .where(
            SqlMcpEventSubscription.workspace_id == current_workspace_id(),
            SqlMcpEventSubscription.principal_id == principal_id,
        )
    ).scalar_one()


def _drop_expired(session: Session, principal_id: str | None, now_us: int) -> None:
    statement = select(SqlMcpEventSubscription.id).where(
        SqlMcpEventSubscription.workspace_id == current_workspace_id(),
        SqlMcpEventSubscription.refresh_before <= now_us,
    )
    if principal_id is not None:
        statement = statement.where(SqlMcpEventSubscription.principal_id == principal_id)
    _delete_subscriptions(session, list(session.execute(statement).scalars()))


def _lock_subscriptions(session: Session, ids: list[str]) -> None:
    """Take this lock before those of the deliveries, so that writers cannot deadlock."""
    session.execute(
        select(SqlMcpEventSubscription.id)
        .where(
            SqlMcpEventSubscription.workspace_id == current_workspace_id(),
            SqlMcpEventSubscription.id.in_(ids),
        )
        .order_by(SqlMcpEventSubscription.id)
        .with_for_update()
    ).all()


def _delete_subscriptions(session: Session, ids: list[str]) -> None:
    if not ids:
        return
    _lock_subscriptions(session, ids)
    session.execute(
        delete(SqlChatAgentOutbox).where(
            SqlChatAgentOutbox.workspace_id == current_workspace_id(),
            SqlChatAgentOutbox.account_id.in_(ids),
        )
    )
    session.execute(
        delete(SqlMcpEventSubscription).where(
            SqlMcpEventSubscription.workspace_id == current_workspace_id(),
            SqlMcpEventSubscription.id.in_(ids),
        )
    )


def _to_subscription(row: SqlMcpEventSubscription) -> Subscription:
    return Subscription(
        id=row.id,
        principal_id=row.principal_id,
        account_generation=row.account_generation,
        event_name=row.event_name,
        url=row.url,
        project_id=row.project_id,
        session_id=row.session_id,
        secret=row.secret,
        previous_secret=row.previous_secret,
        secret_rotated_at=row.secret_rotated_at,
        refresh_before=row.refresh_before,
    )
