"""Shared per-username failure counter for password checks.

Accounts login and the Google bind panel increment the same counter.
The counter is observe-only: it does not lock the account. A low
threshold would break existing login tests that intentionally fail.
"""

from __future__ import annotations

import threading
from collections import OrderedDict

_lock = threading.Lock()
_MAX_TRACKED_USERNAMES = 4096
# custom-lint: disable-next=workspace-scoped-cache -- shared login-failure counter
_failures: OrderedDict[str, int] = OrderedDict()


def record_failure(username: str) -> int:
    """Count one rejected password attempt and return the new total."""
    key = username.strip().lower()
    with _lock:
        count = _failures.pop(key, 0) + 1
        _failures[key] = count
        if len(_failures) > _MAX_TRACKED_USERNAMES:
            _failures.popitem(last=False)
        return count


def failure_count(username: str) -> int:
    """Return how many rejected attempts ``username`` has accumulated."""
    key = username.strip().lower()
    with _lock:
        return _failures.get(key, 0)
