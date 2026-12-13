"""Bounded per-session replay at the executor event boundary."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import replace

from omnigent.fallback import Entry, TurnPlan
from omnigent.inner.executor import ExecutorError, ExecutorEvent, TurnComplete
from omnigent.server.model_availability import AvailabilityRegistry, Target, classify_failure
from omnigent.spec.types import RetryPolicy


class TurnFallback:
    def __init__(self, plan: TurnPlan) -> None:
        self.plan = plan
        self._defer: int | None = None
        self.registry = AvailabilityRegistry(plan.cooldown)
        self.effect_seen = False
        self.cancelled = False

    # AC-3, AC-10, AC-11
    async def run(
        self, attempt: Callable[[int], AsyncGenerator[ExecutorEvent]]
    ) -> AsyncIterator[ExecutorEvent]:
        self.cancelled = False
        switches = 0
        deferred, self._defer = self._defer, None
        for index, entry in enumerate(
            [Entry(provider=self.plan.primary, model=self.plan.model), *self.plan.alternatives]
        ):
            if self.cancelled:
                return
            if deferred is not None and index <= deferred:
                continue
            if index and switches >= self.plan.switches:
                break
            target = Target("session", entry.provider, entry.provider, entry.model)
            registry = self.registry
            if registry.health(target).state != "closed" and not registry.reserve_probe(
                target, time.monotonic()
            ):
                continue
            switches += int(index > 0)
            self.effect_seen = False
            try:
                for retry in range(2):
                    failure = None
                    async with aclosing(attempt(index)) as events:
                        async for event in events:
                            if isinstance(event, ExecutorError):
                                failure = event
                                break
                            self.effect_seen = True
                            if isinstance(event, TurnComplete):
                                registry.success(target, time.monotonic())
                            yield event
                    if failure is None or self.cancelled:
                        return
                    reason = classify_failure(
                        failure.message, code=failure.code or "native_turn_error"
                    )
                    if (
                        reason not in ("credit", "rate_limit", "usage_limit")
                        or "denied by policy" in failure.message.lower()
                    ):
                        yield failure
                        return
                    if reason == "rate_limit" and not retry and not self.effect_seen:
                        await asyncio.sleep(RetryPolicy().compute_backoff_delay(1))
                        if self.cancelled:
                            return
                        if not self.effect_seen:
                            continue
                    registry.failure(target, str(time.monotonic_ns()), reason, time.monotonic())
                    if self.effect_seen and index < len(self.plan.alternatives):
                        self._defer = index
                    if self.effect_seen or self.plan.retry_only:
                        yield replace(
                            failure,
                            retryable=False if self.effect_seen else failure.retryable,
                            preserve_session=True,
                        )
                        return
                    break
            finally:
                registry.release_probe(target)
        yield ExecutorError(
            message="No available provider in the configured chain. "
            "Targets are denied, exhausted or the switch limit was reached.",
            retryable=False,
            preserve_session=True,
        )
