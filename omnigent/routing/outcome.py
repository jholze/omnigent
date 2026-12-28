"""Durable outcome storage for routing decisions.

An ``outcome`` record is created the first time one of these events arrives for
a session that has a ``routing_decision`` item:

* a ``ci_run`` session event reaching a final status;
* a successful ``submit_review_verdict`` call; or
* the session ending.

Later events for the same session update the same record.  ``quality`` is
re-derived on every update so it reflects the most complete information
available.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

if TYPE_CHECKING:
    from omnigent.db.db_models import SqlRoutingOutcome

_logger = logging.getLogger(__name__)

# Valid ci_result values
CI_FINAL_STATUSES: frozenset[str] = frozenset({"passed", "failed", "error", "cancelled"})
# A successful command with no pytest counts, such as a web test or lint run.
_CI_RESULT_ALIASES: dict[str, str] = {"no_tests": "passed"}
CI_RESULT_UNKNOWN = "unknown"
REVIEW_RESULT_UNKNOWN = "unknown"
QUALITY_UNKNOWN = "unknown"
QUALITY_PASS = "pass"
QUALITY_FAIL = "fail"


def compute_quality(ci_result: str, review_result: str) -> str:
    """Derive the quality label from CI and review results.

    ``fail`` if ``ci_result`` is ``failed`` or ``error``, or ``review_result``
    is ``failed``.  ``pass`` if at least one is known and none failed and
    ``ci_result`` is not ``cancelled``.  Otherwise ``unknown``.

    :param ci_result: One of passed/failed/error/cancelled/unknown.
    :param review_result: One of passed/failed/unknown.
    :returns: ``pass``, ``fail``, or ``unknown``.
    """
    if ci_result in {"failed", "error"} or review_result == "failed":
        return QUALITY_FAIL
    ci_known = ci_result in {"passed", "failed", "error", "cancelled"}
    review_known = review_result in {"passed", "failed"}
    if (ci_known or review_known) and ci_result != "cancelled":
        return QUALITY_PASS
    return QUALITY_UNKNOWN


def _make_id() -> str:
    return uuid.uuid4().hex


def _now_epoch() -> int:
    return int(time.time())


def latest_routing_decision_for_session(
    session_id: str,
    conversation_store: Any,
) -> tuple[str, str, str, float | None] | None:
    """Find the latest routing_decision item for *session_id* at or before now.

    Returns ``(decision_id, harness, model, cost_at_decision_usd)`` or
    ``None`` when no routing decision exists for the session.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store that can list conversation items.
    :returns: Tuple of fields from the latest routing decision, or None.
    """
    try:
        items = conversation_store.list_items(session_id, type="routing_decision", order="desc")
    except Exception:
        _logger.exception(
            "outcome: could not list routing_decision items for session=%s", session_id
        )
        return None

    item_list = items.data if hasattr(items, "data") else items
    for item in item_list:
        data = item.data if hasattr(item, "data") else {}
        if isinstance(data, dict):
            if data.get("applied") is False:
                continue
            decision_id = data.get("decision_id")
            harness = data.get("harness") or "unknown"
            model = data.get("model") or "unknown"
            cost_at = data.get("cost_at_decision_usd")
        else:
            if getattr(data, "applied", None) is False:
                continue
            decision_id = getattr(data, "decision_id", None)
            harness = getattr(data, "harness", None) or "unknown"
            model = getattr(data, "model", None) or "unknown"
            cost_at = getattr(data, "cost_at_decision_usd", None)

        if decision_id and isinstance(decision_id, str):
            return decision_id, harness, model, cost_at

    return None


def get_outcome_for_session(
    session_id: str,
    db_session: Any,
) -> SqlRoutingOutcome | None:
    """Return the most recent outcome record for *session_id*, or None.

    :param session_id: Session/conversation identifier.
    :param db_session: SQLAlchemy session.
    :returns: Existing outcome row or None.
    """
    from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

    workspace_id = current_workspace_id()
    return (
        db_session.query(SqlRoutingOutcome)
        .filter(
            SqlRoutingOutcome.workspace_id == workspace_id,
            SqlRoutingOutcome.session_id == session_id,
        )
        .order_by(SqlRoutingOutcome.recorded_at.desc())
        .first()
    )


def get_outcome_by_decision_id(
    decision_id: str,
    db_session: Any,
) -> SqlRoutingOutcome | None:
    """Return the outcome record matching *decision_id*, or None.

    :param decision_id: Decision identifier from routing_decision item.
    :param db_session: SQLAlchemy session.
    :returns: Existing outcome row or None.
    """
    from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

    workspace_id = current_workspace_id()
    return (
        db_session.query(SqlRoutingOutcome)
        .filter(
            SqlRoutingOutcome.workspace_id == workspace_id,
            SqlRoutingOutcome.decision_id == decision_id,
        )
        .first()
    )


def _create_or_get_outcome(
    session_id: str,
    decision_id: str,
    harness: str,
    model: str,
    cost_at_decision_usd: float | None,
    current_cost_usd: float | None,
    db_session: Any,
) -> SqlRoutingOutcome:
    """Create the outcome record for *session_id* if it does not yet exist.

    Returns the existing or newly created row.
    """
    from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

    workspace_id = current_workspace_id()
    existing = get_outcome_by_decision_id(decision_id, db_session)
    if existing is not None:
        return existing

    cost_usd: float | None = None
    if current_cost_usd is not None and cost_at_decision_usd is not None:
        cost_usd = max(0.0, current_cost_usd - cost_at_decision_usd)

    row = SqlRoutingOutcome(
        workspace_id=workspace_id,
        id=_make_id(),
        decision_id=decision_id,
        session_id=session_id,
        harness=harness,
        model=model,
        ci_result=CI_RESULT_UNKNOWN,
        review_result=REVIEW_RESULT_UNKNOWN,
        rework_count=0,
        cost_usd=cost_usd,
        cost_at_decision_usd=cost_at_decision_usd,
        quality=QUALITY_UNKNOWN,
        recorded_at=_now_epoch(),
    )
    try:
        db_session.add(row)
        db_session.flush()
    except IntegrityError:
        db_session.rollback()
        existing = get_outcome_by_decision_id(decision_id, db_session)
        if existing is not None:
            return existing
        raise
    return row


def _refresh_quality(row: SqlRoutingOutcome) -> None:
    """Recompute and store the quality label on *row* in place."""
    row.quality = compute_quality(row.ci_result, row.review_result)


def record_ci_result(
    session_id: str,
    ci_result: str,
    *,
    conversation_store: Any,
    db_session: Any,
    current_cost_usd: float | None = None,
) -> bool:
    """Create or update the outcome record with a final CI result.

    :param session_id: Session/conversation identifier.
    :param ci_result: Final CI status: passed/failed/error/cancelled/no_tests.
    :param conversation_store: Store to look up the routing decision.
    :param db_session: SQLAlchemy session (must be flushed/committed by caller).
    :param current_cost_usd: Current ``total_cost_usd`` for cost delta.
    :returns: True when the record was created or updated.
    """
    ci_result = _CI_RESULT_ALIASES.get(ci_result, ci_result)
    if ci_result not in CI_FINAL_STATUSES:
        _logger.debug(
            "outcome.record_ci_result: non-final status %r for session=%s, skipping",
            ci_result,
            session_id,
        )
        return False

    decision = latest_routing_decision_for_session(session_id, conversation_store)
    if decision is None:
        _logger.debug("outcome.record_ci_result: no routing_decision for session=%s", session_id)
        return False

    decision_id, harness, model, cost_at_decision = decision
    try:
        row = _create_or_get_outcome(
            session_id,
            decision_id,
            harness,
            model,
            cost_at_decision,
            current_cost_usd,
            db_session,
        )
        row.ci_result = ci_result
        # Increment rework_count when CI failed before and now fails again.
        if ci_result in {"failed", "error"} and row.rework_count == 0:
            # First failure — rework_count stays 0 (no rework yet).
            pass
        elif row.ci_result in {"failed", "error"} and ci_result in {"failed", "error"}:
            # Subsequent failure after first: increment rework.
            row.rework_count += 1
        _refresh_quality(row)
        return True
    except SQLAlchemyError:
        _logger.exception("outcome.record_ci_result: db error for session=%s", session_id)
        return False


def _rework_count_for(ci_result: str, row: SqlRoutingOutcome) -> int:
    """Compute rework_count: number of CI failures after the first failure."""
    if ci_result not in {"failed", "error"}:
        return row.rework_count
    # First failure: count = 0 (the initial run, not a rework).
    # Subsequent failures increment. We track via the existing count.
    if row.ci_result == CI_RESULT_UNKNOWN:
        return 0
    return row.rework_count + 1


def record_ci_result_v2(
    session_id: str,
    ci_result: str,
    *,
    conversation_store: Any,
    db_session: Any,
    current_cost_usd: float | None = None,
) -> bool:
    """Create or update the outcome record with a final CI result (v2).

    Properly tracks rework_count: the number of *additional* CI failures
    after the first (CI failed once → rework_count=0; failed twice → 1; etc.).

    :param session_id: Session/conversation identifier.
    :param ci_result: Final CI status: passed/failed/error/cancelled/no_tests.
    :param conversation_store: Store to look up the routing decision.
    :param db_session: SQLAlchemy session (must be flushed/committed by caller).
    :param current_cost_usd: Current ``total_cost_usd`` for cost delta.
    :returns: True when the record was created or updated.
    """
    ci_result = _CI_RESULT_ALIASES.get(ci_result, ci_result)
    if ci_result not in CI_FINAL_STATUSES:
        return False

    decision = latest_routing_decision_for_session(session_id, conversation_store)
    if decision is None:
        _logger.debug("outcome.record_ci_result: no routing_decision for session=%s", session_id)
        return False

    decision_id, harness, model, cost_at_decision = decision
    try:
        existing = get_outcome_by_decision_id(decision_id, db_session)
        if existing is None:
            cost_usd: float | None = None
            if current_cost_usd is not None and cost_at_decision is not None:
                cost_usd = max(0.0, current_cost_usd - cost_at_decision)
            from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

            workspace_id = current_workspace_id()
            row = SqlRoutingOutcome(
                workspace_id=workspace_id,
                id=_make_id(),
                decision_id=decision_id,
                session_id=session_id,
                harness=harness,
                model=model,
                ci_result=ci_result,
                review_result=REVIEW_RESULT_UNKNOWN,
                rework_count=0,
                cost_usd=cost_usd,
                cost_at_decision_usd=cost_at_decision,
                quality=compute_quality(ci_result, REVIEW_RESULT_UNKNOWN),
                recorded_at=_now_epoch(),
            )
            try:
                db_session.add(row)
                db_session.flush()
            except IntegrityError:
                db_session.rollback()
                existing = get_outcome_by_decision_id(decision_id, db_session)
                if existing is not None:
                    existing.ci_result = ci_result
                    _refresh_quality(existing)
        else:
            # Compute rework: each failure after the first increments.
            prior_ci = existing.ci_result
            if ci_result in {"failed", "error"} and prior_ci in {"failed", "error"}:
                existing.rework_count = existing.rework_count + 1
            existing.ci_result = ci_result
            _refresh_quality(existing)
        return True
    except SQLAlchemyError:
        _logger.exception("outcome.record_ci_result: db error for session=%s", session_id)
        return False


def record_review_result(
    session_id: str,
    review_result: str,
    *,
    conversation_store: Any,
    db_session: Any,
    current_cost_usd: float | None = None,
) -> bool:
    """Create or update the outcome record with a review verdict.

    :param session_id: Session/conversation identifier.
    :param review_result: ``passed`` (APPROVE) or ``failed`` (REQUEST_CHANGES).
    :param conversation_store: Store to look up the routing decision.
    :param db_session: SQLAlchemy session (must be flushed/committed by caller).
    :param current_cost_usd: Current ``total_cost_usd`` for cost delta.
    :returns: True when the record was created or updated.
    """
    if review_result not in {"passed", "failed"}:
        _logger.warning("outcome.record_review_result: invalid review_result %r", review_result)
        return False

    decision = latest_routing_decision_for_session(session_id, conversation_store)
    if decision is None:
        _logger.debug(
            "outcome.record_review_result: no routing_decision for session=%s", session_id
        )
        return False

    decision_id, harness, model, cost_at_decision = decision
    try:
        existing = get_outcome_by_decision_id(decision_id, db_session)
        if existing is None:
            cost_usd: float | None = None
            if current_cost_usd is not None and cost_at_decision is not None:
                cost_usd = max(0.0, current_cost_usd - cost_at_decision)
            from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

            workspace_id = current_workspace_id()
            row = SqlRoutingOutcome(
                workspace_id=workspace_id,
                id=_make_id(),
                decision_id=decision_id,
                session_id=session_id,
                harness=harness,
                model=model,
                ci_result=CI_RESULT_UNKNOWN,
                review_result=review_result,
                rework_count=0,
                cost_usd=cost_usd,
                cost_at_decision_usd=cost_at_decision,
                quality=compute_quality(CI_RESULT_UNKNOWN, review_result),
                recorded_at=_now_epoch(),
            )
            try:
                db_session.add(row)
                db_session.flush()
            except IntegrityError:
                db_session.rollback()
                existing = get_outcome_by_decision_id(decision_id, db_session)
                if existing is not None:
                    existing.review_result = review_result
                    _refresh_quality(existing)
        else:
            existing.review_result = review_result
            _refresh_quality(existing)
        return True
    except SQLAlchemyError:
        _logger.exception("outcome.record_review_result: db error for session=%s", session_id)
        return False


def finalize_session_outcome(
    session_id: str,
    *,
    conversation_store: Any,
    db_session: Any,
    current_cost_usd: float | None = None,
) -> bool:
    """Create the outcome record when a session ends (if not already created).

    If neither CI nor review produced a result, creates the record with
    quality=unknown.  If the record already exists, updates cost_usd if
    not set yet.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store to look up the routing decision.
    :param db_session: SQLAlchemy session.
    :param current_cost_usd: Current ``total_cost_usd``.
    :returns: True when the record was created or updated.
    """
    decision = latest_routing_decision_for_session(session_id, conversation_store)
    if decision is None:
        return False

    decision_id, harness, model, cost_at_decision = decision
    try:
        existing = get_outcome_by_decision_id(decision_id, db_session)
        if existing is None:
            cost_usd: float | None = None
            if current_cost_usd is not None and cost_at_decision is not None:
                cost_usd = max(0.0, current_cost_usd - cost_at_decision)
            from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

            workspace_id = current_workspace_id()
            row = SqlRoutingOutcome(
                workspace_id=workspace_id,
                id=_make_id(),
                decision_id=decision_id,
                session_id=session_id,
                harness=harness,
                model=model,
                ci_result=CI_RESULT_UNKNOWN,
                review_result=REVIEW_RESULT_UNKNOWN,
                rework_count=0,
                cost_usd=cost_usd,
                cost_at_decision_usd=cost_at_decision,
                quality=QUALITY_UNKNOWN,
                recorded_at=_now_epoch(),
            )
            try:
                db_session.add(row)
                db_session.flush()
            except IntegrityError:
                db_session.rollback()
                existing = get_outcome_by_decision_id(decision_id, db_session)
        elif existing.cost_usd is None and current_cost_usd is not None:
            cost_at = existing.cost_at_decision_usd
            if cost_at is not None:
                existing.cost_usd = max(0.0, current_cost_usd - cost_at)
        return True
    except SQLAlchemyError:
        _logger.exception("outcome.finalize_session_outcome: db error for session=%s", session_id)
        return False


def routing_outcome_counts(
    harness: str,
    models: Sequence[str],
    db_session: Any,
) -> dict[str, tuple[int, int]]:
    """Return pass and labelled totals per candidate model in this workspace."""
    from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

    statement = (
        select(
            SqlRoutingOutcome.model,
            func.count(case((SqlRoutingOutcome.quality == QUALITY_PASS, 1))),
            func.count(),
        )
        .where(
            SqlRoutingOutcome.workspace_id == current_workspace_id(),
            SqlRoutingOutcome.harness == harness,
            SqlRoutingOutcome.model.in_(models),
            SqlRoutingOutcome.quality.in_((QUALITY_PASS, QUALITY_FAIL)),
        )
        .group_by(SqlRoutingOutcome.model)
    )
    return {model: (passed, total) for model, passed, total in db_session.execute(statement)}
