"""Server-side handler for ``ci_run`` session events.

When a CI run on the session's pull request reaches a final status, the runner
posts a ``ci_run`` session event.  :func:`record_ci_run_event` processes that
event and writes the CI result durably into the routing outcome record before
the in-memory CI cache can drop it.

The event payload is::

    {
        "type": "ci_run",
        "data": {
            "status": "passed" | "failed" | "error" | "cancelled",
            "run_id": "<optional run identifier>",
        }
    }

``status`` must be one of the final statuses defined in
:data:`omnigent.routing.outcome.CI_FINAL_STATUSES`; non-final statuses are
silently ignored.
"""

from __future__ import annotations

import logging
from typing import Any

_logger = logging.getLogger(__name__)

#: Session event type name consumed by this module.
CI_RUN_EVENT_TYPE: str = "ci_run"


def record_ci_run_event(
    session_id: str,
    event_data: dict[str, Any],
    *,
    conversation_store: Any,
    current_cost_usd: float | None = None,
) -> bool:
    """Process a ``ci_run`` session event and persist the CI result.

    Copies the CI status from *event_data* into the durable routing outcome
    record so the result survives a server restart even after the in-memory
    CI cache drops the run.

    :param session_id: Session/conversation identifier.
    :param event_data: The ``data`` dict of the ``ci_run`` event.
    :param conversation_store: Store to look up and update the routing outcome.
    :param current_cost_usd: Current ``total_cost_usd`` for cost delta.
    :returns: True when the outcome record was created or updated.
    """
    from omnigent.routing.outcome import CI_FINAL_STATUSES

    status = event_data.get("status")
    if not isinstance(status, str) or status not in CI_FINAL_STATUSES:
        _logger.debug(
            "ci_runs.record_ci_run_event: non-final or missing status %r for session=%s",
            status,
            session_id,
        )
        return False

    try:
        return conversation_store.record_routing_ci_outcome(
            session_id,
            status,
            current_cost_usd=current_cost_usd,
        )
    except Exception:
        _logger.exception(
            "ci_runs.record_ci_run_event: unexpected error for session=%s", session_id
        )
        return False
