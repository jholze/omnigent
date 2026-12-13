from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from omnigent.server.model_availability import AvailabilityRegistry, Target, classify_failure

TARGET = Target("tenant", "primary", "account", "small", "shared")


# AC-2
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("HTTP 402", "credit"),
        ("insufficient balance", "credit"),
        ("HTTP 403", "auth"),
        ("HTTP 429 TPM", "rate_limit"),
        ("HTTP 429 insufficient_quota", "usage_limit"),
        ("usage limit reached", "usage_limit"),
        ("unrelated", None),
    ],
)
def test_ac_2_native(message, expected):
    assert classify_failure(message) == expected


# AC-3
def test_ac_3_shared_probe():
    registry = AvailabilityRegistry()
    sibling = replace(TARGET, model="large")
    assert registry.failure(TARGET, "first", "credit", 0)
    assert not registry.failure(TARGET, "first", "credit", 1)
    assert registry.health(replace(TARGET, connection="other")).state == "closed"
    assert not registry.reserve_probe(sibling, 899)
    with ThreadPoolExecutor(max_workers=8) as workers:
        assert (
            sum(
                workers.map(
                    lambda target: registry.reserve_probe(target, 900), [TARGET, sibling] * 16
                )
            )
            == 1
        )
    registry.success(sibling, 901)
    assert registry.health(TARGET).state == "closed"


# AC-3
def test_ac_3_retry_and_reset():
    registry = AvailabilityRegistry()
    assert not registry.failure(TARGET, "cap", "budget", 0)
    assert registry.failure(TARGET, "pressure", "rate_limit", 0, 120)
    assert not registry.reserve_probe(TARGET, 119)
    assert registry.reserve_probe(TARGET, 120)
    assert registry.failure(TARGET, "login", "auth", 121)
    assert not registry.reserve_probe(TARGET, 999999)
    registry.reset(TARGET)
    assert registry.health(TARGET).state == "closed"
