"""In-process sliding windows for team chat and agent-account MCP calls.

Agent accounts share one 120-request window across ``/mcp`` and
``/v1/chat/*``. An in-process call from ``/mcp`` into ``/v1/chat`` is not
counted again. Posts have a separate 30-per-minute window per principal
and channel. Expensive MCP tools have their own windows and a cap on waiting
sends, keyed by the caller's scope. Limits are per process.
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_WINDOW_SECONDS = 60.0
_DEFAULT_AGENT_RPM = 120
_DEFAULT_POST_RPM = 30
_AGENT_RPM_ENV = "OMNIGENT_AGENT_MCP_RPM"
_POST_RPM_ENV = "OMNIGENT_AGENT_CHAT_POST_RPM"
_QUOTA_ENV = "OMNIGENT_BOT_SESSION_QUOTA"
_QUOTA_WINDOW_US = 24 * 60 * 60 * 1_000_000
_MAX_WAITS_ENV = "OMNIGENT_MCP_MAX_CONCURRENT_WAITS"
_DEFAULT_MAX_WAITS = 8
# When a waiting turn ends is unknown, so a refused wait gets a fixed pause.
WAIT_SLOT_RETRY_SECONDS = 10

# Confirmed calls per minute and scope: tool -> (environment variable, default).
MCP_TOOL_LIMITS: dict[str, tuple[str, int]] = {
    "create_session": ("OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM", 10),
    "send_message": ("OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM", 30),
    "automation_run_now": ("OMNIGENT_MCP_LIMIT_AUTOMATION_RUN_RPM", 10),
    "session_workspace_write": ("OMNIGENT_MCP_LIMIT_SESSION_WORKSPACE_WRITE_RPM", 20),
    "session_github_write": ("OMNIGENT_MCP_LIMIT_SESSION_GITHUB_WRITE_RPM", 20),
    "bot_push_retry": ("OMNIGENT_MCP_LIMIT_BOT_PUSH_RETRY_RPM", 20),
}


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return default


def _limit_env(name: str, default: int) -> int | None:
    """Read a limit live. ``0`` means no limit; anything unreadable keeps *default*."""
    raw = os.environ.get(name, "").strip()
    if not (raw.isascii() and raw.isdigit()):
        return default
    return int(raw) or None


def mcp_tool_limit(tool: str) -> int | None:
    """Confirmed calls of *tool* per scope per minute, or ``None`` when not limited."""
    configured = MCP_TOOL_LIMITS.get(tool)
    return None if configured is None else _limit_env(*configured)


def max_concurrent_waits() -> int | None:
    """Simultaneous ``send_message`` waits per scope, or ``None`` when not capped."""
    return _limit_env(_MAX_WAITS_ENV, _DEFAULT_MAX_WAITS)


def agent_requests_per_minute() -> int:
    """Accepted ``/mcp`` plus ``/v1/chat`` requests per agent account per minute."""
    return _positive_int_env(_AGENT_RPM_ENV, _DEFAULT_AGENT_RPM)


def channel_posts_per_minute() -> int:
    """Accepted posts per principal per channel per minute."""
    return _positive_int_env(_POST_RPM_ENV, _DEFAULT_POST_RPM)


class _SlidingWindow:
    """Per-key sliding window that reports how long the caller should wait."""

    def __init__(self) -> None:
        self._hits: dict[str, list[float]] = {}
        self._next_sweep = 0.0
        self._lock = threading.Lock()

    def consume(self, key: str, *, limit: int, now: float, window: float) -> int | None:
        """Record a hit, or return retry-after seconds when *key* is over *limit*.

        A rejection does not record another hit. The hint is clamped to 1–60
        seconds, matching the window length.
        """
        cutoff = now - window
        with self._lock:
            if now >= self._next_sweep:
                # Drop idle keys, so one-off scopes do not pile up in memory.
                self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > cutoff}
                self._next_sweep = now + window
            hits = [stamp for stamp in self._hits.get(key, ()) if stamp > cutoff]
            if len(hits) >= limit:
                self._hits[key] = hits
                remaining = hits[0] + window - now
                retry = math.ceil(remaining) if remaining > 0 else 1
                return min(60, max(1, int(retry)))
            hits.append(now)
            self._hits[key] = hits
            return None

    def clear(self) -> None:
        """Drop every key. Tests use this so windows do not leak across cases."""
        with self._lock:
            self._hits.clear()
            self._next_sweep = 0.0


class _WaitSlots:
    """Counts calls in flight per key."""

    def __init__(self) -> None:
        self._active: dict[str, int] = {}
        self._lock = threading.Lock()

    @contextmanager
    def hold(self, key: str, *, limit: int) -> Iterator[bool]:
        """Hold one slot for the block. Yields ``False`` when *key* has none left."""
        with self._lock:
            active = self._active.get(key, 0)
            acquired = active < limit
            if acquired:
                self._active[key] = active + 1
        try:
            yield acquired
        finally:
            if acquired:
                with self._lock:
                    left = self._active.get(key, 0) - 1
                    if left > 0:
                        self._active[key] = left
                    else:
                        self._active.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._active.clear()


_agent_window = _SlidingWindow()
_post_window = _SlidingWindow()
_tool_window = _SlidingWindow()
_wait_slots = _WaitSlots()
_quota_lock = threading.Lock()
# custom-lint: disable-next=workspace-scoped-cache -- keyed by agent-account UUID
_mcp_session_starts: dict[str, list[int]] = {}


def bot_session_quota() -> int | None:
    """Configured sessions per agent account per 24 h, or ``None`` when off.

    Unset, blank, and non-positive values leave the quota disabled. Runs and
    concurrent sessions use this same cap until a separate limit is chosen.
    """
    raw = os.environ.get(_QUOTA_ENV, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return None


def quota_window_start_us(now_us: int) -> int:
    """Start of the 24 h quota window ending at *now_us*."""
    return now_us - _QUOTA_WINDOW_US


def note_bot_session_start(account_id: str, *, at_us: int) -> None:
    """Count one MCP session create that is not a chat-thread row."""
    with _quota_lock:
        hits = _mcp_session_starts.setdefault(account_id, [])
        hits.append(at_us)


def mcp_session_starts_since(account_id: str, since_us: int) -> int:
    """In-memory MCP creates for *account_id* at or after *since_us*."""
    with _quota_lock:
        hits = [stamp for stamp in _mcp_session_starts.get(account_id, ()) if stamp >= since_us]
        if hits:
            _mcp_session_starts[account_id] = hits
        else:
            _mcp_session_starts.pop(account_id, None)
        return len(hits)


def bot_session_quota_exceeded(account_id: str, persisted: int, *, now_us: int) -> bool:
    """Whether another session start would pass the configured cap."""
    limit = bot_session_quota()
    if limit is None:
        return False
    since = quota_window_start_us(now_us)
    return persisted + mcp_session_starts_since(account_id, since) >= limit


def seconds_until_bot_session(
    account_id: str,
    oldest_persisted: Callable[[int], list[int]] | None,
    persisted: int,
    *,
    now_us: int,
) -> int:
    """Seconds until a refused *account_id* may start a session again.

    :param oldest_persisted: Reads the start times of up to that many oldest
        counted chat-thread sessions in the window, or ``None`` without a store.
    :param persisted: How many of those the window holds.
    """
    limit = bot_session_quota() or 1
    since = quota_window_start_us(now_us)
    with _quota_lock:
        starts = [stamp for stamp in _mcp_session_starts.get(account_id, ()) if stamp >= since]
    # This many starts have to leave the window before one more fits.
    leaving = max(persisted + len(starts) - limit + 1, 1)
    if persisted and oldest_persisted is not None:
        starts += oldest_persisted(leaving)
    starts.sort()
    if not starts:
        return _QUOTA_WINDOW_US // 1_000_000
    freed_at = starts[min(leaving, len(starts)) - 1] + _QUOTA_WINDOW_US
    return max(math.ceil((freed_at - now_us) / 1_000_000), 1)


def consume_agent_request(principal_id: str, *, now: float | None = None) -> int | None:
    """Consume one combined agent-account request.

    :returns: ``None`` when the call is allowed, otherwise retry-after seconds.
    """
    return _agent_window.consume(
        principal_id,
        limit=agent_requests_per_minute(),
        now=time.time() if now is None else now,
        window=_WINDOW_SECONDS,
    )


def consume_channel_post(
    principal_id: str, channel_id: str, *, now: float | None = None
) -> int | None:
    """Consume one post attempt in *channel_id*.

    :returns: ``None`` when the post is allowed, otherwise retry-after seconds.
    """
    return _post_window.consume(
        f"{principal_id}\n{channel_id}",
        limit=channel_posts_per_minute(),
        now=time.time() if now is None else now,
        window=_WINDOW_SECONDS,
    )


def consume_mcp_tool(tool: str, scope: str, *, now: float | None = None) -> int | None:
    """Consume one confirmed call of *tool* in *scope*.

    :returns: ``None`` when the call is allowed, otherwise retry-after seconds.
    """
    limit = mcp_tool_limit(tool)
    if limit is None:
        return None
    return _tool_window.consume(
        f"{tool}\n{scope}",
        limit=limit,
        now=time.time() if now is None else now,
        window=_WINDOW_SECONDS,
    )


@contextmanager
def hold_wait_slot(scope: str) -> Iterator[bool]:
    """Hold one waiting-send slot of *scope*; yields ``False`` when the cap is reached."""
    limit = max_concurrent_waits()
    if limit is None:
        yield True
        return
    with _wait_slots.hold(scope, limit=limit) as acquired:
        yield acquired


def reset_chat_rate_limits() -> None:
    """Forget recorded hits. Test-only."""
    _agent_window.clear()
    _post_window.clear()
    _tool_window.clear()
    _wait_slots.clear()
    with _quota_lock:
        _mcp_session_starts.clear()
