"""Runs a repeated MCP write once and answers the repeat with the first result.

Results live in this process only and are lost on restart. Two stores, so many
short-lived payload-hash entries never push out a caller's named keys.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

IDEMPOTENT_TOOLS = frozenset(
    {"create_session", "send_message", "automation_create", "automation_run_now"}
)
IMPLICIT_DEDUPE_TOOLS = frozenset({"create_session", "send_message"})
MAX_KEY_LENGTH = 128
KEY_TTL_SECONDS = 600.0
MAX_RESULTS = 1000
# How long a repeat waits for the first call before it is told to come back.
IN_PROGRESS_WAIT_SECONDS = 10

_IMPLICIT_ENV = "OMNIGENT_MCP_IMPLICIT_DEDUPE_SECONDS"
_DEFAULT_IMPLICIT_SECONDS = 60
# Arguments that do not describe the request itself.
_UNHASHED_ARGUMENTS = frozenset({"confirm", "idempotency_key"})

StoreKey = tuple[str, ...]


class KeyConflict(Exception):
    """The key already belongs to a call with other arguments."""


class StillRunning(Exception):
    """The first call with this key has not finished yet."""


def implicit_dedupe_seconds() -> int:
    """Window for identical calls without a key, read per call. ``0`` turns it off."""
    raw = os.environ.get(_IMPLICIT_ENV, "").strip()
    return int(raw) if raw.isascii() and raw.isdigit() else _DEFAULT_IMPLICIT_SECONDS


def payload_hash(args: Mapping[str, Any]) -> str:
    """Hash the call's arguments, ignoring key order, ``confirm``, and the key itself."""
    payload = {name: value for name, value in args.items() if name not in _UNHASHED_ARGUMENTS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@dataclass
class _Running:
    payload: str
    finished: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True)
class _Stored:
    payload: str
    result: str
    expires_at: float


class Claim:
    """The right to run one call. Only a result passed to :meth:`keep` is replayed."""

    def __init__(self) -> None:
        self.result: str | None = None

    def keep(self, result: Any) -> None:
        self.result = json.dumps(result)


class IdempotencyStore:
    """Finished results with a time limit, least recently used dropped first.

    Used from the server's event loop only: no ``await`` separates a lookup from
    the claim that follows it, so it needs no lock.
    """

    def __init__(
        self, *, max_results: int = MAX_RESULTS, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._max_results = max_results
        self._clock = clock
        self._stored: OrderedDict[StoreKey, _Stored] = OrderedDict()
        self._running: dict[StoreKey, _Running] = {}

    def _lookup(self, key: StoreKey, payload: str) -> _Stored | _Running | None:
        stored = self._stored.get(key)
        if stored is not None and stored.expires_at <= self._clock():
            del self._stored[key]
            stored = None
        found = stored or self._running.get(key)
        if found is not None and found.payload != payload:
            raise KeyConflict
        if stored is not None:
            self._stored.move_to_end(key)
        return found

    async def replay(self, key: StoreKey, payload: str, *, wait_seconds: float) -> str | None:
        """The first call's result as JSON, or ``None`` when the caller has to run the call itself.

        After ``None``, enter :meth:`claim` before the next ``await``. A repeat that
        waits for a call that then fails gets ``None`` too.

        :raises KeyConflict: The key belongs to another payload.
        :raises StillRunning: The first call did not finish within *wait_seconds*.
        """
        deadline = time.monotonic() + wait_seconds
        while True:
            found = self._lookup(key, payload)
            if found is None:
                return None
            if isinstance(found, _Stored):
                return found.result
            try:
                async with asyncio.timeout(max(deadline - time.monotonic(), 0)):
                    await found.finished.wait()
            except TimeoutError:
                raise StillRunning from None

    @contextmanager
    def claim(self, key: StoreKey, payload: str, *, ttl: float) -> Iterator[Claim]:
        """Mark the call as running for the block and store what it kept, also on an error."""
        running = self._running[key] = _Running(payload)
        claim = Claim()
        try:
            yield claim
        finally:
            del self._running[key]
            if claim.result is not None:
                self._store(key, _Stored(payload, claim.result, self._clock() + ttl))
            running.finished.set()

    def _store(self, key: StoreKey, entry: _Stored) -> None:
        if len(self._stored) >= self._max_results:
            now = self._clock()
            for stale in [name for name, old in self._stored.items() if old.expires_at <= now]:
                del self._stored[stale]
        self._stored[key] = entry
        while len(self._stored) > self._max_results:
            self._stored.popitem(last=False)


class IdempotencyStores:
    """The stores of one server app."""

    def __init__(self) -> None:
        self.by_key = IdempotencyStore()
        self.by_payload = IdempotencyStore()
