"""Tests for the ``GET /v1/usage`` report builder and its helpers."""

from __future__ import annotations

import pytest

from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes.usage import (
    _build_usage_report,
    _day_offset,
    _session_cost,
    _session_models,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)

_DAY = 86_400
# Agent ids are stored as 16-byte uuids, so tests use a valid 32-char hex id.
_AGENT_ID = "0123456789abcdef0123456789abcdef"


def test_day_offset() -> None:
    # Inclusive windows: today + the 6 prior days = a 7-day window.
    assert _day_offset("2026-07-22", days=6) == "2026-07-16"
    assert _day_offset("2026-07-22", days=29) == "2026-06-23"
    # Crosses a month boundary correctly.
    assert _day_offset("2026-07-01", days=1) == "2026-06-30"


def test_session_cost_priced() -> None:
    assert _session_cost({"total_cost_usd": 2.5}) == 2.5


def test_session_cost_unpriced_or_malformed() -> None:
    # Absent key (unpriced) and malformed values both read as 0.0.
    assert _session_cost({}) == 0.0
    assert _session_cost({"total_cost_usd": "oops"}) == 0.0


def test_session_models_faithful_no_collapse() -> None:
    # Per-model costs are projected verbatim — no alias collapsing, no
    # requirement that they sum to the session total (matches the web UI).
    usage = {
        "total_cost_usd": 14.03,
        "by_model": {
            "system.ai.claude-opus-4-8[1m]": {"total_cost_usd": 14.03},
            "system.ai.claude-sonnet-4-6[1m]": {"total_cost_usd": 12.36},
        },
    }
    assert _session_models(usage) == {
        "system.ai.claude-opus-4-8[1m]": 14.03,
        "system.ai.claude-sonnet-4-6[1m]": 12.36,
    }


def test_session_models_omits_unpriced_and_malformed() -> None:
    usage = {
        "by_model": {
            "claude-opus-4-8": {"total_cost_usd": 1.0},
            "unpriced-model": {"input_tokens": 100},  # no cost key -> omitted
            "bad-model": {"total_cost_usd": "nan-ish"},  # malformed -> omitted
        }
    }
    assert _session_models(usage) == {"claude-opus-4-8": 1.0}


@pytest.mark.parametrize("value", [None, {}, "not-a-dict", 5])
def test_session_models_missing(value: object) -> None:
    assert _session_models({"by_model": value}) == {}
    assert _session_models({}) == {}


def _add_session(
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ts: int,
    cost: float,
    by_model: dict[str, dict[str, float]],
    title: str,
) -> str:
    # create_conversation stamps updated_at from now_epoch; pin it so the
    # session lands at a specific time. set_session_usage does not touch it.
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: ts,
    )
    conv = store.create_conversation(title=title, agent_id=_AGENT_ID)
    store.set_session_usage(conv.id, {"total_cost_usd": cost, "by_model": by_model})
    return conv.id


def test_build_usage_report_summary_from_daily_rollup(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    # The summary windows are sourced from the per-user daily rollup, NOT from
    # each session's last-activity time — so record spend directly on the
    # rollup, attributed to calendar days relative to "today".
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-22", 1.0)  # today
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-18", 2.0)  # within 7d
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-01", 4.0)  # within 30d
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-05-01", 8.0)  # older, all-time only

    # 1_784_678_400 == 2026-07-22T00:00:00Z. usage._utc_today reads now_epoch
    # from omnigent.db.utils, so patch it there.
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: 1_784_678_400)
    report = _build_usage_report(store, None)

    assert report.cost_today == 1.0
    assert report.cost_last_7d == 3.0  # today + 2026-07-18
    assert report.cost_last_30d == 7.0  # + 2026-07-01
    assert report.total_cost_usd == 15.0  # + 2026-05-01
    # The legacy CLI report remains available while page-only details stay dark.
    assert report.daily_costs == []


def test_build_usage_report_includes_page_details_when_enabled(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.add_daily_cost(RESERVED_USER_LOCAL, "2026-07-22", 1.25)
    session_id = _add_session(
        store,
        monkeypatch,
        ts=1_784_678_400,
        cost=1.25,
        by_model={"model-a": {"total_cost_usd": 1.25}},
        title="page session",
    )
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: 1_784_678_400)
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_session_harness",
        lambda _conv: "codex-native",
    )
    monkeypatch.setattr(
        "omnigent.server.routes.usage._resolve_llm_model",
        lambda _conv: "model-a",
    )

    report = _build_usage_report(store, None, include_page_details=True)

    assert [(item.day, item.cost_usd) for item in report.daily_costs] == [("2026-07-22", 1.25)]
    session = next(item for item in report.sessions if item.id == session_id)
    assert session.harness == "codex-native"
    assert session.llm_model == "model-a"


def test_build_usage_report_skips_page_resolution_while_disabled(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    _add_session(
        store,
        monkeypatch,
        ts=1_700_000_000,
        cost=1.0,
        by_model={},
        title="legacy session",
    )

    def _unexpected(_conv: object) -> str:
        pytest.fail("page-only metadata was resolved while usage_page was off")

    monkeypatch.setattr("omnigent.server.routes.usage._resolve_session_harness", _unexpected)
    monkeypatch.setattr("omnigent.server.routes.usage._resolve_llm_model", _unexpected)

    report = _build_usage_report(store, None)

    assert report.daily_costs == []
    assert report.sessions[0].harness is None
    assert report.sessions[0].llm_model is None


def test_build_usage_report_sessions_detail(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = 1_700_000_000

    recent = _add_session(
        store,
        monkeypatch,
        ts=now - 3600,
        cost=1.0,
        by_model={"claude-opus-4-8": {"total_cost_usd": 1.0}},
        title="recent",
    )
    older = _add_session(
        store,
        monkeypatch,
        ts=now - 3 * _DAY,
        cost=6.02,
        # Multi-model session whose per-model costs deliberately do NOT sum to
        # the session total (native cumulative attribution) — shown faithfully.
        by_model={
            "claude-opus-4-8": {"total_cost_usd": 6.02},
            "system.ai.claude-opus-4-8[1m]": {"total_cost_usd": 13.58},
        },
        title="older",
    )

    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: now)
    report = _build_usage_report(store, None)

    # Newest activity first; authoritative session cost + faithful per-model map.
    assert [s.id for s in report.sessions] == [recent, older]
    assert [s.cost_usd for s in report.sessions] == [1.0, 6.02]
    assert report.sessions[0].models == {"claude-opus-4-8": 1.0}
    assert report.sessions[1].models == {
        "claude-opus-4-8": 6.02,
        "system.ai.claude-opus-4-8[1m]": 13.58,
    }


def test_build_usage_report_empty(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    report = _build_usage_report(store, None)
    assert report.sessions == []
    assert report.cost_today == 0.0
    assert report.cost_last_7d == 0.0
    assert report.cost_last_30d == 0.0
    assert report.total_cost_usd == 0.0


def test_build_usage_report_unpriced_session(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = 1_700_000_000
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: now,
    )
    # A session with no recorded usage: cost falls back to 0.0, no models.
    conv = store.create_conversation(title="bare", agent_id=_AGENT_ID)

    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: now)
    report = _build_usage_report(store, None)

    bare = next(s for s in report.sessions if s.id == conv.id)
    assert bare.cost_usd == 0.0
    assert bare.models == {}


def test_sum_daily_cost_range(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.add_daily_cost("alice", "2026-07-01", 1.0)
    store.add_daily_cost("alice", "2026-07-10", 2.0)
    store.add_daily_cost("alice", "2026-07-20", 4.0)
    store.add_daily_cost("bob", "2026-07-20", 100.0)  # other user, excluded

    assert store.sum_daily_cost("alice", "2026-07-10") == 6.0  # 10th + 20th
    assert store.sum_daily_cost("alice", "0000-00-00") == 7.0  # all-time
    assert store.sum_daily_cost("alice", "2026-08-01") == 0.0  # nothing in range
    assert store.sum_daily_cost("nobody", "0000-00-00") == 0.0


# AC-1, AC-13, AC-15
def test_health_report_and_reset(db_uri, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from omnigent.db.db_models import workspace_scope
    from omnigent.fallback import parse_fallback
    from omnigent.runtime import get_caps
    from omnigent.server.model_availability import ProviderMonitor
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.usage import create_usage_router

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(title="example", agent_id=_AGENT_ID)
    app = FastAPI()
    app.include_router(create_usage_router(store))
    client = TestClient(app)
    monkeypatch.setattr(get_caps(), "provider_monitor", None)
    assert "provider_health" not in client.get("/usage").json()
    target = {"provider": "primary", "model": "small"}
    monitor = ProviderMonitor(
        parse_fallback(
            {
                "enabled": True,
                "mode": "observe",
                "chains": {"simple": [target, dict(target, provider="secondary")]},
            },
            {"primary": set(), "secondary": set()},
        )
    )
    monkeypatch.setattr(get_caps(), "provider_monitor", monitor)
    monkeypatch.setattr(
        orchestration,
        "_resolve_session_provider_entry",
        lambda conv: SimpleNamespace(name="primary"),
    )
    preview = orchestration._observe_provider_result(
        store,
        session.id,
        "attempt",
        {
            "type": "response.failed",
            "response": {"usage": {"model": "small"}, "error": {"message": "HTTP 402"}},
        },
    )
    assert preview is not None
    asyncio.run(
        orchestration._emit_server_routing_decision(
            session.id, store, preview.candidate.model, preview.verdict()
        )
    )
    decision = store.list_items(session.id, type="routing_decision").data[0].data
    assert decision.source == "fallback" and not decision.applied
    assert decision.chain_id == "simple" and decision.would_switch_to == "secondary/small"
    assert client.get("/usage").json()["provider_health"][0]["reason"] == "credit"
    with workspace_scope(2):
        assert monitor.registry.health(monitor.targets(RESERVED_USER_LOCAL)[0]).state == "closed"
    assert client.post("/model-availability/reset", params=target).json() is True
    assert client.get("/usage").json()["provider_health"][0]["state"] == "closed"


# AC-007, AC-018 (API part), FR-017
def test_low_quota_pool_is_listed_and_reset(db_uri, monkeypatch):
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from omnigent.db.db_models import workspace_scope
    from omnigent.fallback import parse_fallback
    from omnigent.runtime import get_caps
    from omnigent.server.model_availability import ProviderMonitor
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.usage import create_usage_router

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(title="example", agent_id=_AGENT_ID)
    app = FastAPI()
    app.include_router(create_usage_router(store))
    client = TestClient(app)
    entries = [
        {"provider": "primary", "model": "small", "quota_pool": "account"},
        {"provider": "reserve", "model": "large"},
    ]
    monitor = ProviderMonitor(
        parse_fallback(
            {"enabled": True, "chains": {"economy": entries}},
            {"primary": set(), "reserve": set()},
        )
    )
    monkeypatch.setattr(get_caps(), "provider_monitor", monitor)
    resets_at = time.time() + 3600
    # The relay's handler for a harness ``provider.quota`` event.
    for used in (97, 40, 97):
        orchestration._record_provider_quota(
            store,
            session.id,
            {"type": "provider.quota", "pool": "codex", "used_percent": used}
            | {"resets_at": resets_at},
        )
    rows = {row["provider"]: row for row in client.get("/usage").json()["provider_health"]}
    assert rows["primary"]["quota_pool"] == "account"
    assert rows["codex"]["low_until"] == resets_at and rows["codex"]["state"] == "closed"
    # Another workspace neither sees nor resets this workspace's low pool.
    with workspace_scope(2):
        assert "codex" not in {
            row["provider"] for row in client.get("/usage").json()["provider_health"]
        }
        assert not client.post(
            "/model-availability/reset", params={"provider": "codex", "model": ""}
        ).json()
    assert client.post(
        "/model-availability/reset", params={"provider": "codex", "model": ""}
    ).json()
    assert "codex" not in {
        row["provider"] for row in client.get("/usage").json()["provider_health"]
    }


# AC-15
def test_model_availability_lists_and_resets_targets(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from omnigent.fallback import parse_fallback
    from omnigent.runtime import get_caps
    from omnigent.server.model_availability import ProviderMonitor
    from omnigent.server.routes.usage import create_usage_router
    from omnigent.stores.provider_health_store import ProviderHealthStore

    app = FastAPI()
    app.include_router(create_usage_router(SqlAlchemyConversationStore(db_uri)))
    client = TestClient(app)
    monkeypatch.setattr(get_caps(), "provider_monitor", None)
    assert client.get("/model-availability").json() == {
        "object": "model_availability",
        "enabled": False,
        "mode": None,
        "targets": [],
    }
    chain = [{"provider": "primary", "model": "small"}, {"provider": "reserve", "model": "large"}]
    settings = parse_fallback(
        {"enabled": True, "chains": {"economy": chain}}, {"primary": set(), "reserve": set()}
    )
    store = ProviderHealthStore(db_uri)
    monitor = ProviderMonitor(settings, store)
    monkeypatch.setattr(get_caps(), "provider_monitor", monitor)
    item = {"router_source": "fallback", "reason": "auth", "from_target": "primary/small"}
    monitor.record_decision(RESERVED_USER_LOCAL, item, 1000)
    monitor.save()
    report = client.get("/model-availability").json()
    assert report["enabled"] and report["mode"] == "enforce"
    primary, reserve = report["targets"]
    assert (primary["state"], primary["reason"], primary["open_until"]) == ("open", "auth", None)
    assert primary["last_failure"] == 1000 and reserve["state"] == "closed"
    params = {"provider": "primary", "model": "small"}
    assert client.post("/model-availability/reset", params=params).json() is True
    assert client.get("/model-availability").json()["targets"][0]["state"] == "closed"
    assert store.load() == []
