"""Account-scoped provider health (AC-2, AC-3)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

from omnigent.db.db_models import current_workspace_id
from omnigent.fallback import Cooldown, Entry, Fallback, chain_entries
from omnigent.llms.errors import is_capacity_rejection
from omnigent.runner.launch_failure import classify_native_turn_error

if TYPE_CHECKING:
    from omnigent.server.model_fallback import ResumeScheduler
    from omnigent.stores.provider_health_store import ProviderHealthStore

Reason = Literal["rate_limit", "usage_limit", "credit", "auth", "endpoint_disabled", "budget"]
#: Reasons that mean a target has no quota left; only these feed the shared pre-check.
QUOTA_REASONS: frozenset[str] = frozenset({"credit", "usage_limit", "rate_limit"})
#: Reasons that make a turn try the next chain entry. The last two stay open until reset.
SWITCH_REASONS: frozenset[str] = QUOTA_REASONS | {"auth", "endpoint_disabled"}


# AC-3
@dataclass(frozen=True)
class TurnRecord:
    """What a turn runs on, fixed when it starts: a later pick or message changes nothing."""

    provider: str | None
    model: str | None
    #: The model the agent configures, before any pick.
    configured: str | None = None
    #: Whether somebody picked or routed the model.
    named: bool = False
    #: Whether *model* is known, not just taken from an earlier turn's report.
    certain: bool = True
    #: ``"provider/model"`` the server sent the turn to instead, and the target it left.
    moved: str = ""
    origin: str = ""


#: A session's :class:`TurnRecord`, the targets its turn left, and its ``(move, origin)``.
TurnState = tuple[TurnRecord | None, frozenset[str], tuple[str, str] | None]


# AC-2
def classify_failure(
    message: str, *, status: int | None = None, code: str = "native_turn_error"
) -> Reason | None:
    if code == "budget_exhausted":
        return "budget"
    text = f"{message} {code}".lower().replace("_", " ")
    if status is None and (
        match := re.search(r"\b(?:(?:http|status|error code)[: ]+|^)(401|402|403|429)\b", text)
    ):
        status = int(match[1])
    if status in (401, 403):
        return "auth"
    if status == 402 or any(
        token in text
        for token in (
            "insufficient balance",
            "credit balance",
            "out of credits",
            "insufficient credits",
        )
    ):
        return "credit"
    if any(
        token in text
        for token in (
            "usage limit",
            "insufficient quota",
            "quota exceeded",
            "exceeded your current quota",
            "quota exhausted",
            "window exhausted",
        )
    ):
        return "usage_limit"
    # AC-2 ACP capacity errors can carry a bare status or a symbolic code.
    if is_capacity_rejection(text):
        return "rate_limit"
    native = classify_native_turn_error(code, message)
    if native == "model_endpoint_disabled":
        return "endpoint_disabled"
    if native == "budget_exhausted":
        return "budget"
    if status == 429 or native == "rate_limit_exceeded":
        return "rate_limit"
    return None


@dataclass(frozen=True)
class Target:
    tenant: str
    provider: str
    connection: str
    model: str
    quota_pool: str | None = None
    workspace: int = field(default_factory=current_workspace_id)


@dataclass
class Health:
    state: Literal["closed", "open", "half_open"] = "closed"
    reason: Reason | None = None
    failures: int = 0
    open_until: float | None = None
    last_probe: float | None = None
    last_failure: float | None = None
    last_success: float | None = None
    # Quota nearly used up until this time. Read by routing and the UI, never a breaker state.
    low_until: float | None = None

    def unavailable(self, now: float) -> bool:
        return self.state != "closed" and (self.open_until is None or now < self.open_until)

    def blocks(self, now: float) -> bool:
        """Whether this row is open and unexpired at *now*; no end means until reset."""
        return self.unavailable(now)


# AC-3
class AvailabilityRegistry:
    def __init__(self, cooldown: Cooldown | None = None) -> None:
        self.cooldown = cooldown or Cooldown()
        self._lock = Lock()
        self._rows: dict[Target, Health] = {}
        self._seen: OrderedDict[tuple[Target, str], None] = OrderedDict()
        # Rows changed since the last :meth:`take_changes`.
        self._changed: set[Target] = set()

    @staticmethod
    def _pool(target: Target) -> Target:
        return replace(target, model="") if target.quota_pool else target

    def failure(
        self, target: Target, attempt: str, reason: Reason, now: float, retry_after: float = 0
    ) -> bool:
        if reason == "budget":
            return False
        key = self._pool(target) if reason in ("usage_limit", "credit") else target
        with self._lock:
            event = (key, attempt)
            if event in self._seen:
                return False
            self._seen[event] = None
            if len(self._seen) > 4096:
                self._seen.popitem(last=False)
            row = self._rows.setdefault(key, Health())
            if row.state == "open" and row.open_until is None:
                return False
            row.failures = row.failures + 1 if row.reason == reason else 1
            row.reason = reason
            row.last_failure = now
            row.state = "open"
            pressure = self.cooldown.rate_limit
            if not pressure.honor_retry_after:
                retry_after = 0
            delay = {
                "usage_limit": self.cooldown.usage_limit.s,
                "credit": min(self.cooldown.credit.s, self.cooldown.credit.probe_every_s),
                "rate_limit": min(
                    pressure.max_s, pressure.base_s * 2 ** min(63, row.failures - 1)
                ),
            }.get(reason)
            row.open_until = (
                max(row.open_until or now, now + max(delay, retry_after)) if delay else None
            )
            self._changed.add(key)
            return True

    def health(self, target: Target) -> Health:
        with self._lock:
            return replace(self._effective(target))

    def seed(self, target: Target, reason: Reason, open_until: float | None) -> None:
        """Open *target* until *open_until* without counting a failure (shared pre-check).

        ``None`` keeps it open until a reset.
        """
        key = self._pool(target) if reason in ("usage_limit", "credit") else target
        with self._lock:
            row = self._rows.setdefault(key, Health())
            if row.state != "closed" and (
                row.open_until is None or (open_until is not None and row.open_until >= open_until)
            ):
                return
            row.state = "open"
            row.reason = reason
            row.open_until = open_until

    def mark_low(self, target: Target, low_until: float) -> None:
        with self._lock:
            self._rows.setdefault(self._pool(target), Health()).low_until = low_until
            self._changed.add(self._pool(target))

    def clear_low(self, target: Target) -> None:
        with self._lock:
            row = self._rows.get(self._pool(target))
            if row is not None and row.low_until is not None:
                row.low_until = None
                self._changed.add(self._pool(target))

    def rows(self) -> list[tuple[Target, Health]]:
        """Copies of every stored row, pool rows included."""
        with self._lock:
            return [(key, replace(row)) for key, row in self._rows.items()]

    # AC-18
    def restore(self, rows: Sequence[tuple[Target, Health]]) -> None:
        """Take over stored rows; a row this process already knows wins."""
        with self._lock:
            for target, health in rows:
                self._rows.setdefault(target, health)

    def take_changes(self, workspace: int) -> list[tuple[Target, Health | None]]:
        """Rows of *workspace* to store; ``None`` means the row is gone."""
        with self._lock:
            changed = {target for target in self._changed if target.workspace == workspace}
            self._changed -= changed
            return [
                (key, replace(self._rows[key]) if key in self._rows else None) for key in changed
            ]

    def keep_changes(self, targets: Iterable[Target]) -> None:
        """Store these rows with the next save, because this one failed."""
        with self._lock:
            self._changed.update(targets)

    def _effective(self, target: Target) -> Health:
        row = self._rows.get(target, Health())
        pool = self._rows.get(self._pool(target))
        return pool if pool and pool.state != "closed" else row

    def reserve_probe(self, target: Target, now: float, lease_s: float | None = None) -> bool:
        """Claim the one probe of an expired target; a lease lets a lost probe be retried."""
        with self._lock:
            row = self._effective(target)
            lost = (
                lease_s is not None
                and row.state == "half_open"
                and now >= (row.last_probe or 0) + lease_s
            )
            if (
                (row.state != "open" and not lost)
                or row.open_until is None
                or now < row.open_until
            ):
                return False
            row.state = "half_open"
            row.last_probe = now
            return True

    def release_probe(self, target: Target) -> None:
        with self._lock:
            row = self._effective(target)
            if row.state == "half_open":
                row.state = "open"

    def success(self, target: Target, now: float) -> None:
        with self._lock:
            for key in {target, self._pool(target)}:
                row = self._rows.setdefault(key, Health())
                if row.state != "open" or (row.open_until is not None and now >= row.open_until):
                    if (
                        row.state != "closed"
                        or now - (row.last_success or 0) >= _SUCCESS_SAVE_INTERVAL_S
                    ):
                        self._changed.add(key)
                    self._rows[key] = Health(
                        last_success=now,
                        last_probe=row.last_probe,
                        last_failure=row.last_failure,
                        low_until=row.low_until,
                    )

    def reset(self, target: Target) -> None:
        with self._lock:
            for key in {target, self._pool(target)}:
                if self._rows.pop(key, None) is not None:
                    self._changed.add(key)

    def any_unavailable(
        self,
        provider: str,
        model: str,
        workspace_id: int | None = None,
        *,
        now: float | None = None,
    ) -> bool:
        """Return True if any recorded health entry for *provider*+*model* is still unavailable.

        When *workspace_id* is given, restricts the check to that workspace's
        targets.  Without it, checks across all workspaces (conservative:
        excludes the model if it is down anywhere — accepted limitation, noted
        in the PR).
        """
        now = time.time() if now is None else now
        with self._lock:
            return any(
                t.provider == provider
                and t.model in (model, "")
                and h.unavailable(now)
                and (workspace_id is None or t.workspace == workspace_id)
                for t, h in self._rows.items()
            )


# AC-13, AC-15
@dataclass(frozen=True)
class SwitchPreview:
    chain_id: str
    reason: Reason
    current: Entry
    candidate: Entry
    skipped_before_request: bool = False

    def verdict(self) -> dict[str, str | bool]:
        origin = f"{self.current.provider}/{self.current.model}"
        destination = f"{self.candidate.provider}/{self.candidate.model}"
        verdict: dict[str, str | bool] = {
            "router_source": "fallback",
            "source": "fallback",
            "applied": False,
            "reason": self.reason,
            "chain_id": self.chain_id,
            "from_target": origin,
            "would_switch_to": destination,
            "rationale": f"{self.chain_id} · {self.reason} · {origin} → {destination}",
        }
        if self.skipped_before_request:
            verdict["skipped_before_request"] = True
        return verdict


#: A failed target is attributed to a session failure only within this window (NFR-009).
_FAILURE_NOTE_TTL_S = 120.0
#: How long one turn owns the probe of a recovering target before another may try.
PROBE_LEASE_S = 120.0
#: A success is stored at most this often per target; a state change always is.
_SUCCESS_SAVE_INTERVAL_S = 60.0


# AC-3, AC-18
def config_fingerprint(*sections: object) -> str:
    """Identify the provider configuration without storing any of its values."""
    encoded = json.dumps(sections, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


class ProviderMonitor:
    def __init__(
        self,
        settings: Fallback,
        store: ProviderHealthStore | None = None,
        fingerprint: str = "",
    ) -> None:
        """
        :param store: Keeps the breakers across restarts; ``None`` keeps them in memory.
        :param fingerprint: Identifies the provider configuration. Rows that wait for a
            configuration change (``auth``, ``endpoint_disabled``) end when it differs.
        """
        self.settings = settings
        self._store = store
        self._fingerprint = fingerprint
        self._loaded: set[int] = set()
        self._store_lock = Lock()
        self._save_failed = False
        # The target each session currently probes for everyone (AC-3).
        self._probes: dict[tuple[int, str], tuple[Target, float, bool]] = {}
        # The targets an executor reported to have left during a session's current turn.
        self._reported: OrderedDict[tuple[int, str], frozenset[str]] = OrderedDict()
        self._moved: OrderedDict[tuple[int, str], tuple[str, str]] = OrderedDict()
        # What each running turn runs on, and the message its runner holds for the next one.
        self._turns: OrderedDict[tuple[int, str], TurnRecord] = OrderedDict()
        self._queued: OrderedDict[tuple[int, str], TurnRecord] = OrderedDict()
        #: Set by the app once scheduled tasks are available (AC-14).
        self.resumes: ResumeScheduler | None = None
        self.registry = AvailabilityRegistry(settings.cooldown)
        self.chains = chain_entries(settings)
        self._lock = Lock()
        # (Workspace, session id) -> (tenant, target, time, retry hint).
        self._failed_targets: OrderedDict[tuple[int, str], tuple[str, str, float, float]] = (
            OrderedDict()
        )
        self._low_warned: set[tuple[str, str, float | None]] = set()

    # AC-18
    def load(self) -> None:
        """Read the workspace's stored rows once. Blocking; a failure keeps memory only."""
        workspace = current_workspace_id()
        if self._store is None or workspace in self._loaded:
            return
        with self._store_lock:
            if workspace in self._loaded:
                return
            try:
                rows = []
                for raw_target, raw_health in self._store.load():
                    fingerprint = raw_health.pop("fingerprint", "")
                    health = Health(**raw_health)
                    if (
                        health.reason in ("auth", "endpoint_disabled")
                        and fingerprint != self._fingerprint
                    ):
                        continue
                    rows.append((Target(**raw_target, workspace=workspace), health))
                self.registry.restore(rows)
            except Exception:
                logging.getLogger(__name__).warning(
                    "Stored provider health is unavailable", exc_info=True
                )
            self._loaded.add(workspace)

    def save(self) -> None:
        """Store what changed since the last call. Blocking."""
        changes = self.registry.take_changes(current_workspace_id())
        if self._store is None or not changes:
            return

        def key(target: Target) -> dict[str, Any]:
            return {k: v for k, v in asdict(target).items() if k != "workspace"}

        try:
            with self._store_lock:
                self._store.save(
                    [
                        (
                            key(target),
                            asdict(health) | {"fingerprint": self._fingerprint}
                            if health is not None
                            else None,
                        )
                        for target, health in changes
                    ],
                    int(time.time()),
                )
        except Exception:
            self.registry.keep_changes(target for target, _ in changes)
            # Every later save tries again; one warning per outage is enough.
            if not self._save_failed:
                logging.getLogger(__name__).warning(
                    "Provider health was not stored", exc_info=True
                )
            self._save_failed = True
        else:
            self._save_failed = False

    def available_at(self, tenant: str, provider: str, model: str, now: float) -> float | None:
        """When this target may be tried again; ``None`` while it waits for a reset."""
        target = self.target(tenant, provider, model) or Target(tenant, provider, provider, model)
        health = self.registry.health(target)
        return health.open_until if health.blocks(now) else now

    @property
    def precheck_enforced(self) -> bool:
        """Whether turns get a health snapshot (FR-004)."""
        return self.settings.precheck.enabled and self.settings.mode == "enforce"

    def targets(self, tenant: str) -> list[Target]:
        return list(
            dict.fromkeys(
                Target(tenant, entry.provider, entry.provider, entry.model, entry.quota_pool)
                for chain in self.chains.values()
                for entry in chain
            )
        )

    def target(self, tenant: str, provider: str, model: str) -> Target | None:
        """The chain target for *provider* and *model*, with its quota pool."""
        return next(
            (
                target
                for target in self.targets(tenant)
                if target.provider == provider and target.model == model
            ),
            None,
        )

    # AC-3
    def claim(
        self, target: Target, session_id: str | None, now: float, *, own: bool = False
    ) -> bool:
        """Whether a turn may use *target* now; claims its one probe when it is recovering."""
        if self.registry.health(target).state == "closed":
            return True
        if not self.registry.reserve_probe(target, now, PROBE_LEASE_S):
            return False
        if session_id is not None:
            with self._lock:
                self._probes[(current_workspace_id(), session_id)] = (target, now, own)
        return True

    # FR-004
    def snapshot(
        self,
        tenant: str,
        now: float,
        wanted: Sequence[Target] = (),
        session_id: str | None = None,
        own: Target | None = None,
    ) -> list[dict[str, Any]]:
        """Open, unexpired chain targets of *tenant*, with relative durations only.

        :param wanted: The targets this turn would use, in order. The turn gets the one
            probe of the first recovering target among them (AC-3); other turns see that
            target as blocked until the probe reports or its lease ends.
        :param session_id: The session whose finished turn ends that probe.
        :param own: The target the turn runs on unless it reports a move.
        """
        probing: Target | None = None
        if session_id is not None:
            # A turn that ended without a result must not answer for this one.
            self.finish_probe(session_id, now, answered=False)
        for target in wanted:
            health = self.registry.health(target)
            if health.state == "closed":
                break
            if self.claim(target, session_id, now, own=target == own):
                probing = target
                break
        rows = []
        for target in self.targets(tenant):
            health = self.registry.health(target)
            until = health.open_until
            if health.state == "half_open" and health.last_probe is not None:
                if probing is not None and (
                    target == probing
                    or (
                        target.quota_pool is not None
                        and (target.provider, target.quota_pool)
                        == (probing.provider, probing.quota_pool)
                    )
                ):
                    continue
                until = max(until or now, health.last_probe + PROBE_LEASE_S)
                if until <= now:
                    continue
            elif not health.blocks(now):
                continue
            if health.reason is None:
                continue
            rows.append(
                {
                    "provider": target.provider,
                    "model": target.model,
                    "quota_pool": target.quota_pool,
                    "reason": health.reason,
                    "open_for_s": None if until is None else round(until - now, 3),
                }
            )
        return rows

    # FR-002, FR-019
    def record_decision(self, tenant: str, item: Mapping[str, Any], now: float) -> bool:
        """Record the failed origin of an executor fallback decision in the shared registry."""
        reason = item.get("reason")
        source = item.get("from_target")
        if (
            item.get("router_source") != "fallback"
            or reason not in SWITCH_REASONS
            or item.get("skipped_before_request") is True
            or not isinstance(source, str)
            or "/" not in source
        ):
            return False
        provider, model = source.split("/", 1)
        target = self.target(tenant, provider, model) or Target(tenant, provider, provider, model)
        attempt = str(item.get("decision_id") or source)
        return self.registry.failure(target, attempt, cast(Reason, reason), now)

    # FR-011
    def note_failed_target(
        self,
        session_id: str,
        tenant: str,
        target: str,
        now: float,
        *,
        replace: bool = True,
        retry_after: float = 0,
    ) -> None:
        """Remember the target a session's turn last failed on, for ``session.failed``.

        A provider *retry_after* hint is kept even when an earlier note wins the target.
        """
        key = (current_workspace_id(), session_id)
        with self._lock:
            noted = self._failed_targets.get(key)
            if not replace and noted is not None:
                if retry_after > 0:
                    self._failed_targets[key] = (*noted[:3], retry_after)
                return
            self._failed_targets.pop(key, None)
            self._failed_targets[key] = (tenant, target, now, retry_after)
            while len(self._failed_targets) > 4096:
                self._failed_targets.popitem(last=False)

    def failed_target(self, session_id: str) -> tuple[str, str] | None:
        """``(tenant, "provider/model")`` a session's turn just failed on, if known."""
        with self._lock:
            noted = self._failed_targets.get((current_workspace_id(), session_id))
        return (noted[0], noted[1]) if noted is not None else None

    # AC-3
    def finish_probe(
        self, session_id: str, now: float, *, answered: bool = True, model: str | None = None
    ) -> None:
        """End the probe of *session_id*: close its breaker, or let the next turn probe.

        Only the target that served the turn counts: the one it moved to, else its own.

        :param model: The model the harness reported, if any.
        """
        with self._lock:
            target, since, own = self._probes.pop(
                (current_workspace_id(), session_id), (None, 0.0, False)
            )
        if target is None:
            return
        health = self.registry.health(target)
        if health.state != "half_open" or health.last_probe != since:
            return
        name = f"{target.provider}/{target.model}"
        moved = self.moved(session_id)
        served = name == moved if moved else own and name not in self.reported(session_id)
        if model != target.model and any(model == other.model for other in self.targets("")):
            # Another model of the chains answered.
            served = False
        if answered and served:
            self.registry.success(target, now)
        else:
            self.registry.release_probe(target)

    def note_report(self, session_id: str, target: str) -> None:
        """Remember that the running turn of *session_id* left ``"provider/model"``."""
        key = (current_workspace_id(), session_id)
        with self._lock:
            self._reported[key] = self._reported.pop(key, frozenset()) | {target}
            while len(self._reported) > 4096:
                self._reported.popitem(last=False)

    def note_move(self, session_id: str, target: str, origin: str = "") -> None:
        """Remember that the running turn of *session_id* continues on ``"provider/model"``.

        :param origin: The target the server sent it away from before any request.
        """
        key = (current_workspace_id(), session_id)
        with self._lock:
            self._moved.pop(key, None)
            self._moved[key] = (target, origin)
            while len(self._moved) > 4096:
                self._moved.popitem(last=False)

    def start_turn(self, session_id: str, turn: TurnRecord | None) -> TurnState:
        """Record the turn that starts now and forget all of an earlier one.

        :param turn: ``None`` if the server cannot tell what it runs on.
        :returns: What was recorded before, for :meth:`queue_turn`.
        """
        key = (current_workspace_id(), session_id)
        with self._lock:
            before = (
                self._turns.pop(key, None),
                self._reported.pop(key, frozenset()),
                self._moved.pop(key, None),
            )
            self._queued.pop(key, None)
            self._install(key, turn)
        return before

    def queue_turn(
        self, session_id: str, turn: TurnRecord | None, running: TurnState | None = None
    ) -> None:
        """Keep *turn* for later: the runner holds its message until the running turn ends.

        The runner sends all held messages as one turn with the settings of the last one.

        :param running: The state of the running turn, if *turn* was recorded over it.
        """
        key = (current_workspace_id(), session_id)
        with self._lock:
            if running is not None:
                self._turns.pop(key, None)
                self._moved.pop(key, None)
                before, reported, moved = running
                if before is not None:
                    self._turns[key] = before
                if reported:
                    self._reported[key] = reported
                if moved is not None:
                    self._moved[key] = moved
            self._queued.pop(key, None)
            if turn is not None:
                self._queued[key] = turn
                while len(self._queued) > 4096:
                    self._queued.popitem(last=False)

    def end_turn(self, session_id: str) -> frozenset[str]:
        """Forget the ended turn; a held message now runs. Returns the targets it left."""
        key = (current_workspace_id(), session_id)
        with self._lock:
            left = self._reported.pop(key, frozenset())
            self._moved.pop(key, None)
            self._turns.pop(key, None)
            self._install(key, self._queued.pop(key, None))
        return left

    def _install(self, key: tuple[int, str], turn: TurnRecord | None) -> None:
        """Make *turn* the running one. Call with the lock held."""
        if turn is None:
            return
        self._turns[key] = turn
        if turn.moved:
            self._moved[key] = (turn.moved, turn.origin)
        for records in (self._turns, self._moved):
            while len(records) > 4096:
                records.popitem(last=False)

    def turn(self, session_id: str) -> TurnRecord | None:
        """What the running turn runs on, see :meth:`start_turn`."""
        with self._lock:
            return self._turns.get((current_workspace_id(), session_id))

    def moved(self, session_id: str) -> str | None:
        """The target the running turn moved to, ``None`` while it is on its own."""
        with self._lock:
            noted = self._moved.get((current_workspace_id(), session_id))
        return noted[0] if noted is not None else None

    def moved_from(self, session_id: str) -> str | None:
        """The target the server kept the running turn away from, if it did."""
        with self._lock:
            noted = self._moved.get((current_workspace_id(), session_id))
        return (noted[1] or None) if noted is not None else None

    def reported(self, session_id: str) -> frozenset[str]:
        """The targets the running turn left; empty when its executor has no fallback plan."""
        with self._lock:
            return self._reported.get((current_workspace_id(), session_id), frozenset())

    def forget_failed_target(self, session_id: str) -> None:
        with self._lock:
            self._failed_targets.pop((current_workspace_id(), session_id), None)

    def quota_block(self, session_id: str, reason: str, now: float) -> dict[str, Any]:
        """``{reason, target, retry_after_at}`` for a quota failure of *session_id*."""
        with self._lock:
            noted = self._failed_targets.pop((current_workspace_id(), session_id), None)
        target = retry_at = None
        if noted is not None and now - noted[2] <= _FAILURE_NOTE_TTL_S:
            tenant, target, noted_at, hint = noted
            provider, _, model = target.partition("/")
            # The provider's own retry hint wins over the breaker cooldown.
            retry_at = (
                noted_at + hint if hint > 0 else self.open_until(tenant, provider, model, now)
            )
        return {
            "reason": reason,
            "target": target,
            "retry_after_at": (
                datetime.fromtimestamp(retry_at, UTC).isoformat().replace("+00:00", "Z")
                if retry_at is not None
                else None
            ),
        }

    # FR-007
    def record_quota(
        self, tenant: str, pool: str, used_percent: float, resets_at: float | None, now: float
    ) -> bool:
        """Mark *pool* low until its window resets, or clear it. Returns whether it is low."""
        target = Target(tenant, pool, pool, "", quota_pool=pool)
        threshold = self.settings.precheck.low_used_percent
        if used_percent >= threshold and resets_at is not None and resets_at > now:
            self.registry.mark_low(target, resets_at)
            key = (tenant, pool, resets_at)
            with self._lock:
                first = key not in self._low_warned
                self._low_warned.add(key)
                if len(self._low_warned) > 1024:
                    self._low_warned.clear()
            if first:
                logging.getLogger(__name__).warning(
                    "quota low, no eligible fallback: pool=%s used=%.0f%%", pool, used_percent
                )
            return True
        self.registry.clear_low(target)
        return False

    def open_until(self, tenant: str, provider: str, model: str, now: float) -> float | None:
        """Epoch seconds until which this target is open, or ``None``."""
        target = self.target(tenant, provider, model) or Target(tenant, provider, provider, model)
        health = self.registry.health(target)
        return health.open_until if health.blocks(now) else None

    def preview(
        self, target: Target, reason: Reason, *, now: float | None = None
    ) -> SwitchPreview | None:
        """The next available chain entry after *target*, as an unapplied switch."""
        if not self.settings.max_switches_per_turn or self.settings.provider_allowlist:
            return None
        now = time.time() if now is None else now
        current = Entry(provider=target.provider, model=target.model)
        matches = [
            name
            for name, chain in self.chains.items()
            if any(entry.same_target(current) for entry in chain)
        ]
        if len(matches) != 1:
            return None
        chain = self.chains[matches[0]]
        position = next(index for index, entry in enumerate(chain) if entry.same_target(current))
        for entry in chain[position + 1 :]:
            if entry.provider in self.settings.deny_providers or (
                reason == "credit" and entry.provider == target.provider
            ):
                continue
            candidate = Target(
                target.tenant, entry.provider, entry.provider, entry.model, entry.quota_pool
            )
            if not self.registry.health(candidate).unavailable(now):
                logging.getLogger(__name__).info(
                    "provider failure reason=%s would_switch_to=%s/%s",
                    reason,
                    entry.provider,
                    entry.model,
                )
                return SwitchPreview(matches[0], reason, current, entry)
        return None

    def observe(
        self,
        target: Target,
        attempt: str,
        reason: Reason | None,
        now: float,
        retry_after: float = 0,
    ) -> SwitchPreview | None:
        canonical = self.target(target.tenant, target.provider, target.model)
        if canonical is None:
            return None
        if reason is None:
            self.registry.success(canonical, now)
            return None
        if (
            not self.registry.failure(canonical, attempt, reason, now, retry_after)
            # AC-13 Only observation mode predicts a target.
            or self.settings.mode != "observe"
        ):
            return None
        return self.preview(canonical, reason, now=now)


_Candidate = TypeVar("_Candidate")


def _model_id(candidate: object) -> str:
    return candidate if isinstance(candidate, str) else str(getattr(candidate, "id", ""))


# FR-010
def eligible_models(
    monitor: ProviderMonitor | None,
    tenant: str | None,
    candidates: Mapping[str, Sequence[_Candidate]],
    now: float,
) -> dict[str, list[_Candidate]]:
    """Drop models with an open or low shared row; keep the input if that empties it.

    *candidates* maps a harness (or worker) name to model ids or catalog rows with
    an ``id``. A pool row (no model) blocks the chain entries in that pool and every
    model offered by a harness named after the pool's provider.
    """
    unchanged = {name: list(models) for name, models in candidates.items()}
    # FR-008 Observe mode changes no target.
    if monitor is None or tenant is None or not monitor.precheck_enforced:
        return unchanged
    workspace = current_workspace_id()
    blocked_models: set[str] = set()
    blocked_providers: set[str] = set()
    for target, health in monitor.registry.rows():
        if target.tenant != tenant or target.workspace != workspace:
            continue
        if not (health.blocks(now) or (health.low_until or 0) > now):
            continue
        if target.model:
            blocked_models.add(target.model)
            continue
        blocked_providers.add(target.provider)
        blocked_models.update(
            entry.model
            for chain in monitor.chains.values()
            for entry in chain
            if entry.provider == target.provider and entry.quota_pool == target.quota_pool
        )
    if not blocked_models and not blocked_providers:
        return unchanged

    def harness_blocked(name: str) -> bool:
        return any(
            name == provider or name.startswith(f"{provider}-") for provider in blocked_providers
        )

    filtered = {
        name: [model for model in models if _model_id(model) not in blocked_models]
        for name, models in candidates.items()
        if not harness_blocked(name)
    }
    filtered = {name: models for name, models in filtered.items() if models}
    return filtered or unchanged
