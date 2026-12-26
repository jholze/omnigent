from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock

import pytest

from omnigent.db.db_models import workspace_scope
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
    monitor.registry.seed(second, "rate_limit", 3)
    assert monitor.registry.any_unavailable("secondary", "small", now=2)
    assert monitor.preview(first, "credit", now=2) is None
    assert not monitor.registry.any_unavailable("secondary", "small", now=3)
    assert monitor.preview(first, "credit", now=3) is not None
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


# Quota pre-check (specs/quota-precheck). A chain whose primary has no credit.
ECONOMY = {
    "enabled": True,
    "max_switches_per_turn": 2,
    "chains": {
        "economy": [
            {"provider": "primary", "model": "small", "quota_pool": "primary-account"},
            {"provider": "middle", "model": "medium"},
            {"provider": "reserve", "model": "large"},
        ]
    },
}
CATALOG = {name: set() for name in ("primary", "middle", "reserve", "account")}


def _monitor(**overrides):
    from omnigent.fallback import parse_fallback
    from omnigent.server.model_availability import ProviderMonitor

    raw = {**ECONOMY, **overrides}
    return ProviderMonitor(parse_fallback(raw, CATALOG))


def _plan(switches=2, primary="primary", model="small", alternatives=None):
    from omnigent.fallback import TurnPlan

    return TurnPlan.model_validate(
        {
            "chain_id": "economy",
            "primary": primary,
            "model": model,
            "switches": switches,
            "alternatives": alternatives
            if alternatives is not None
            else [
                {"provider": "middle", "model": "medium"},
                {"provider": "reserve", "model": "large"},
            ],
            "cooldown": {},
        }
    )


async def _turn(fallback, failing=(), health=None):
    """Run one turn; providers in *failing* answer 402. Returns (events, requests)."""
    from omnigent.inner.executor import ExecutorError, TurnComplete

    requests = []
    entries = fallback.entries()

    async def attempt(index):
        requests.append(entries[index].provider)
        if entries[index].provider in failing:
            yield ExecutorError(message="HTTP 402 Insufficient Balance")
        else:
            yield TurnComplete(response="ok")

    fallback.sync_turn({"provider_health": health} if health is not None else {})
    return [event async for event in fallback.run(attempt)], requests


def _decisions(events):
    from omnigent.inner.executor import FallbackDecision

    return [event.item for event in events if isinstance(event, FallbackDecision)]


# AC-016, AC-024
def test_precheck_config_defaults_and_bounds():
    from pydantic import ValidationError

    from omnigent.fallback import parse_fallback

    settings = parse_fallback(ECONOMY, CATALOG)
    assert settings.precheck.enabled and settings.precheck.low_used_percent == 95
    assert settings.chains["economy"][0].quota_pool == "primary-account"
    with pytest.raises(ValidationError, match=r"precheck\.low_used_percent"):
        parse_fallback({**ECONOMY, "precheck": {"low_used_percent": 120}}, {})
    with pytest.raises(ValidationError):
        parse_fallback({**ECONOMY, "precheck": {"unknown": True}}, {})


# AC-003
def test_quota_pool_shares_usage_limits():
    from omnigent.fallback import parse_fallback

    raw = {
        "enabled": True,
        "chains": {
            "pool": [
                {"provider": "account", "model": name, "quota_pool": "shared"}
                for name in ("plus", "max")
            ]
        },
    }
    plus, larger = _monitor_from(parse_fallback(raw, CATALOG)).targets("owner")
    for registry in (_monitor_from(parse_fallback(raw, CATALOG)).registry, AvailabilityRegistry()):
        assert registry.failure(plus, "turn", "usage_limit", 100)
        assert registry.health(larger).state == "open"
        assert registry.health(larger).reason == "usage_limit"
        assert registry.health(larger).open_until == registry.health(plus).open_until


def _monitor_from(settings):
    from omnigent.server.model_availability import ProviderMonitor

    return ProviderMonitor(settings)


# AC-002, AC-022
def test_relayed_decisions_record_failures_once():
    monitor = _monitor()
    primary, middle, reserve = monitor.targets("owner")
    failures = [
        {"router_source": "fallback", "decision_id": "a", "reason": "credit"}
        | {"from_target": "primary/small", "would_switch_to": "middle/medium"},
        {"router_source": "fallback", "decision_id": "b", "reason": "usage_limit"}
        | {"from_target": "middle/medium", "would_switch_to": "reserve/large"},
    ]
    assert all(monitor.record_decision("owner", item, 10) for item in failures)
    assert not monitor.record_decision("owner", failures[0], 11)
    assert monitor.registry.health(primary).reason == "credit"
    assert monitor.registry.health(middle).reason == "usage_limit"
    assert monitor.registry.health(reserve).state == "closed"
    ignored = [
        {**failures[0], "decision_id": "c", "from_target": "reserve/large", "reason": "cooldown"},
        {**failures[0], "decision_id": "d", "from_target": "reserve/large"}
        | {"skipped_before_request": True},
        {**failures[0], "decision_id": "e", "from_target": "reserve/large", "router_source": "x"},
    ]
    assert not any(monitor.record_decision("owner", item, 12) for item in ignored)
    assert monitor.registry.health(reserve).state == "closed"
    assert monitor.registry.health(replace(primary, tenant="other")).state == "closed"


# AC-004, AC-023, AC-025
def test_snapshot_lists_only_open_rows_in_relative_seconds():
    monitor = _monitor()
    assert monitor.snapshot("owner", 0) == []
    monitor.record_decision(
        "owner",
        {"router_source": "fallback", "reason": "credit", "from_target": "primary/small"}
        | {"decision_id": "a", "rationale": "secret-token-must-not-leak"},
        1000,
    )
    rows = monitor.snapshot("owner", 1060)
    assert rows == [
        {
            "provider": "primary",
            "model": "small",
            "quota_pool": "primary-account",
            "reason": "credit",
            "open_for_s": 840.0,
        }
    ]
    assert "secret" not in repr(rows)
    assert monitor.snapshot("owner", 1900) == []
    assert monitor.snapshot("other", 1060) == []


# AC-001, AC-005, FR-006
@pytest.mark.asyncio
async def test_known_exhausted_primary_gets_no_request():
    from omnigent.inner.executor import TurnComplete
    from omnigent.inner.provider_fallback import TurnFallback

    health = [
        {"provider": "primary", "model": "small", "quota_pool": None}
        | {"reason": "credit", "open_for_s": 840}
    ]
    events, requests = await _turn(TurnFallback(_plan()), health=health)
    assert requests == ["middle"]
    assert isinstance(events[-1], TurnComplete)
    (decision,) = _decisions(events)
    assert decision["applied"] and decision["skipped_before_request"]
    assert decision["reason"] == "credit"
    assert decision["from_target"] == "primary/small"
    assert decision["would_switch_to"] == "middle/medium"


# AC-004
@pytest.mark.asyncio
async def test_every_known_exhausted_target_is_skipped():
    from omnigent.inner.provider_fallback import TurnFallback

    health = [
        {"provider": "primary", "model": "small", "reason": "credit", "open_for_s": 600},
        {"provider": "middle", "model": "medium", "reason": "rate_limit", "open_for_s": 60},
    ]
    events, requests = await _turn(TurnFallback(_plan()), health=health)
    assert requests == ["reserve"]
    assert _decisions(events)[0]["reason"] == "credit"


# AC-14
@pytest.mark.asyncio
@pytest.mark.parametrize("last", [True, False])
async def test_failure_after_output_is_reported_with_or_without_a_next_target(last):
    from omnigent.inner.executor import ExecutorError, TextChunk
    from omnigent.inner.provider_fallback import TurnFallback

    async def attempt(index):
        if index == int(last):
            yield TextChunk(text="partial")
        yield ExecutorError(message="HTTP 402 Insufficient Balance")

    fallback = TurnFallback(_plan(alternatives=[{"provider": "reserve", "model": "large"}]))
    events = [event async for event in fallback.run(attempt)]
    decision = _decisions(events)[-1]
    assert isinstance(events[-1], ExecutorError) and not decision["applied"]
    assert decision["from_target"] == ("reserve/large" if last else "primary/small")
    assert decision.get("would_switch_to") == (None if last else "reserve/large")
    assert decision["usable_targets"] == ["primary/small", "reserve/large"]


# AC-12, AC-14
@pytest.mark.asyncio
async def test_end_of_the_chain_names_only_usable_targets():
    from omnigent.inner.executor import ExecutorError
    from omnigent.inner.provider_fallback import InvalidBinding, TurnFallback

    async def attempt(index):
        if index == 1:
            raise InvalidBinding
        yield ExecutorError(message="HTTP 402 Insufficient Balance")

    fallback = TurnFallback(
        _plan(
            alternatives=[
                {"provider": "middle", "model": "medium"},
                {"provider": "reserve", "model": "large", "tools": False},
            ]
        )
    )
    fallback.begin_turn({}, tools=[{"name": "read"}])
    events = [event async for event in fallback.run(attempt)]
    assert _decisions(events)[-1]["usable_targets"] == ["primary/small"]


# AC-009, AC-011, AC-019 (executor side)
@pytest.mark.asyncio
async def test_exhausted_chain_sends_one_request_and_names_the_last_target(monkeypatch):
    from omnigent.inner import provider_fallback
    from omnigent.inner.executor import ExecutorError
    from omnigent.inner.provider_fallback import TurnFallback

    monkeypatch.setattr(provider_fallback, "time", Mock(monotonic=lambda: 0))
    plan = _plan(alternatives=[{"provider": "reserve", "model": "large"}])
    health = [
        {"provider": "primary", "model": "small", "reason": "credit", "open_for_s": 600},
        {"provider": "reserve", "model": "large", "reason": "credit", "open_for_s": 300},
    ]
    events, requests = await _turn(TurnFallback(plan), failing={"reserve"}, health=health)
    assert requests == ["reserve"]
    exhausted = _decisions(events)[-1]
    assert not exhausted["applied"] and "would_switch_to" not in exhausted
    assert exhausted["from_target"] == "reserve/large" and exhausted["reason"] == "credit"
    assert isinstance(events[-1], ExecutorError) and not events[-1].retryable
    assert "No available provider" in events[-1].message
    assert events[-1].retry_after == 600


# AC-023
@pytest.mark.asyncio
async def test_switch_budget_still_bounds_a_precheck_switch():
    from omnigent.inner.executor import ExecutorError
    from omnigent.inner.provider_fallback import TurnFallback

    health = [{"provider": "primary", "model": "small", "reason": "credit", "open_for_s": 600}]
    events, requests = await _turn(
        TurnFallback(_plan(switches=1)), failing={"middle"}, health=health
    )
    assert requests == ["middle"]
    assert isinstance(events[-1], ExecutorError)
    assert _decisions(events)[-1]["from_target"] == "middle/medium"


# AC-006, AC-018, AC-023
@pytest.mark.asyncio
async def test_snapshot_reset_and_expiry_reach_the_executor(monkeypatch):
    from omnigent.inner import provider_fallback
    from omnigent.inner.provider_fallback import TurnFallback

    clock = Mock(return_value=0.0)
    monkeypatch.setattr(provider_fallback, "time", Mock(monotonic=clock))
    fallback = TurnFallback(_plan())
    primary = fallback.target(fallback.entries()[0])
    open_row = [{"provider": "primary", "model": "small", "reason": "credit", "open_for_s": 900}]
    _events, requests = await _turn(fallback, health=open_row)
    assert requests == ["middle"]
    # An older server sends no snapshot: local health is kept.
    _events, requests = await _turn(fallback)
    assert requests == ["middle"]
    # After a Usage reset the server omits the row, so the executor resets too.
    _events, requests = await _turn(fallback, health=[])
    assert requests == ["primary"]
    assert fallback.registry.health(primary).state == "closed"
    # A credit breaker probes the primary again once it expires.
    await _turn(fallback, health=open_row)
    clock.return_value = 901.0
    _events, requests = await _turn(fallback)
    assert requests == ["primary"]
    assert fallback.registry.health(primary).state == "closed"


# R-7 A fresh local failure survives a snapshot that does not list it yet.
@pytest.mark.asyncio
@pytest.mark.parametrize("includes_origin", [False, True])
async def test_fresh_local_failure_survives_a_stale_snapshot(monkeypatch, includes_origin):
    from omnigent.inner import provider_fallback
    from omnigent.inner.provider_fallback import TurnFallback

    clock = Mock(return_value=0.0)
    monkeypatch.setattr(provider_fallback, "time", Mock(monotonic=clock))
    fallback = TurnFallback(_plan())
    _events, requests = await _turn(fallback, failing={"primary"}, health=[])
    assert requests == ["primary", "middle"]
    clock.return_value = 2.0
    health = (
        [{"provider": "primary", "model": "small", "reason": "credit", "open_for_s": 1}]
        if includes_origin
        else []
    )
    fallback.sync(health)
    if includes_origin:
        clock.return_value = 4.0
    _events, requests = await _turn(fallback)
    assert requests == ["middle"]


# AC-021
@pytest.mark.asyncio
@pytest.mark.parametrize("health", ["not-a-list", [{"provider": "primary", "open_for_s": "x"}]])
async def test_unusable_snapshot_never_blocks_the_turn(health, caplog):
    from omnigent.inner.executor import TurnComplete
    from omnigent.inner.provider_fallback import TurnFallback

    events, requests = await _turn(TurnFallback(_plan()), health=health)
    assert requests == ["primary"] and isinstance(events[-1], TurnComplete)
    if health == "not-a-list":
        assert "Ignoring unusable provider health snapshot" in caplog.text


@pytest.mark.parametrize("reason, expected", [("rate_limit", "closed"), ("credit", "open")])
def test_snapshot_shares_only_pool_wide_failures(reason, expected):
    from omnigent.inner.provider_fallback import TurnFallback

    fallback = TurnFallback(_plan().model_copy(update={"quota_pool": "shared"}))
    fallback.sync(
        [
            {
                "provider": "primary",
                "model": "other",
                "quota_pool": "shared",
                "reason": reason,
                "open_for_s": 100,
            }
        ]
    )
    primary = fallback.target(fallback.entries()[0])
    assert fallback.registry.health(primary).state == expected


# AC-010
def test_routing_drops_exhausted_and_low_models():
    from omnigent.server.model_availability import eligible_models

    monitor = _monitor()
    catalog = {"pi": ["small", "medium", "large"], "codex": ["gpt-a"]}
    assert eligible_models(monitor, "owner", catalog, 0) == catalog
    monitor.record_decision(
        "owner",
        {"router_source": "fallback", "reason": "credit", "from_target": "primary/small"},
        0,
    )
    assert eligible_models(monitor, "owner", catalog, 10) == {
        "pi": ["medium", "large"],
        "codex": ["gpt-a"],
    }
    assert monitor.record_quota("owner", "codex", 97, 5000, 10)
    assert eligible_models(monitor, "owner", catalog, 10) == {"pi": ["medium", "large"]}
    for model in ("medium", "large"):
        monitor.record_decision(
            "owner",
            {"router_source": "fallback", "reason": "usage_limit"}
            | {"from_target": f"{'middle' if model == 'medium' else 'reserve'}/{model}"},
            10,
        )
    # Nothing left: route over the unfiltered list as today.
    assert eligible_models(monitor, "owner", catalog, 10) == catalog
    assert eligible_models(monitor, "other", catalog, 10) == catalog
    assert eligible_models(None, "owner", catalog, 10) == catalog


# AC-008, FR-008
def test_observe_mode_records_but_drops_no_model():
    from omnigent.server.model_availability import eligible_models

    monitor = _monitor(mode="observe")
    catalog = {"pi": ["small", "medium"]}
    assert monitor.record_decision(
        "owner",
        {"router_source": "fallback", "reason": "credit", "from_target": "primary/small"},
        0,
    )
    assert monitor.registry.health(monitor.target("owner", "primary", "small")).state == "open"
    assert eligible_models(monitor, "owner", catalog, 10) == catalog


# AC-007, AC-025
def test_codex_rate_limits_mark_the_pool_low():
    from omnigent.inner.codex_executor import _codex_quota_signal

    secret = "credential-must-not-be-logged"
    signal = _codex_quota_signal(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": secret,
                "primary": {"usedPercent": 97, "resetsAt": 5000, "windowDurationMins": 300},
                "secondary": {"usedPercent": 40, "resetsAt": 9000},
            }
        }
    )
    assert (signal.pool, signal.used_percent, signal.resets_at) == ("codex", 97.0, 5000.0)
    assert secret not in repr(signal)
    for params in (
        {"rateLimits": {"limitId": "codex_spark", "primary": {"usedPercent": 99}}},
        {"rateLimits": {"primary": {"used": 99}}},
        {"private": secret},
        None,
    ):
        assert _codex_quota_signal(params) is None
    monitor = _monitor()
    pool = Target("owner", "codex", "codex", "", "codex")
    assert monitor.record_quota("owner", signal.pool, signal.used_percent, signal.resets_at, 10)
    assert monitor.registry.health(pool).low_until == 5000
    assert monitor.registry.health(pool).state == "closed"
    assert not monitor.record_quota("owner", "codex", 40, 5000, 20)
    assert monitor.registry.health(pool).low_until is None


# AC-011, AC-012, AC-025
def test_session_failed_quota_block():
    monitor = _monitor()
    item = {"router_source": "fallback", "reason": "credit", "decision_id": "a"}
    monitor.record_decision("owner", item | {"from_target": "reserve/large"}, 1_800_000_000)
    monitor.note_failed_target("s1", "owner", "reserve/large", 1_800_000_000)
    block = monitor.quota_block("s1", "credit", 1_800_000_010)
    assert block == {
        "reason": "credit",
        "target": "reserve/large",
        "retry_after_at": "2027-01-15T08:15:00Z",
    }
    # Nothing noted (a harness without a chain): reason only.
    assert monitor.quota_block("s1", "usage_limit", 1_800_000_020) == {
        "reason": "usage_limit",
        "target": None,
        "retry_after_at": None,
    }
    monitor.note_failed_target("s2", "owner", "reserve/large", 0)
    assert monitor.quota_block("s2", "credit", 1_800_000_000)["target"] is None


# AC-011, FR-011
def test_session_failed_prefers_the_provider_retry_hint():
    monitor = _monitor()
    item = {"router_source": "fallback", "reason": "rate_limit", "decision_id": "a"}
    monitor.record_decision("owner", item | {"from_target": "reserve/large"}, 1_800_000_000)
    monitor.note_failed_target("s1", "owner", "reserve/large", 1_800_000_000)
    # The relayed response.failed names the same turn's provider hint after the decision.
    monitor.note_failed_target(
        "s1", "owner", "primary/small", 1_800_000_001, replace=False, retry_after=30
    )
    assert monitor.quota_block("s1", "rate_limit", 1_800_000_005) == {
        "reason": "rate_limit",
        "target": "reserve/large",
        "retry_after_at": "2027-01-15T08:00:30Z",
    }


def test_quota_block_notes_are_scoped_to_workspace():
    monitor = _monitor()
    with workspace_scope(1):
        monitor.note_failed_target("shared-session", "owner", "reserve/large", 10)
    with workspace_scope(2):
        assert monitor.quota_block("shared-session", "credit", 11)["target"] is None
    with workspace_scope(1):
        assert monitor.quota_block("shared-session", "credit", 11)["target"] == "reserve/large"


def _directed_plan(**overrides):
    from omnigent.fallback import TurnPlan

    plan = _plan().model_dump()
    plan["alternatives"].append({"provider": "judge", "model": "critic"})
    chains = {
        "economy": {
            "entries": [{"provider": "primary", "model": "small"}, *plan["alternatives"][:2]]
        },
        "review": {"strict": True, "entries": [{"provider": "judge", "model": "critic"}]},
    }
    return TurnPlan.model_validate({**plan, "default": 2, "chains": chains, **overrides})


async def _directed(plan, directive, failing=(), tools=(), text="", **turn):
    from omnigent.inner.executor import ExecutorError, TurnComplete
    from omnigent.inner.provider_fallback import TurnFallback

    fallback, requests = TurnFallback(plan), []
    entries = fallback.entries()

    async def attempt(index):
        requests.append(entries[index].provider)
        if entries[index].provider in failing:
            yield ExecutorError(message=turn.get("message", "HTTP 402"))
        else:
            yield TurnComplete(response="ok")

    fallback.begin_turn({"fallback": directive}, tools=tools, system_prompt=text)
    return [event async for event in fallback.run(attempt)], requests


# AC-6, AC-7, AC-16, AC-17
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("directive", "requests"),
    [
        (None, ["primary", "middle", "reserve"]),
        ({"switch": True}, ["primary", "middle", "reserve"]),
        ({"switch": False}, ["primary"]),
        ({"switch": True, "chain_id": "economy"}, ["primary", "middle", "reserve"]),
        ({"switch": True, "providers": ["reserve"]}, ["primary", "reserve"]),
        ({"switch": True, "providers": []}, ["primary"]),
        ({"switch": True, "chain_id": "review", "strict": True}, ["judge"]),
        ({"switch": False, "chain_id": "review", "strict": True}, ["judge"]),
        ({"switch": True, "chain_id": "gone", "strict": True}, []),
        ({"switch": True, "chain_id": "gone"}, ["primary"]),
        ({"switch": "not a bool"}, ["primary"]),
    ],
)
async def test_directive_limits_the_targets_of_a_turn(directive, requests):
    from omnigent.inner.executor import ExecutorError

    failing = ("primary", "middle", "reserve", "judge")
    events, sent = await _directed(_directed_plan(), directive, failing)
    assert sent == requests
    assert isinstance(events[-1], ExecutorError)
    assert _decisions(events)[-1]["applied"] is False


# AC-6
@pytest.mark.asyncio
async def test_strict_chain_is_entered_without_using_the_own_target():
    events, sent = await _directed(
        _directed_plan(switches=0), {"switch": True, "chain_id": "review", "strict": True}
    )
    assert sent == ["judge"]
    (decision,) = _decisions(events)
    assert decision["applied"] and decision["reason"] == "strict_chain"


# AC-16
@pytest.mark.asyncio
async def test_allowlist_without_a_server_decision_never_switches():
    _events, sent = await _directed(_directed_plan(needs_directive=True), None, ("primary",))
    assert sent == ["primary"]


# AC-16
@pytest.mark.asyncio
async def test_target_must_support_the_turn():
    alternatives = [
        {"provider": "middle", "model": "medium", "tools": False},
        {"provider": "reserve", "model": "large", "context_window": 100},
    ]
    plan = _directed_plan(alternatives=alternatives, chains={})
    turn = {"switch": True}
    assert (await _directed(plan, turn, ("primary",), tools=["search"]))[1] == [
        "primary",
        "reserve",
    ]
    assert (await _directed(plan, turn, ("primary",), text="x" * 4000))[1] == ["primary", "middle"]


# AC-12
@pytest.mark.asyncio
async def test_attempts_of_one_turn_are_limited():
    _events, sent = await _directed(
        _directed_plan(max_attempts=2), {"switch": True}, ("primary", "middle", "reserve")
    )
    assert sent == ["primary", "middle"]


# AC-2, AC-3
@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["HTTP 401 invalid key", "HTTP 403"])
async def test_auth_failure_switches(message):
    events, sent = await _directed(
        _directed_plan(), {"switch": True}, ("primary",), message=message
    )
    assert sent == ["primary", "middle"]
    assert _decisions(events)[0]["reason"] == "auth"


# AC-6
def test_executor_without_a_plan_refuses_a_target_outside_the_strict_chain():
    from omnigent.inner.provider_fallback import strict_chain_error

    assert strict_chain_error({"fallback": {"outside": True}}) is not None
    for extra in (None, {}, {"fallback": {"outside": False}}, {"fallback": "broken"}):
        assert strict_chain_error(extra) is None
