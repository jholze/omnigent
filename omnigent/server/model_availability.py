"""Account-scoped provider health (AC-2, AC-3)."""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import Literal

from omnigent.db.db_models import current_workspace_id
from omnigent.fallback import Cooldown, Entry, Fallback
from omnigent.llms.errors import is_capacity_rejection
from omnigent.runner.launch_failure import classify_native_turn_error

Reason = Literal["rate_limit", "usage_limit", "credit", "auth", "endpoint_disabled", "budget"]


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
                        last_success=now, last_probe=row.last_probe, last_failure=row.last_failure
                    )

    def reset(self, target: Target) -> None:
        with self._lock:
            self._rows.pop(target, None)
            self._rows.pop(self._pool(target), None)

    def any_unavailable(self, provider: str, model: str, workspace_id: int | None = None) -> bool:
        """Return True if any recorded health entry for *provider*+*model* is not closed.

        When *workspace_id* is given, restricts the check to that workspace's
        targets.  Without it, checks across all workspaces (conservative:
        excludes the model if it is down anywhere — accepted limitation, noted
        in the PR).
        """
        with self._lock:
            return any(
                t.provider == provider
                and t.model in (model, "")
                and h.state != "closed"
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

    def verdict(self) -> dict[str, str | bool]:
        origin = f"{self.current.provider}/{self.current.model}"
        destination = f"{self.candidate.provider}/{self.candidate.model}"
        return {
            "router_source": "fallback",
            "source": "fallback",
            "applied": False,
            "reason": self.reason,
            "chain_id": self.chain_id,
            "from_target": origin,
            "would_switch_to": destination,
            "rationale": f"{self.chain_id} · {self.reason} · {origin} → {destination}",
        }


class ProviderMonitor:
    def __init__(self, settings: Fallback) -> None:
        self.settings = settings
        self.registry = AvailabilityRegistry(settings.cooldown)
        self.chains = {
            name: chain if isinstance(chain, list) else chain.entries
            for name, chain in settings.chains.items()
        }

    def targets(self, tenant: str) -> list[Target]:
        return list(
            dict.fromkeys(
                Target(tenant, entry.provider, entry.provider, entry.model)
                for chain in self.chains.values()
                for entry in chain
            )
        )

    def observe(
        self,
        target: Target,
        attempt: str,
        reason: Reason | None,
        now: float,
        retry_after: float = 0,
    ) -> SwitchPreview | None:
        if target not in self.targets(target.tenant):
            return None
        if reason is None:
            self.registry.success(target, now)
            return None
        if (
            not self.registry.failure(target, attempt, reason, now, retry_after)
            # AC-13 Only observation mode predicts a target.
            or self.settings.mode != "observe"
            or not self.settings.max_switches_per_turn
        ):
            return None
        current = Entry(provider=target.provider, model=target.model)
        matches = [name for name, chain in self.chains.items() if current in chain]
        if len(matches) != 1 or self.settings.provider_allowlist:
            return None
        chain = self.chains[matches[0]]
        for entry in chain[chain.index(current) + 1 :]:
            if entry.provider in self.settings.deny_providers or (
                reason == "credit" and entry.provider == target.provider
            ):
                continue
            candidate = Target(target.tenant, entry.provider, entry.provider, entry.model)
            if self.registry.health(candidate).state == "closed":
                logging.getLogger(__name__).info(
                    "provider failure reason=%s would_switch_to=%s/%s",
                    reason,
                    entry.provider,
                    entry.model,
                )
                return SwitchPreview(matches[0], reason, current, entry)
        return None
