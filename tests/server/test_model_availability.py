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


# AC-1, AC-5
@pytest.mark.parametrize("enabled", [None, False, True])
def test_provider_exclusion(enabled):
    from omnigent.onboarding.provider_config import first_available_provider, get_default_provider

    config = {"providers": {"primary": {"kind": "subscription", "cli": "codex", "default": True}}}
    if enabled is not None:
        config["fallback"] = {"enabled": enabled, "deny_providers": ["primary"]}
    for resolve in (get_default_provider, first_available_provider):
        assert (resolve(config, "openai") is None) == bool(enabled)


# AC-4
def test_chain_validation(caplog):
    from omnigent.fallback import parse_fallback

    raw = {
        "chains": {
            "review": {"strict": True, "entries": [{"provider": "primary", "model": "small"}]}
        },
        "purposes": {"review": "review"},
    }
    settings = parse_fallback(raw, {})
    assert settings.chains["review"].entries == []
    assert "Skipping unknown target" in caplog.text
    with pytest.raises(ValueError, match="Denied"):
        parse_fallback(dict(raw, deny_providers=["primary"]), {})
    with pytest.raises(ValueError, match="purpose"):
        parse_fallback(dict(raw, purposes={"review": "unknown"}), {})


# AC-13, AC-15
def test_observe_only_previews_within_chain(caplog):
    from omnigent.fallback import parse_fallback
    from omnigent.server.model_availability import ProviderMonitor

    settings = parse_fallback(
        {
            "enabled": True,
            "mode": "observe",
            "chains": {
                "simple": [
                    {"provider": name, "model": "small"} for name in ("primary", "secondary")
                ]
            },
        },
        {"primary": set(), "secondary": set()},
    )
    monitor = ProviderMonitor(settings)
    first, second = monitor.targets("owner")
    with caplog.at_level("INFO"):
        preview = monitor.observe(first, "attempt", "credit", 1)
        assert preview.verdict()["would_switch_to"] == "secondary/small"
        assert preview.verdict()["chain_id"] == "simple"
    assert "would_switch_to=secondary/small" in caplog.text
    assert monitor.observe(first, "attempt", "credit", 2) is None
    assert monitor.observe(second, "next", "credit", 3) is None
    assert monitor.registry.health(first).failures == 1
    assert monitor.registry.health(replace(first, tenant="other")).state == "closed"
    monitor.registry.reset(first)
    assert monitor.registry.health(first).state == "closed"


# AC-20
def test_portable_failover_documents():
    import re
    from pathlib import Path

    docs = Path(__file__).resolve().parents[2] / "docs"
    private = re.compile(
        r"/Users/\w|/home/\w|~/\.local|keychain|\b(?:pid|port)\s*[:= ]\s*\d+", re.I
    )
    for path in docs.rglob("*.md"):
        if "provider-failover" in str(path.relative_to(docs)):
            if private.search(path.read_text()):
                pytest.fail(f"Local deployment details in {path.name}")


# AC-2, AC-3
@pytest.mark.asyncio
@pytest.mark.parametrize("honor", [True, False])
async def test_enforcing_retry_after(monkeypatch, honor):
    from unittest.mock import AsyncMock, Mock

    from omnigent.fallback import TurnPlan
    from omnigent.inner import provider_fallback
    from omnigent.inner.executor import ExecutorError, TurnComplete

    plan = TurnPlan.model_validate(
        {
            "chain_id": "pool",
            "primary": "first",
            "model": "small",
            "switches": 1,
            "alternatives": [{"provider": "reserve", "model": "small"}],
            "cooldown": {"rate_limit": {"base_s": 5, "honor_retry_after": honor}},
        }
    )
    fallback = provider_fallback.TurnFallback(plan)
    sleep = AsyncMock()
    monkeypatch.setattr(provider_fallback, "asyncio", Mock(sleep=sleep))
    monkeypatch.setattr(provider_fallback, "time", Mock(monotonic=lambda: 0))

    async def attempt(index):
        yield TurnComplete() if index else ExecutorError(message="HTTP 429", retry_after=30)

    events = [event async for event in fallback.run(attempt)]
    assert isinstance(events[-1], TurnComplete)
    assert (sleep.await_args.args[0] == 30) == honor
    assert fallback.registry.health(Target("session", "first", "first", "small")).open_until == (
        30 if honor else 5
    )
