"""Bounded per-session replay at the executor event boundary."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import replace

from omnigent.fallback import Entry, TurnPlan
from omnigent.inner.executor import ExecutorError, ExecutorEvent, FallbackDecision, TurnComplete
from omnigent.server.model_availability import AvailabilityRegistry, Target, classify_failure
from omnigent.spec.types import RetryPolicy

_logger = logging.getLogger(__name__)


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

    # AC-13
    def decision(
        self, origin: Entry, destination: Entry, reason: str, applied: bool
    ) -> FallbackDecision:
        source = f"{origin.provider}/{origin.model}"
        target = f"{destination.provider}/{destination.model}"
        rationale = f"{self.plan.chain_id} · {reason} · {source} → {target}"
        _logger.info("fallback applied=%s %s", applied, rationale)
        return FallbackDecision(
            {
                "type": "routing_decision",
                "decision_id": uuid.uuid4().hex,
                "router_source": "fallback",
                "source": "fallback",
                "applied": applied,
                "model": destination.model,
                "chain_id": self.plan.chain_id,
                "from_target": source,
                "would_switch_to": target,
                "reason": reason,
                "rationale": rationale,
            }
        )

    # AC-3, AC-10, AC-11
    async def run(
        self, attempt: Callable[[int], AsyncGenerator[ExecutorEvent]]
    ) -> AsyncIterator[ExecutorEvent]:
        self.cancelled = False
        switches = 0
        last_failure = None
        policy = RetryPolicy()
        remaining = policy.backoff_max_s
        origin = Entry(provider=self.plan.primary, model=self.plan.model)
        reason_label = "cooldown"
        causes = []
        deferred, self._defer = self._defer, None
        # AC-3, AC-9 The launch environment cannot repair a missing binding mid-session.
        entries = [origin, *self.plan.alternatives]
        indices = [index for index in range(len(entries)) if index not in self._invalid]
        if not self.plan.switches:
            indices = [0]
        for position, index in enumerate(indices):
            entry = entries[index]
            if self.cancelled:
                return
            if deferred is not None and index <= deferred < indices[-1]:
                continue
            if index and switches >= self.plan.switches:
                break
            target = Target("session", entry.provider, entry.provider, entry.model)
            registry = self.registry
            # AC-3 Never suppress the last possible request.
            if (
                index < indices[-1]
                and self.plan.switches
                and registry.health(target).state != "closed"
                and not registry.reserve_probe(target, time.monotonic())
            ):
                continue
            announce = index > 0
            self.effect_seen = False
            try:
                for retry in range(2):
                    failure = None
                    async with aclosing(attempt(index)) as events:
                        async for event in events:
                            if announce:
                                switches += 1
                                announce = False
                                yield self.decision(origin, entry, reason_label, True)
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
                        reason not in ("credit", "rate_limit", "usage_limit")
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
                    origin, reason_label = entry, reason
                    causes.append(failure.message)
                    if self.effect_seen and self.plan.switches and index < indices[-1]:
                        self._defer = index
                        yield self.decision(entry, entries[indices[position + 1]], reason, False)
                    if self.effect_seen:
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
            yield replace(
                last_failure,
                message="No available provider in the configured chain. "
                + " | ".join(dict.fromkeys(causes)),
                retryable=False,
                preserve_session=True,
            )
        else:
            # AC-3 All attempted alternates failed before dispatch. Try the primary once.
            async for event in attempt(0):
                yield event
