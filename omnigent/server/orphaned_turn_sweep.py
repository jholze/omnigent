"""Settle turns whose runner vanished while the server was down.

A running server watches each runner tunnel and fails the turns a lost runner
interrupted. A server that starts after the runner died never saw that tunnel, so
the stored ``running`` would stay until somebody opened the session. This sweep runs
once per enablement. It repeats only for sessions whose host is offline or just returned,
and reads the database again only once such a host is connected.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S

if TYPE_CHECKING:
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.host_session_recovery import HostSessionRecoverer
    from omnigent.server.routes._sessions.helpers import SessionLiveness
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.host_store import HostStore

_logger = logging.getLogger(__name__)

# One lease for runners to reconnect, plus slack so their last stamp has expired.
SWEEP_GRACE_S: float = RUNNER_LIVENESS_TTL_S + 5.0


async def _wait_for_stop(stop: asyncio.Event, delay: float) -> bool:
    """Wake retry and grace waits immediately when the watchdog observes a disable."""
    try:
        async with asyncio.timeout(delay):
            await stop.wait()
    except TimeoutError:
        return False
    return True


async def _wait_for_held_host(
    host_registry: HostRegistry,
    held_hosts: set[str],
    deadline: float,
    stop: asyncio.Event,
    is_enabled: Callable[[], bool],
) -> None:
    """Wait in memory until one of *held_hosts* is connected here, or *deadline*."""
    from omnigent.server.routes._sessions.orchestration import HOST_OFFLINE_RECHECK_S

    while (remaining := deadline - time.monotonic()) > 0:
        if await _wait_for_stop(stop, min(HOST_OFFLINE_RECHECK_S, remaining)):
            return
        if not is_enabled() or any(
            host_registry.get(host_id) is not None for host_id in held_hosts
        ):
            return


async def sweep_orphaned_turns(
    *,
    is_enabled: Callable[[], bool],
    stop: asyncio.Event,
    conversation_store: ConversationStore,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]],
    host_store: HostStore | None,
    host_registry: HostRegistry,
    host_session_recoverer: HostSessionRecoverer | None,
) -> None:
    """
    Settle and report the turns orphaned before this server started.

    A session leaves the sweep once it is settled or its runner is back; from then
    on this server's own disconnect handling owns it.

    :param conversation_store: Store holding the stale ``running`` rows.
    :param liveness_lookup: Bulk runner/host liveness lookup.
    :param host_store: Host registrations, for the sleeping-host hold.
    :param host_registry: Connected hosts, watched while sessions are held.
    :param host_session_recoverer: Resumes turns on hosts that opted in.
    """
    from omnigent.server.routes._sessions.orchestration import (
        HOST_OFFLINE_HOLD_S,
        HOST_OFFLINE_RECHECK_S,
        _remote_reconnect_deadlines,
        _settle_orphaned_running_rows,
        hold_orphan_settlement,
    )

    def active() -> bool:
        return not stop.is_set() and is_enabled()

    if not active():
        return
    with hold_orphan_settlement():
        if await _wait_for_stop(stop, SWEEP_GRACE_S):
            return
    # The hold is measured from the host's last update, which precedes this start.
    deadline = time.monotonic() + HOST_OFFLINE_HOLD_S + 2 * SWEEP_GRACE_S
    stale_before = int(time.time()) - RUNNER_LIVENESS_TTL_S
    after_id = None
    page_size = 1000
    held: dict[str, tuple[str, str]] = {}
    retry_ids: list[str] | None = None
    while active():
        final_pass = time.monotonic() >= deadline
        try:
            while active():
                if retry_ids is None:
                    session_ids = await asyncio.to_thread(
                        conversation_store.list_orphaned_session_ids,
                        stale_before,
                        after_id=after_id,
                        limit=page_size,
                    )
                else:
                    session_ids = retry_ids[-page_size:]
                if not session_ids or not active():
                    break
                conversations = await asyncio.to_thread(
                    conversation_store.get_conversations, session_ids
                )
                if not active():
                    return
                rows = list(conversations.values())
                if retry_ids is not None:
                    rows = [row for row in rows if row.runner_id == held[row.id][0]]
                deferred = await _settle_orphaned_running_rows(
                    rows,
                    conversation_store=conversation_store,
                    liveness_lookup=liveness_lookup,
                    host_store=host_store,
                    host_registry=host_registry,
                    host_session_recoverer=host_session_recoverer,
                    may_settle=lambda _conv: True,
                    is_enabled=active,
                )
                if retry_ids is not None:
                    del retry_ids[-page_size:]
                    for session_id in session_ids:
                        held.pop(session_id)
                held.update(deferred)
                if len(session_ids) < page_size:
                    break
                after_id = session_ids[-1]
        except Exception:
            # A machine under load can time out a read; the turns are still lost.
            _logger.exception("Orphaned turn sweep failed; trying again")
            if final_pass or not active():
                return
            await _wait_for_stop(stop, HOST_OFFLINE_RECHECK_S)
            continue
        held_hosts = {host_id for _, host_id in held.values()}
        if not held_hosts or final_pass or not active():
            return
        _logger.info("Orphaned turns wait for %d host(s)", len(held_hosts))
        # A remote tunnel never appears in our local registry.
        wake_at = min(
            _remote_reconnect_deadlines.get((session_id, runner_id, host_id), deadline)
            for session_id, (runner_id, host_id) in held.items()
        )
        await _wait_for_held_host(host_registry, held_hosts, min(deadline, wake_at), stop, active)
        retry_ids = list(held)
