"""Settle turns whose runner vanished while the server was down.

A running server watches each runner tunnel and fails the turns a lost runner
interrupted. A server that starts after the runner died never saw that tunnel, so
the stored ``running`` would stay until somebody opened the session. This sweep runs
once per start. It repeats only for sessions whose host is still offline, and reads
the database again only after a host has connected.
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


async def _wait_for_new_host(
    host_registry: HostRegistry, known_hosts: set[str], deadline: float
) -> None:
    """Wait in memory until a host outside *known_hosts* connects, or *deadline*."""
    from omnigent.server.routes._sessions.orchestration import HOST_OFFLINE_RECHECK_S

    while (remaining := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(HOST_OFFLINE_RECHECK_S, remaining))
        online_hosts = set(host_registry.online_host_ids())
        if online_hosts - known_hosts:
            # Its surviving runner gets the usual lease to reconnect too.
            await asyncio.sleep(SWEEP_GRACE_S)
            return
        known_hosts = online_hosts


async def sweep_orphaned_turns(
    *,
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
        _settle_orphaned_running_rows,
        hold_orphan_settlement,
    )

    with hold_orphan_settlement():
        await asyncio.sleep(SWEEP_GRACE_S)
    # The hold is measured from the host's last update, which precedes this start.
    deadline = time.monotonic() + HOST_OFFLINE_HOLD_S + 2 * SWEEP_GRACE_S
    while True:
        known_hosts = set(host_registry.online_host_ids())
        final_pass = time.monotonic() >= deadline
        try:
            session_ids = await asyncio.to_thread(
                conversation_store.list_orphaned_session_ids,
                int(time.time()) - RUNNER_LIVENESS_TTL_S,
            )
            conversations = await asyncio.to_thread(
                conversation_store.get_conversations, session_ids
            )
            held = await _settle_orphaned_running_rows(
                list(conversations.values()),
                conversation_store=conversation_store,
                liveness_lookup=liveness_lookup,
                host_store=host_store,
                host_session_recoverer=host_session_recoverer,
                may_settle=lambda _conv: True,
            )
        except Exception:
            # A machine under load can time out a read; the turns are still lost.
            _logger.exception("Orphaned turn sweep failed; trying again")
            if final_pass:
                return
            await asyncio.sleep(HOST_OFFLINE_RECHECK_S)
            continue
        if not held or final_pass:
            return
        _logger.info("%d orphaned session(s) wait for their offline host", len(held))
        await _wait_for_new_host(host_registry, known_hosts, deadline)
