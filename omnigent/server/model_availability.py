"""Account-scoped provider health (AC-2, AC-3)."""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from threading import Lock
from typing import Any, Literal, TypeVar, cast

from omnigent.db.db_models import current_workspace_id
from omnigent.fallback import Cooldown, Entry, Fallback, chain_entries
from omnigent.llms.errors import is_capacity_rejection
from omnigent.runner.launch_failure import classify_native_turn_error

Reason = Literal["rate_limit", "usage_limit", "credit", "auth", "endpoint_disabled", "budget"]
#: Reasons that mean a target has no quota left; only these feed the shared pre-check.
QUOTA_REASONS: frozenset[str] = frozenset({"credit", "usage_limit", "rate_limit"})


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
        """Whether this row is open and unexpired at *now*."""
        return self.state != "closed" and self.open_until is not None and self.open_until > now


# AC-3
class AvailabilityRegistry:
    def __init__(self, cooldown: Cooldown | None = None) -> None:
        self.cooldown = cooldown or Cooldown()
        self._lock = Lock()
        self._rows: dict[Target, Health] = {}
        self._seen: OrderedDict[tuple[Target, str], None] = OrderedDict()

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
            return True

    def health(self, target: Target) -> Health:
        with self._lock:
            return replace(self._effective(target))

    def seed(self, target: Target, reason: Reason, open_until: float) -> None:
        """Open *target* until *open_until* without counting a failure (shared pre-check)."""
        key = self._pool(target) if reason in ("usage_limit", "credit") else target
        with self._lock:
            row = self._rows.setdefault(key, Health())
            if row.state != "closed" and (row.open_until is None or row.open_until >= open_until):
                return
            row.state = "open"
            row.reason = reason
            row.open_until = open_until

    def mark_low(self, target: Target, low_until: float) -> None:
        with self._lock:
            self._rows.setdefault(self._pool(target), Health()).low_until = low_until

    def clear_low(self, target: Target) -> None:
        with self._lock:
            row = self._rows.get(self._pool(target))
            if row is not None:
                row.low_until = None

    def rows(self) -> list[tuple[Target, Health]]:
        """Copies of every stored row, pool rows included."""
        with self._lock:
            return [(key, replace(row)) for key, row in self._rows.items()]

    def _effective(self, target: Target) -> Health:
        row = self._rows.get(target, Health())
        pool = self._rows.get(self._pool(target))
        return pool if pool and pool.state != "closed" else row

    def reserve_probe(self, target: Target, now: float) -> bool:
        with self._lock:
            row = self._effective(target)
            if row.state != "open" or row.open_until is None or now < row.open_until:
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
                    self._rows[key] = Health(
                        last_success=now,
                        last_probe=row.last_probe,
                        last_failure=row.last_failure,
                        low_until=row.low_until,
                    )

    def reset(self, target: Target) -> None:
        with self._lock:
            self._rows.pop(target, None)
            self._rows.pop(self._pool(target), None)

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


class ProviderMonitor:
    def __init__(self, settings: Fallback) -> None:
        self.settings = settings
        self.registry = AvailabilityRegistry(settings.cooldown)
        self.chains = chain_entries(settings)
        self._lock = Lock()
        # (Workspace, session id) -> (tenant, target, time, retry hint).
        self._failed_targets: OrderedDict[tuple[int, str], tuple[str, str, float, float]] = (
            OrderedDict()
        )
        self._low_warned: set[tuple[str, str, float | None]] = set()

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

    # FR-004
    def snapshot(self, tenant: str, now: float) -> list[dict[str, Any]]:
        """Open, unexpired chain targets of *tenant*, with relative durations only."""
        rows = []
        for target in self.targets(tenant):
            health = self.registry.health(target)
            if not health.blocks(now) or health.reason is None:
                continue
            assert health.open_until is not None
            rows.append(
                {
                    "provider": target.provider,
                    "model": target.model,
                    "quota_pool": target.quota_pool,
                    "reason": health.reason,
                    "open_for_s": round(health.open_until - now, 3),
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
            or reason not in QUOTA_REASONS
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
