"""Account-scoped provider health (AC-2, AC-3)."""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from threading import Lock
from typing import Literal

from omnigent.runner.launch_failure import classify_native_turn_error

Reason = Literal["rate_limit", "usage_limit", "credit", "auth", "endpoint_disabled", "budget"]


# AC-2
def classify_failure(
    message: str, *, status: int | None = None, code: str = "native_turn_error"
) -> Reason | None:
    if code == "budget_exhausted":
        return "budget"
    text = f"{code} {message}".lower().replace("_", " ")
    if status is None and (
        match := re.search(r"\b(?:http|status|error code)[: ]+(401|402|403|429)\b", text)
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
    def __init__(self) -> None:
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
            delay = {
                "usage_limit": 18000,
                "credit": 900,
                "rate_limit": min(900, 60 * 2 ** min(4, row.failures - 1)),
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

    def success(self, target: Target, now: float) -> None:
        with self._lock:
            for key in {target, self._pool(target)}:
                row = self._rows.setdefault(key, Health())
                if row.state != "open":
                    self._rows[key] = Health(
                        last_success=now, last_probe=row.last_probe, last_failure=row.last_failure
                    )

    def reset(self, target: Target) -> None:
        with self._lock:
            self._rows.pop(target, None)
            self._rows.pop(self._pool(target), None)
