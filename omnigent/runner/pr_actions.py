"""PR review verdict recording for the learned model router.

:func:`submit_review_verdict` is the hook point where a successful pull-request
review submission is recorded as a routing outcome.  Call it immediately after
the GitHub review API call succeeds, before anything else can fail.

GitHub review event strings map to routing outcome values:

* ``APPROVE`` → ``passed``
* ``REQUEST_CHANGES`` → ``failed``

Any other event (e.g. ``COMMENT``) does not constitute a quality verdict and is
not recorded.

The session_id must be supplied by the caller; if it is missing the verdict is
not linked and the miss is logged (spec AC-1).
"""

from __future__ import annotations

import logging
from typing import Any

_logger = logging.getLogger(__name__)

#: GitHub review event strings that produce a quality verdict.
_VERDICT_MAP: dict[str, str] = {
    "APPROVE": "passed",
    "REQUEST_CHANGES": "failed",
}


def submit_review_verdict(
    session_id: str | None,
    github_event: str,
    *,
    conversation_store: Any,
    current_cost_usd: float | None = None,
) -> bool:
    """Record a PR review verdict as a routing outcome.

    :param session_id: Session/conversation identifier.  ``None`` logs a miss
        and returns ``False``.
    :param github_event: GitHub review event string, e.g. ``"APPROVE"``.
    :param conversation_store: Store to look up and update the routing outcome.
    :param current_cost_usd: Current ``total_cost_usd`` for cost delta.
    :returns: ``True`` when the outcome record was created or updated.
    """
    if session_id is None:
        _logger.warning("pr_actions.submit_review_verdict: no session_id — verdict not linked")
        return False

    review_result = _VERDICT_MAP.get(github_event.upper() if isinstance(github_event, str) else "")
    if review_result is None:
        # Non-qualifying event (e.g. COMMENT) — not a quality verdict.
        return False

    try:
        return conversation_store.record_routing_review_outcome(
            session_id,
            review_result,
            current_cost_usd=current_cost_usd,
        )
    except Exception:
        _logger.exception(
            "pr_actions.submit_review_verdict: unexpected error for session=%s",
            session_id,
        )
        return False
