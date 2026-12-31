"""SQL store for ``/mcp`` friction signals: failed calls, unconfirmed dry runs, feedback.

Callers pass text that is already redacted and capped; this store adds no
argument values of its own.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlMcpToolSignal, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)

KIND_CALL_ERROR = "call_error"
KIND_DRY_RUN_ONLY = "dry_run_only"
KIND_FEEDBACK = "feedback"
KIND_DIGEST_DELIVERED = "digest_delivered"
SIGNAL_KINDS = (KIND_CALL_ERROR, KIND_DRY_RUN_ONLY, KIND_FEEDBACK)

# ``tool`` of a delivery marker: the whole digest, or one target that is already done.
PART_ALL = "-"
PART_SPACE = "space"

SOURCE_MCP_HTTP = "mcp_http"
SOURCE_SYS_TOOL = "sys_tool"
SOURCE_SERVER = "server"

# Bounds one digest read; a few bots produce far fewer rows a week.
MAX_SIGNALS_READ = 5000


@dataclass(frozen=True)
class McpSignal:
    """One stored signal. Text fields are redacted before they get here."""

    kind: str
    source: str
    tool: str
    principal_kind: str
    owner_key: str
    fingerprint: str
    created_at: int
    error_code: str | None = None
    error_template: str | None = None
    arg_keys: str | None = None
    intent: str | None = None
    severity: str | None = None
    tried: str | None = None
    happened: str | None = None
    suggestion: str | None = None
    account_id: str | None = None
    session_id: str | None = None
    id: str = ""


class McpSignalStore:
    """Persist and read ``mcp_tool_signals`` rows."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.mcp_signal_store"
        )

        self._feedback_session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.mcp_signal_store", immediate=True
        )

    def record(self, signal: McpSignal) -> str:
        """Insert *signal* and return its id."""
        signal_id = signal.id or uuid.uuid4().hex

        def _write(session: Session) -> str:
            session.add(_to_row(signal, signal_id))
            return signal_id

        return run_write_transaction(self._session, "record_mcp_signal", _write)

    def record_feedback(self, signal: McpSignal, limit: int) -> str | None:
        """Return the original receipt on retry, or None when the daily quota is full."""
        signal_id = signal.id or uuid.uuid4().hex
        principal = (signal.principal_kind, signal.owner_key, signal.account_id)

        def write(session: Session) -> str | None:
            # SQLite already holds the immediate write lock. Other engines serialize on
            # a transient unique key even for principals without an account row.
            if self._engine.dialect.name != "sqlite":
                lock_id = uuid.uuid5(
                    uuid.NAMESPACE_URL, "feedback-lock:" + json.dumps(principal)
                ).hex
                lock = _to_row(signal, lock_id)
                session.add(lock)
                session.flush()
                session.delete(lock)
                session.flush()
            if (
                signal.id
                and session.get(SqlMcpToolSignal, (current_workspace_id(), signal.id)) is not None
            ):
                return signal.id
            if self._count_feedback(session, *principal, signal.created_at - 86_400) >= limit:
                return None
            session.add(_to_row(signal, signal_id))
            return signal_id

        return run_write_transaction(self._feedback_session, "record_feedback", write)

    def count_feedback_since(
        self, principal_kind: str, owner_key: str, account_id: str | None, since: int
    ) -> int:
        """Feedback rows one principal wrote at or after *since* (daily cap)."""
        with self._session("count_mcp_feedback") as session:
            return self._count_feedback(session, principal_kind, owner_key, account_id, since)

    @staticmethod
    def _count_feedback(
        session: Session, principal_kind: str, owner_key: str, account_id: str | None, since: int
    ) -> int:
        statement = select(func.count()).where(
            SqlMcpToolSignal.workspace_id == current_workspace_id(),
            SqlMcpToolSignal.kind == KIND_FEEDBACK,
            SqlMcpToolSignal.owner_key == owner_key,
            SqlMcpToolSignal.principal_kind == principal_kind,
            SqlMcpToolSignal.created_at >= since,
        )
        if account_id is None:
            statement = statement.where(SqlMcpToolSignal.account_id.is_(None))
        else:
            statement = statement.where(SqlMcpToolSignal.account_id == account_id)
        return int(session.execute(statement).scalar_one())

    def list_since(
        self, owner_key: str, since: int, *, account_id: str | None = None
    ) -> list[McpSignal]:
        """Signals (not delivery markers) for *owner_key* at or after *since*, newest first.

        :param account_id: Only that agent account's signals; ``None`` reads them all.
        """
        with self._session("list_mcp_signals_for_digest") as session:
            statement = select(SqlMcpToolSignal).where(
                SqlMcpToolSignal.workspace_id == current_workspace_id(),
                SqlMcpToolSignal.owner_key == owner_key,
                SqlMcpToolSignal.created_at >= since,
                SqlMcpToolSignal.kind.in_(SIGNAL_KINDS),
            )
            if account_id is not None:
                statement = statement.where(SqlMcpToolSignal.account_id == account_id)
            rows = session.execute(
                statement.order_by(SqlMcpToolSignal.created_at.desc()).limit(MAX_SIGNALS_READ)
            ).scalars()
            return [_to_signal(row) for row in rows]

    def owners_since(self, since: int) -> list[str]:
        """Owners with at least one signal at or after *since*."""
        with self._session("list_mcp_signal_owners") as session:
            rows = session.execute(
                select(SqlMcpToolSignal.owner_key)
                .where(
                    SqlMcpToolSignal.workspace_id == current_workspace_id(),
                    SqlMcpToolSignal.created_at >= since,
                    SqlMcpToolSignal.kind.in_(SIGNAL_KINDS),
                )
                .distinct()
            ).scalars()
            return sorted(rows)

    def last_delivery(self, owner_key: str) -> int | None:
        """When the last digest for *owner_key* was delivered, if ever."""
        with self._session("get_mcp_digest_last_delivery") as session:
            return session.execute(
                select(func.max(SqlMcpToolSignal.created_at)).where(
                    SqlMcpToolSignal.workspace_id == current_workspace_id(),
                    SqlMcpToolSignal.owner_key == owner_key,
                    SqlMcpToolSignal.kind == KIND_DIGEST_DELIVERED,
                    SqlMcpToolSignal.tool == PART_ALL,
                )
            ).scalar_one_or_none()

    def has_delivery(self, owner_key: str, period: str, part: str) -> bool:
        """Whether *part* of the digest for *period* is marked as delivered."""
        with self._session("get_mcp_digest_delivery_part") as session:
            row = session.get(
                SqlMcpToolSignal,
                (current_workspace_id(), _marker_id(owner_key, period, part)),
            )
            return row is not None

    def claim_delivery(
        self, owner_key: str, period: str, now: int, *, part: str = PART_ALL
    ) -> str | None:
        """Insert the delivery marker for *owner_key* and *period* (e.g. ``2026-W50``).

        The id is derived from both, so only one process wins a period; the loser gets
        ``None``. Call :meth:`release_delivery` when the delivery then fails.

        :param part: One target only; such a marker does not count as the delivery.
        """
        marker_id = _marker_id(owner_key, period, part)
        try:
            self.record(
                McpSignal(
                    id=marker_id,
                    kind=KIND_DIGEST_DELIVERED,
                    source=SOURCE_SERVER,
                    tool=part,
                    principal_kind="server",
                    owner_key=owner_key,
                    fingerprint=period,
                    created_at=now,
                )
            )
        except IntegrityError:
            return None
        return marker_id

    def release_delivery(self, marker_id: str) -> None:
        """Remove a claimed marker so the next pass retries the delivery."""

        def _write(session: Session) -> None:
            session.execute(
                delete(SqlMcpToolSignal).where(
                    SqlMcpToolSignal.workspace_id == current_workspace_id(),
                    SqlMcpToolSignal.id == marker_id,
                )
            )

        run_write_transaction(self._session, "release_mcp_digest_delivery", _write)

    def prune(self, before: int) -> int:
        """Delete rows older than *before*; returns how many were removed."""

        def _write(session: Session) -> int:
            result = session.execute(
                delete(SqlMcpToolSignal).where(
                    SqlMcpToolSignal.workspace_id == current_workspace_id(),
                    SqlMcpToolSignal.created_at < before,
                )
            )
            return int(getattr(result, "rowcount", 0) or 0)

        return run_write_transaction(self._session, "prune_mcp_signals", _write)


def _marker_id(owner_key: str, period: str, part: str) -> str:
    suffix = "" if part == PART_ALL else f":{part}"
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"omnigent:mcp-digest:{current_workspace_id()}:{owner_key}:{period}{suffix}",
    ).hex


def _to_row(signal: McpSignal, signal_id: str) -> SqlMcpToolSignal:
    return SqlMcpToolSignal(
        id=signal_id,
        created_at=signal.created_at,
        kind=signal.kind,
        source=signal.source,
        tool=signal.tool,
        error_code=signal.error_code,
        error_template=signal.error_template,
        arg_keys=signal.arg_keys,
        intent=signal.intent,
        severity=signal.severity,
        tried=signal.tried,
        happened=signal.happened,
        suggestion=signal.suggestion,
        principal_kind=signal.principal_kind,
        account_id=signal.account_id,
        owner_key=signal.owner_key,
        session_id=signal.session_id,
        fingerprint=signal.fingerprint,
    )


def _to_signal(row: SqlMcpToolSignal) -> McpSignal:
    return McpSignal(
        id=row.id,
        kind=row.kind,
        source=row.source,
        tool=row.tool,
        principal_kind=row.principal_kind,
        owner_key=row.owner_key,
        fingerprint=row.fingerprint,
        created_at=row.created_at,
        error_code=row.error_code,
        error_template=row.error_template,
        arg_keys=row.arg_keys,
        intent=row.intent,
        severity=row.severity,
        tried=row.tried,
        happened=row.happened,
        suggestion=row.suggestion,
        account_id=row.account_id,
        session_id=row.session_id,
    )
