"""Bounded per-session replay at the executor event boundary."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import replace
from typing import Any

from omnigent.fallback import Chain, Entry, TurnDirective, TurnPlan
from omnigent.inner.executor import ExecutorError, ExecutorEvent, FallbackDecision, TurnComplete
from omnigent.server.model_availability import (
    SWITCH_REASONS,
    AvailabilityRegistry,
    Target,
    classify_failure,
)
from omnigent.spec.types import RetryPolicy
from omnigent.util.reasoning_effort import (
    EFFORT_SOURCE_CALLER,
    EFFORT_SOURCE_SMART_ROUTING,
    ModelEffortCaps,
    clamp_effort_to_target,
)

_logger = logging.getLogger(__name__)

#: A local failure this recent survives a snapshot that does not list it yet (R-7).
_LOCAL_FAILURE_GRACE_S = 5.0
#: Rough English-text ratio; only keeps a turn off a window it clearly exceeds.
_CHARS_PER_TOKEN = 4
STRICT_CHAIN_ERROR = "The strict fallback chain of this session has no usable provider."


def _text_length(message: Mapping[str, Any]) -> int:
    """Characters of a message's text; images and files are not counted."""
    content = message.get("content")
    if isinstance(content, str):
        return len(content)
    if not isinstance(content, list):
        return 0
    return sum(
        len(block["text"])
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    )


# AC-6
def strict_chain_error(extra: object) -> ExecutorError | None:
    """Refuse a turn outside of its strict chain, for an executor without a plan."""
    raw = extra.get("fallback") if isinstance(extra, dict) else None
    if not isinstance(raw, dict) or raw.get("outside") is not True:
        return None
    return ExecutorError(
        message=STRICT_CHAIN_ERROR,
        retryable=False,
        preserve_session=True,
    )


# AC-9
class InvalidBinding(Exception):
    """No provider request was made."""


class TurnFallback:
    def __init__(self, plan: TurnPlan) -> None:
        self.plan = plan
        self._defer: int | None = None
        self._invalid: set[int] = set()
        self.registry = AvailabilityRegistry(plan.cooldown)
        self.effect_seen = False
        self.cancelled = False
        # Fallback model -> the effort it runs at, where that differs from the turn's.
        self.changed_efforts: dict[str, str] = {}
        self.effort_source = EFFORT_SOURCE_CALLER
        self.directive: TurnDirective | None = None
        # The model this turn starts on, when the request names one.
        self.turn_model: str | None = None
        self._has_tools = False
        self._context_tokens = 0

    def entries(self) -> list[Entry]:
        origin = Entry(
            provider=self.plan.primary,
            model=self.turn_model or self.plan.model,
            quota_pool=self.plan.quota_pool,
        )
        return [origin, *self.plan.alternatives]

    # AC-16
    def begin_turn(
        self,
        extra: object,
        *,
        model: str | None = None,
        messages: Sequence[Mapping[str, Any]] = (),
        tools: Sequence[object] = (),
        system_prompt: str = "",
    ) -> None:
        """Take over the turn's directive, health snapshot and what a target must support."""
        self.turn_model = model
        self._has_tools = bool(tools)
        text = len(system_prompt) + sum(_text_length(message) for message in messages)
        self._context_tokens = text // _CHARS_PER_TOKEN
        raw = extra.get("fallback") if isinstance(extra, dict) else None
        try:
            self.directive = None if raw is None else TurnDirective.model_validate(raw)
        except ValueError:
            # Without a readable decision nothing may leave the session's own target.
            _logger.warning("Ignoring unusable fallback directive; switching is off this turn")
            self.directive = TurnDirective(switch=False)
        self.sync_turn(extra)

    def _supported(self, entry: Entry) -> bool:
        if self._has_tools and not entry.tools:
            return False
        return entry.context_window is None or self._context_tokens < entry.context_window

    # AC-6, AC-7, AC-16, AC-17
    def _order(self, entries: list[Entry]) -> list[int]:
        """Indices into *entries* this turn may use, in order; empty means none is allowed."""
        directive = self.directive
        legacy = self.plan.default if self.plan.default is not None else len(entries) - 1
        chain: Chain | None = None
        if directive is None:
            switch = not self.plan.needs_directive
            order = list(range(legacy + 1))
        else:
            switch = directive.switch
            chain = self.plan.chains.get(directive.chain_id or "")
            strict = directive.strict or (chain is not None and chain.strict)
            if directive.chain_id is None:
                order = list(range(legacy + 1))
            elif chain is None:
                order = [] if strict else [0]
            else:
                start = next(
                    (i for i, e in enumerate(chain.entries) if e.same_target(entries[0])), None
                )
                later = chain.entries if start is None else chain.entries[start + 1 :]
                bound = [
                    index
                    for entry in later
                    for index in range(1, len(entries))
                    if entries[index].same_target(entry)
                ]
                # A target outside its chain may only be used when the chain is not strict.
                order = bound if strict and start is None else [0, *bound]
        allowed = directive.providers if directive is not None else None
        kept: list[int] = []
        seen: set[str] = set()
        for index in order:
            entry = entries[index]
            if index and (
                entry.provider in seen
                or index in self._invalid
                or (allowed is not None and entry.provider not in allowed)
                or not self._supported(entry)
            ):
                continue
            seen.add(entry.provider)
            kept.append(index)
        return kept if switch and self.plan.switches else kept[:1]

    def _usable(self, entries: list[Entry]) -> list[Entry]:
        return [entries[index] for index in self._order(entries)]

    @staticmethod
    def target(entry: Entry) -> Target:
        return Target("session", entry.provider, entry.provider, entry.model, entry.quota_pool)

    def fit_effort(
        self, effort: object, *, harness: str, model: str, routed: bool = False
    ) -> str | None:
        """Fit the turn's effort to a fallback model; ``None`` leaves its default."""
        self.effort_source = EFFORT_SOURCE_SMART_ROUTING if routed else EFFORT_SOURCE_CALLER
        caps = None
        if self.plan.effort_caps is not None:
            caps = ModelEffortCaps(
                fallback={
                    name: cap.fallback
                    for name, cap in self.plan.effort_caps.items()
                    if cap.fallback is not None
                },
                unsupported={
                    name: frozenset(cap.unsupported) for name, cap in self.plan.effort_caps.items()
                },
            )
        fitted = clamp_effort_to_target(effort, harness=harness, model=model, caps=caps)
        self.changed_efforts.pop(model, None)
        if fitted is not None and fitted != effort:
            self.changed_efforts[model] = fitted
        return fitted

    # FR-005
    def sync(self, rows: object) -> None:
        """Mirror the server's shared health snapshot into this plan's registry.

        ``None`` means an older server sent no snapshot, so local health is kept.
        """
        if rows is None:
            return
        if not isinstance(rows, list):
            raise TypeError("provider_health must be a list")
        now = time.monotonic()
        for entry in self.entries():
            target = self.target(entry)
            match = next(
                (
                    row
                    for row in rows
                    if isinstance(row, dict)
                    and row.get("provider") == entry.provider
                    and (
                        row.get("model") == entry.model
                        or (
                            row.get("reason") in ("usage_limit", "credit")
                            and entry.quota_pool
                            and row.get("quota_pool") == entry.quota_pool
                        )
                    )
                    and row.get("reason") in SWITCH_REASONS
                    and (
                        # An explicit ``None`` blocks the target until it is reset.
                        row.get("open_for_s", 0) is None
                        or (
                            isinstance(row.get("open_for_s"), (int, float))
                            and row["open_for_s"] > 0
                        )
                    )
                ),
                None,
            )
            if match is not None:
                open_for = match["open_for_s"]
                self.registry.seed(
                    target, match["reason"], None if open_for is None else now + float(open_for)
                )
                continue
            health = self.registry.health(target)
            if (
                health.state != "closed"
                and health.reason in SWITCH_REASONS
                and (
                    health.last_failure is None
                    or now - health.last_failure > _LOCAL_FAILURE_GRACE_S
                )
            ):
                self.registry.reset(target)

    def sync_turn(self, extra: object) -> None:
        """Apply the turn's ``provider_health``; a bad snapshot never blocks the turn."""
        try:
            self.sync(extra.get("provider_health") if isinstance(extra, dict) else None)
        except Exception:  # noqa: BLE001 NFR-003: the turn runs as without a pre-check
            _logger.warning("Ignoring unusable provider health snapshot")

    # AC-13
    def decision(
        self,
        origin: Entry,
        destination: Entry | None,
        reason: str,
        applied: bool,
        skipped_before_request: bool = False,
        usable: Sequence[Entry] = (),
    ) -> FallbackDecision:
        """The card of one failover step.

        :param usable: For a turn that ends: every target the next one can run on (AC-14).
        """
        source = f"{origin.provider}/{origin.model}"
        target = f"{destination.provider}/{destination.model}" if destination else None
        rationale = f"{self.plan.chain_id} · {reason} · {source} → {target or 'no provider left'}"
        _logger.info("fallback applied=%s %s", applied, rationale)
        item: dict[str, Any] = {
            "type": "routing_decision",
            "decision_id": uuid.uuid4().hex,
            "router_source": "fallback",
            "source": "fallback",
            "applied": applied,
            "model": (destination or origin).model,
            "chain_id": self.plan.chain_id,
            "from_target": source,
            "reason": reason,
            "rationale": rationale,
        }
        if target is not None:
            item["would_switch_to"] = target
        if usable:
            item["usable_targets"] = [f"{entry.provider}/{entry.model}" for entry in usable]
        if skipped_before_request:
            item["skipped_before_request"] = True
        if applied and destination and destination.model in self.changed_efforts:
            item["reasoning_effort"] = self.changed_efforts[destination.model]
            item["reasoning_effort_source"] = self.effort_source
        return FallbackDecision(item)

    def _retry_after(self, now: float) -> float | None:
        """Seconds until the earliest open plan target may be probed again."""
        until = [
            health.open_until
            for health in (self.registry.health(self.target(entry)) for entry in self.entries())
            if health.state != "closed" and health.open_until is not None
        ]
        return max(0.0, min(until) - now) if until else None

    # AC-3, AC-10, AC-11
    async def run(
        self, attempt: Callable[[int], AsyncGenerator[ExecutorEvent]]
    ) -> AsyncGenerator[ExecutorEvent]:
        self.cancelled = False
        switches = 0
        last_failure = None
        policy = RetryPolicy()
        remaining = policy.backoff_max_s
        entries = self.entries()
        origin = entries[0]
        reason_label = "cooldown"
        skipped = False
        last_entry: Entry | None = None
        causes = []
        deferred, self._defer = self._defer, None
        # AC-3, AC-9 The launch environment cannot repair a missing binding mid-session.
        indices = self._order(entries)
        # AC-6 Leaving a target its strict chain does not list is no failover.
        entering = bool(indices) and indices[0] != 0
        if entering:
            reason_label = "strict_chain"
        if deferred is not None and deferred in indices[:-1]:
            indices = indices[indices.index(deferred) + 1 :]
        attempts = 0
        deadline = time.monotonic() + self.plan.retry_window_s
        for position, index in enumerate(indices):
            entry = entries[index]
            last = position == len(indices) - 1
            if self.cancelled:
                return
            if index and not entering and switches >= self.plan.switches:
                break
            # AC-12
            if attempts and (attempts >= self.plan.max_attempts or time.monotonic() >= deadline):
                break
            target = self.target(entry)
            registry = self.registry
            # AC-3 Never suppress the last possible request.
            health = registry.health(target)
            if (
                not last
                and self.plan.switches
                and health.state != "closed"
                and not registry.reserve_probe(target, time.monotonic())
            ):
                # FR-006 A skipped origin names its known health, not a generic cooldown.
                if entry is origin and health.reason:
                    reason_label, skipped = health.reason, True
                continue
            announce = index > 0
            self.effect_seen = False
            try:
                for retry in range(2):
                    failure = None
                    attempts += 1
                    async with aclosing(attempt(index)) as events:
                        async for event in events:
                            if announce:
                                switches += not entering
                                announce = entering = False
                                yield self.decision(origin, entry, reason_label, True, skipped)
                            if isinstance(event, ExecutorError):
                                failure = event
                                break
                            self.effect_seen = True
                            if isinstance(event, TurnComplete):
                                registry.success(target, time.monotonic())
                            yield event
                    if failure is None or self.cancelled:
                        return
                    last_failure = failure
                    reason = classify_failure(
                        failure.message,
                        status=failure.status_code,
                        code=failure.code or "native_turn_error",
                    )
                    # AC-2 Keep one bounded same-target retry for transport faults.
                    transport = (
                        failure.transport_error
                        or (failure.status_code or 0) >= 500
                        or failure.status_code in (408, 409)
                    )
                    hint = (
                        (failure.retry_after or 0)
                        if self.plan.cooldown.rate_limit.honor_retry_after
                        else 0
                    )
                    if (
                        (transport or reason == "rate_limit")
                        and not retry
                        and not self.effect_seen
                        and attempts < self.plan.max_attempts
                        and time.monotonic() < deadline
                        and "denied by policy" not in failure.message.lower()
                    ):
                        delay = max(hint, policy.compute_backoff_delay(1))
                        if max(hint, delay) <= remaining:
                            remaining -= delay
                            await asyncio.sleep(delay)
                            if self.cancelled:
                                return
                            if not self.effect_seen:
                                continue
                    if transport or (
                        reason is None
                        or reason not in SWITCH_REASONS
                        or "denied by policy" in failure.message.lower()
                    ):
                        yield failure
                        return
                    registry.failure(
                        target,
                        str(time.monotonic_ns()),
                        reason,
                        time.monotonic(),
                        retry_after=hint,
                    )
                    origin, reason_label, skipped, last_entry = entry, reason, False, entry
                    causes.append(failure.message)
                    if self.effect_seen:
                        following = None
                        if self.plan.switches and not last:
                            self._defer = index
                            following = entries[indices[position + 1]]
                        # AC-14 The server decides how a turn without a next target ends.
                        yield self.decision(
                            entry, following, reason, False, usable=self._usable(entries)
                        )
                        yield replace(
                            failure,
                            retryable=False,
                            preserve_session=True,
                        )
                        return
                    break
            except InvalidBinding:
                self._invalid.add(index)
                _logger.warning("Skipping invalid fallback binding %s", entry.provider)
                continue
            finally:
                registry.release_probe(target)
        if last_failure:
            # FR-019 Name the last failed target so the server learns it too.
            if last_entry is not None:
                yield self.decision(
                    last_entry, None, reason_label, False, usable=self._usable(entries)
                )
            retry_after = self._retry_after(time.monotonic())
            yield replace(
                last_failure,
                message="No available provider in the configured chain. "
                + " | ".join(dict.fromkeys(causes)),
                retryable=False,
                preserve_session=True,
                retry_after=retry_after if retry_after is not None else last_failure.retry_after,
            )
        elif 0 not in self._order(entries):
            # AC-6 Fail closed: a strict chain never falls back to the session's own target.
            yield self.decision(origin, None, "strict_chain", False)
            yield ExecutorError(
                message=STRICT_CHAIN_ERROR,
                retryable=False,
                preserve_session=True,
            )
        else:
            # AC-3 All attempted alternates failed before dispatch. Try the primary once.
            async with aclosing(attempt(0)) as events:
                async for event in events:
                    yield event
