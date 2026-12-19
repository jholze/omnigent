"""Session CI runs: the latest ``ci_run`` reports per session, live over SSE.

Runs live in memory only; a server restart drops them, and the next report
from a still-running ``omnigent ci run`` brings the run back. Finished runs
then leave the composer chip, but their transcript card keeps the printed result.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from time import time
from typing import Any

from cachetools import LRUCache
from pydantic import ValidationError

from omnigent.ci_runs.model import CiRun
from omnigent.db.workspace_cache import WorkspaceScopedCache

_logger = logging.getLogger(__name__)
MAX_RUNS_PER_SESSION = 16
STALE_SECONDS = 120
MAX_CACHED_SESSIONS = 2048
_cache: WorkspaceScopedCache[str, OrderedDict[str, CiRun]] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=MAX_CACHED_SESSIONS)
)
_lock = threading.Lock()


class InvalidCiRun(ValueError):
    """A ``ci_run`` payload that does not describe a run."""


def parse_ci_run(data: object) -> CiRun:
    """Validate a ``ci_run`` event's data.

    :raises InvalidCiRun: Naming the first invalid field.
    """
    if not isinstance(data, dict):
        raise InvalidCiRun("ci_run requires data to be an object")
    try:
        return CiRun.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first["loc"]) or "data"
        raise InvalidCiRun(f"ci_run data.{field}: {first['msg']}") from exc


def _expire_and_trim(runs: OrderedDict[str, CiRun]) -> None:
    now = time()
    for key, run in runs.items():
        if not run.is_final and now - run.updated_at >= STALE_SECONDS:
            runs[key] = run.model_copy(
                update={"status": "stalled", "finished_at": run.updated_at, "eta_seconds": None}
            )

    excess = len(runs) - MAX_RUNS_PER_SESSION
    if excess > 0:
        completed = [key for key, run in runs.items() if run.is_final]
        for key in completed[:excess]:
            del runs[key]


def store_ci_run(session_id: str, run: CiRun) -> tuple[CiRun, bool]:
    """Keep *run* as the session's latest state for it.

    A report that arrives after the run ended, or older than the stored one,
    is ignored.

    :returns: The stored run and whether this report ended it.
    """
    with _lock:
        runs = _cache.get(session_id)
        if runs is None:
            runs = OrderedDict()
            _cache[session_id] = runs
        previous = runs.get(run.run_id)
        if previous is not None and (
            (previous.is_final and previous.status != "stalled")
            or run.updated_at < previous.updated_at
        ):
            return previous, False
        runs[run.run_id] = run
        if len(runs) > MAX_RUNS_PER_SESSION:
            _expire_and_trim(runs)
        return run, run.is_final


def ci_runs_for(session_id: str) -> list[CiRun]:
    """The session's runs, oldest first."""
    with _lock:
        runs = _cache.get(session_id)
        if not runs:
            return []
        _expire_and_trim(runs)
        return list(runs.values())


def forget_session(session_id: str) -> None:
    """Drop a deleted session's runs."""
    with _lock:
        _cache.pop(session_id, None)


def bot_push_data(run: CiRun) -> dict[str, Any]:
    """Structured fields for bots: ids and counts, never the agent's text."""
    return {
        "run_id": run.run_id,
        "status": run.status,
        "passed": run.passed,
        "failed": run.failed,
        "skipped": run.skipped,
        "errors": run.errors,
        "exit_code": run.exit_code,
    }


def push_finished_to_bots(session_id: str, run: CiRun) -> None:
    """Tell the project's bots a run ended; never fails the report."""
    from omnigent.server import bot_push

    try:
        bot_push.publish_session_event(
            session_id=session_id,
            event_type=bot_push.CI_RUN_FINISHED,
            data=bot_push_data(run),
            dedupe_key=f"ci:{run.run_id}",
            message=f"CI {run.status}: {run.failed + run.errors} failed, {run.passed} passed",
        )
    except Exception:
        _logger.exception("bot push for CI run %s failed", run.run_id)


def publish_ci_run(session_id: str, run: CiRun) -> None:
    """Send the run's state to the session's live stream."""
    from omnigent.server.routes._sessions.common import session_stream
    from omnigent.server.schemas import SessionCiRunEvent

    event = SessionCiRunEvent(type="session.ci_run", conversation_id=session_id, run=run)
    session_stream.publish(session_id, event.model_dump(mode="json"))


async def record_ci_run_event(
    session_id: str,
    data: object,
    *,
    conversation_store: Any | None = None,
    current_cost_usd: float | None = None,
) -> CiRun:
    """Handle one ``ci_run`` session event.

    When *conversation_store* is provided and the run reaches a final state,
    the learned router's routing outcome is recorded via
    ``conversation_store.record_routing_ci_outcome``.

    :raises OmnigentError: ``INVALID_INPUT`` when *data* is not a run.
    """
    import asyncio

    from omnigent.errors import ErrorCode, OmnigentError

    try:
        run = parse_ci_run(data)
    except InvalidCiRun as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    stored, finished = store_ci_run(session_id, run)
    if stored is run:
        publish_ci_run(session_id, run)
    if finished:
        await asyncio.to_thread(push_finished_to_bots, session_id, run)
        if conversation_store is not None:
            try:
                _store = conversation_store
                _sid, _status, _cost = session_id, run.status, current_cost_usd
                await asyncio.to_thread(
                    lambda: _store.record_routing_ci_outcome(_sid, _status, current_cost_usd=_cost)
                )
            except Exception:
                _logger.exception(
                    "routing outcome recording failed for ci_run session=%s", session_id
                )
    return stored
