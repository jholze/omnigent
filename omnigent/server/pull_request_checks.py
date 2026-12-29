"""Turns pull request reads into one ``ci.pr_checks_settled`` event per result.

The session's runner or host is the only forge client, and it reads a pull
request when a turn ends or someone looks at it. While MCP Events is on and a
read shows an open pull request whose checks are not final, that read is
repeated every minute for a limited time. Nothing runs while it is off.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from omnigent.db.db_models import current_workspace_id

_logger = logging.getLogger(__name__)

_INTERVAL_SECONDS = 60.0
#: Checks register one after the other, so a final result has to be seen twice.
_CONFIRM_SECONDS = 45.0
_MAX_WATCH_SECONDS = 3 * 3600.0
#: Ends the watch when the host stops answering or shows another pull request.
_SILENCE_SECONDS = 600.0
#: How long a head without any check may still get one.
_NO_CHECKS_SECONDS = 300.0
_MAX_WATCHES = 100
_MAX_ANNOUNCED = 1000
_COUNTS = ("passing", "failing", "pending", "cancelled", "skipped")


@dataclass(frozen=True)
class ChecksReading:
    """The checks of a pull request's head commit in one read."""

    url: str
    number: int | None
    head_sha: str
    is_open: bool
    passing: int
    failing: int
    pending: int
    cancelled: int
    skipped: int

    @property
    def total(self) -> int:
        return self.passing + self.failing + self.pending + self.cancelled + self.skipped

    @property
    def settled(self) -> bool:
        return self.total > 0 and self.pending == 0

    @property
    def conclusion(self) -> str:
        return "failure" if self.failing or self.cancelled else "success"


def read_checks(info: Mapping[str, Any]) -> ChecksReading | None:
    """The checks in a ``session.github.info`` payload, ``None`` when it has none."""
    url, pr = info.get("selected_pr_url"), info.get("pr")
    if not isinstance(url, str) or not isinstance(pr, dict):
        return None
    checks, head_sha = pr.get("checks"), pr.get("head_sha")
    if not isinstance(checks, dict) or not isinstance(head_sha, str) or not head_sha:
        return None
    if pr.get("checks_supported") is False:
        return None
    counts = {
        key: value
        for key in _COUNTS
        if isinstance(value := checks.get(key), int) and not isinstance(value, bool)
    }
    if len(counts) != len(_COUNTS):
        return None
    number = pr.get("number")
    return ChecksReading(
        url=url,
        number=number if isinstance(number, int) else None,
        head_sha=head_sha,
        is_open=str(pr.get("state")).upper() == "OPEN",
        **counts,
    )


@dataclass
class _Watch:
    reading: ChecksReading
    since: float
    last_read: float
    started: float


_Key = tuple[int, str, str]


class PullRequestChecks:
    """Watches the open pull requests whose checks are not final yet."""

    def __init__(self, refresh: Callable[[str], Awaitable[None]]) -> None:
        """
        :param refresh: Reads a session's pull request again, which ends in :meth:`observe`.
        """
        self._refresh = refresh
        self._watches: dict[_Key, _Watch] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        # Results already announced, so a later look at the same head does no work.
        self._announced: OrderedDict[tuple[_Key, str, str], None] = OrderedDict()

    async def observe(self, session_id: str, info: Mapping[str, Any]) -> None:
        """Note one read; announce the result once two reads agree that it is final."""
        from omnigent.server import mcp_events

        if not mcp_events.enabled():
            return
        reading = read_checks(info)
        if reading is None:
            return
        key = (current_workspace_id(), session_id, reading.url)
        result = (key, reading.head_sha, reading.conclusion)
        if not reading.is_open or (reading.settled and result in self._announced):
            self._drop(key)
            return
        now = time.monotonic()
        watch = self._watches.get(key)
        if watch is None:
            if len(self._watches) >= _MAX_WATCHES:
                return
            watch = self._watches[key] = _Watch(reading, now, now, now)
            task = asyncio.create_task(self._read_again(key, watch))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif watch.reading != reading:
            watch.reading, watch.since = reading, now
        watch.last_read = now
        if reading.settled and now - watch.since >= _CONFIRM_SECONDS:
            self._announced[result] = None
            if len(self._announced) > _MAX_ANNOUNCED:
                self._announced.popitem(last=False)
            self._drop(key)
            await asyncio.to_thread(_publish, session_id, reading)
        elif not reading.total and now - watch.since >= _NO_CHECKS_SECONDS:
            self._drop(key)

    def _drop(self, key: _Key) -> None:
        # The task sees this and ends; cancelling could hit the read it is waiting for.
        self._watches.pop(key, None)

    async def _read_again(self, key: _Key, watch: _Watch) -> None:
        from omnigent.server import mcp_events

        try:
            while True:
                await asyncio.sleep(_INTERVAL_SECONDS)
                now = time.monotonic()
                if (
                    self._watches.get(key) is not watch
                    or not mcp_events.enabled()
                    or now - watch.started >= _MAX_WATCH_SECONDS
                    or now - watch.last_read >= _SILENCE_SECONDS
                ):
                    return
                await self._refresh(key[1])
        finally:
            if self._watches.get(key) is watch:
                del self._watches[key]

    async def aclose(self) -> None:
        """Stop every watch."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _publish(session_id: str, reading: ChecksReading) -> None:
    from omnigent.server import bot_push

    try:
        bot_push.publish_session_event(
            session_id=session_id,
            event_type=bot_push.CI_PR_CHECKS_SETTLED,
            data={
                "pull_request_url": reading.url,
                "number": reading.number,
                "head_sha": reading.head_sha,
                "conclusion": reading.conclusion,
                "passing": reading.passing,
                "failing": reading.failing,
                "cancelled": reading.cancelled,
                "skipped": reading.skipped,
                "total": reading.total,
            },
            dedupe_key=f"checks:{reading.url}:{reading.head_sha}:{reading.conclusion}",
            message=f"PR #{reading.number} checks: {reading.conclusion}",
        )
    except Exception:  # the pull request panel must not fail with it
        _logger.exception("Checks event for session %s failed", session_id)
