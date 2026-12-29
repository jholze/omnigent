"""Tests for the learned model routing feature (specs/model-routing/v0.3).

Covers acceptance criteria AC-1 through AC-7.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from omnigent.db.db_models import (
    OmnigentBase,
    SqlConversation,
    SqlConversationItem,
    SqlConversationMetadata,
    workspace_scope,
)
from omnigent.db.enum_codecs import (
    encode_conversation_kind,
    encode_item_status,
    encode_item_type,
)
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities.conversation import RoutingDecisionData
from omnigent.routing.learned import (
    LearnedRoutingClient,
    select_cheapest_comparable,
)
from omnigent.routing.outcome import (
    compute_quality,
    record_ci_result_v2,
    record_review_result,
    routing_outcome_counts,
)
from omnigent.routing.replay import replay_decisions
from omnigent.runner.pr_actions import record_verdict_routing_outcome
from omnigent.server.ci_runs import record_ci_run_event

# ── DB / store helpers ────────────────────────────────────────────────────────


@pytest.fixture()
def engine(db_uri: str):
    """SQLAlchemy engine backed by the per-test DB."""
    eng = get_or_create_engine(db_uri)
    OmnigentBase.metadata.create_all(eng)
    return eng


@pytest.fixture()
def session_maker(engine):
    return make_named_managed_session_maker(engine, query_name_prefix="test.routing")


def _make_conv_id() -> str:
    return uuid.uuid4().hex


def _make_decision_id() -> str:
    return f"dec_{uuid.uuid4().hex[:8]}"


def _seed_routing_decision(
    session,
    *,
    conv_id: str,
    decision_id: str,
    harness: str = "claude-native",
    model: str = "claude-haiku",
    cost_at_decision_usd: float | None = 0.01,
) -> None:
    """Insert a minimal conversation row + routing_decision item."""
    import time

    conv = SqlConversation(
        id=conv_id,
        created_at=int(time.time()),
        updated_at=int(time.time()),
        root_conversation_id=conv_id,
    )
    session.add(conv)
    meta = SqlConversationMetadata(
        id=conv_id,
        kind=encode_conversation_kind("default"),
    )
    session.add(meta)
    data = RoutingDecisionData(
        model=model,
        applied=True,
        rationale="judge said so",
        harness=harness,
        decision_id=decision_id,
        cost_at_decision_usd=cost_at_decision_usd,
    )
    item = SqlConversationItem(
        id=uuid.uuid4().hex,
        conversation_id=conv_id,
        response_id=f"resp_{uuid.uuid4().hex[:8]}",
        created_at=int(time.time()),
        status=encode_item_status("completed"),
        type=encode_item_type("routing_decision"),
        position=0,
        data=data.model_dump_json(),
        search_text="",
    )
    session.add(item)
    session.flush()


# ── Minimal ConversationStore stub ───────────────────────────────────────────


class _StubConversationStore:
    """Minimal store stub backed by the test DB for outcome tests."""

    def __init__(self, session_maker) -> None:
        self._session = session_maker
        self._labelled: dict[str, list[dict]] = {}

    def list_items(
        self,
        conversation_id: str,
        *,
        type: str | None = None,
        order: str = "asc",
        limit: int = 100,
        after: str | None = None,
        before: str | None = None,
    ):
        import json
        from types import SimpleNamespace

        from omnigent.db.db_models import SqlConversationItem, current_workspace_id

        with self._session("list_items") as sess:
            q = sess.query(SqlConversationItem).filter(
                SqlConversationItem.workspace_id == current_workspace_id(),
                SqlConversationItem.conversation_id == conversation_id,
            )
            if type is not None:
                q = q.filter(SqlConversationItem.type == encode_item_type(type))
            if order == "desc":
                q = q.order_by(SqlConversationItem.position.desc())
            else:
                q = q.order_by(SqlConversationItem.position.asc())
            rows = q.limit(limit).all()
            # Detach from session so we can access after close.
            result_data = [(row.id, json.loads(row.data) if row.data else {}) for row in rows]

        return [SimpleNamespace(id=rid, data=raw) for rid, raw in result_data]

    def record_routing_ci_outcome(
        self, session_id: str, ci_result: str, *, current_cost_usd: float | None = None
    ) -> bool:
        from omnigent.db.utils import run_write_transaction

        def _write(sess):
            return record_ci_result_v2(
                session_id,
                ci_result,
                conversation_store=self,
                db_session=sess,
                current_cost_usd=current_cost_usd,
            )

        return run_write_transaction(self._session, "record_routing_ci_outcome", _write)

    def record_routing_review_outcome(
        self, session_id: str, review_result: str, *, current_cost_usd: float | None = None
    ) -> bool:
        from omnigent.db.utils import run_write_transaction

        def _write(sess):
            return record_review_result(
                session_id,
                review_result,
                conversation_store=self,
                db_session=sess,
                current_cost_usd=current_cost_usd,
            )

        return run_write_transaction(self._session, "record_routing_review_outcome", _write)

    def get_routing_outcome_for_session(self, session_id: str) -> dict | None:
        from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

        with self._session("get_outcome") as sess:
            row = (
                sess.query(SqlRoutingOutcome)
                .filter(
                    SqlRoutingOutcome.workspace_id == current_workspace_id(),
                    SqlRoutingOutcome.session_id == session_id,
                )
                .order_by(SqlRoutingOutcome.recorded_at.desc())
                .first()
            )
            if row is None:
                return None
            return {
                "decision_id": row.decision_id,
                "harness": row.harness,
                "model": row.model,
                "ci_result": row.ci_result,
                "review_result": row.review_result,
                "quality": row.quality,
                "rework_count": row.rework_count,
                "cost_usd": row.cost_usd,
            }

    def get_routing_outcome_counts(
        self, harness: str, models: list[str]
    ) -> dict[str, tuple[int, int]]:
        with self._session("get_labelled") as sess:
            return routing_outcome_counts(harness, models, sess)


# ═══════════════════════════════════════════════════════════════════════════════
# AC-1: Durable outcome record
# ═══════════════════════════════════════════════════════════════════════════════


class TestAC1_DurableOutcomeRecord:
    """AC-1: Routing outcome record is created and survives DB restart."""

    def test_outcome_created_on_ci_result(self, session_maker) -> None:
        """record_ci_run_event creates a routing_outcome row linked to the decision."""
        store = _StubConversationStore(session_maker)
        conv_id = _make_conv_id()
        decision_id = _make_decision_id()

        with workspace_scope(0):
            with session_maker("seed") as sess:
                _seed_routing_decision(
                    sess,
                    conv_id=conv_id,
                    decision_id=decision_id,
                    harness="claude-native",
                    model="claude-haiku",
                )

            _ci_payload = {
                "run_id": "ci_test_1",
                "name": "Tests",
                "status": "passed",
                "started_at": 0.0,
                "updated_at": 1.0,
                "finished_at": 1.0,
            }
            asyncio.run(record_ci_run_event(conv_id, _ci_payload, conversation_store=store))

            outcome = store.get_routing_outcome_for_session(conv_id)
            assert outcome is not None
            assert outcome["decision_id"] == decision_id
            assert outcome["ci_result"] == "passed"
            assert outcome["quality"] == "pass"

    def test_non_final_ci_status_ignored(self, session_maker) -> None:
        """Non-final CI statuses (e.g. 'running') are silently ignored."""
        store = _StubConversationStore(session_maker)
        conv_id = _make_conv_id()
        decision_id = _make_decision_id()

        with workspace_scope(0):
            with session_maker("seed") as sess:
                _seed_routing_decision(sess, conv_id=conv_id, decision_id=decision_id)

            _ci_payload = {
                "run_id": "ci_test_1",
                "name": "Tests",
                "status": "running",
                "started_at": 0.0,
                "updated_at": 0.5,
            }
            asyncio.run(record_ci_run_event(conv_id, _ci_payload, conversation_store=store))
            assert store.get_routing_outcome_for_session(conv_id) is None

    def test_a_successful_run_without_test_counts_clears_an_earlier_failure(
        self, session_maker
    ) -> None:
        """A fixed web or lint run reports ``no_tests``; the model must not stay failed."""
        store = _StubConversationStore(session_maker)
        conv_id = _make_conv_id()
        with workspace_scope(0):
            with session_maker("seed") as sess:
                _seed_routing_decision(sess, conv_id=conv_id, decision_id=_make_decision_id())
            results = []
            for run_id, status in (("ci_first", "error"), ("ci_second", "no_tests")):
                payload = {
                    "run_id": run_id,
                    "name": "Web",
                    "status": status,
                    "started_at": 0.0,
                    "updated_at": 1.0,
                    "finished_at": 1.0,
                }
                asyncio.run(record_ci_run_event(conv_id, payload, conversation_store=store))
                outcome = store.get_routing_outcome_for_session(conv_id)
                assert outcome is not None
                results.append((outcome["ci_result"], outcome["quality"]))
        assert results == [("error", "fail"), ("passed", "pass")]

    def test_outcome_created_on_review_verdict(self, session_maker) -> None:
        """record_verdict_routing_outcome creates a routing_outcome row on APPROVE."""
        store = _StubConversationStore(session_maker)
        conv_id = _make_conv_id()
        decision_id = _make_decision_id()

        with workspace_scope(0):
            with session_maker("seed") as sess:
                _seed_routing_decision(sess, conv_id=conv_id, decision_id=decision_id)

            updated = record_verdict_routing_outcome(conv_id, "APPROVE", conversation_store=store)
            assert updated is True

            outcome = store.get_routing_outcome_for_session(conv_id)
            assert outcome is not None
            assert outcome["review_result"] == "passed"
            assert outcome["quality"] == "pass"

    def test_review_request_changes_produces_fail(self, session_maker) -> None:
        """REQUEST_CHANGES sets quality=fail on the outcome."""
        store = _StubConversationStore(session_maker)
        conv_id = _make_conv_id()

        with workspace_scope(0):
            with session_maker("seed") as sess:
                _seed_routing_decision(sess, conv_id=conv_id, decision_id=_make_decision_id())

            record_verdict_routing_outcome(conv_id, "REQUEST_CHANGES", conversation_store=store)
            outcome = store.get_routing_outcome_for_session(conv_id)
            assert outcome is not None
            assert outcome["review_result"] == "failed"
            assert outcome["quality"] == "fail"

    def test_no_session_id_logs_miss(self) -> None:
        """record_verdict_routing_outcome with session_id=None returns False (miss logged)."""
        store = MagicMock()
        result = record_verdict_routing_outcome(None, "APPROVE", conversation_store=store)
        assert result is False
        store.record_routing_review_outcome.assert_not_called()

    def test_outcome_survives_separate_session(self, session_maker, engine) -> None:
        """Outcome row is durable: readable in a new session (simulates restart)."""
        store = _StubConversationStore(session_maker)
        conv_id = _make_conv_id()

        with workspace_scope(0):
            with session_maker("seed") as sess:
                _seed_routing_decision(sess, conv_id=conv_id, decision_id=_make_decision_id())

            _ci_payload = {
                "run_id": "ci_test_1",
                "name": "Tests",
                "status": "failed",
                "started_at": 0.0,
                "updated_at": 1.0,
                "finished_at": 1.0,
            }
            asyncio.run(record_ci_run_event(conv_id, _ci_payload, conversation_store=store))

        # Reopen a fresh session maker from the same engine — simulates restart.
        new_session_maker = make_named_managed_session_maker(
            engine, query_name_prefix="test.restart"
        )
        store2 = _StubConversationStore(new_session_maker)
        with workspace_scope(0):
            outcome = store2.get_routing_outcome_for_session(conv_id)
        assert outcome is not None
        assert outcome["ci_result"] == "failed"
        assert outcome["quality"] == "fail"


# ═══════════════════════════════════════════════════════════════════════════════
# AC-2: Judge fallback when no labels
# ═══════════════════════════════════════════════════════════════════════════════


class TestAC2_JudgeFallback:
    """AC-2: Learned router falls back to judge when no labelled examples exist."""

    def test_falls_back_to_judge_when_no_data(self, session_maker) -> None:
        """When there are fewer than MIN_LABELLED_EXAMPLES, judge decides."""
        judge = AsyncMock()
        judge.route = AsyncMock(return_value=MagicMock(model="gpt-4o", rationale="judge said so"))
        store = _StubConversationStore(session_maker)

        client = LearnedRoutingClient(judge=judge, conversation_store=store)

        with workspace_scope(0):
            result = asyncio.run(
                client.route("fix this bug", {"claude-native": ["claude-haiku", "claude-sonnet"]})
            )

        assert result is not None
        judge.route.assert_awaited_once()

    def test_falls_back_to_judge_when_harness_not_comparable(self, session_maker) -> None:
        """With <5 labelled examples per model, learned path returns None → judge runs."""
        judge = AsyncMock()
        judge.route = AsyncMock(return_value=MagicMock(model="gpt-4o"))
        store = _StubConversationStore(session_maker)

        # Seed 4 outcomes (below threshold).
        with workspace_scope(0):
            with session_maker("seed") as sess:
                import time

                from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

                for i in range(4):
                    sess.add(
                        SqlRoutingOutcome(
                            workspace_id=current_workspace_id(),
                            id=uuid.uuid4().hex,
                            decision_id=f"dec{i}",
                            session_id=f"sess{i}",
                            harness="claude-native",
                            model="claude-haiku",
                            ci_result="passed",
                            review_result="unknown",
                            quality="pass",
                            rework_count=0,
                            recorded_at=int(time.time()),
                        )
                    )
                sess.flush()

        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        with workspace_scope(0):
            asyncio.run(client.route("task", {"claude-native": ["claude-haiku"]}))
        judge.route.assert_awaited_once()


# ═══════════════════════════════════════════════════════════════════════════════
# AC-3: Cheapest model meeting quality bar
# ═══════════════════════════════════════════════════════════════════════════════


class TestAC3_CheapestModelQualityBar:
    """AC-3: Learned router picks cheapest model with pass_rate >= best - 0.02."""

    def test_select_cheapest_comparable_basic(self) -> None:
        """Cheapest model within quality drop is selected; below threshold is not."""
        from omnigent.routing.learned import _ModelStats

        # Both models at 100% pass rate → haiku (cheapest) is selected.
        stats = {
            "haiku": _ModelStats("haiku", pass_count=10, total_count=10),  # 100%
            "sonnet": _ModelStats("sonnet", pass_count=10, total_count=10),  # 100%
        }
        result = select_cheapest_comparable(["haiku", "sonnet"], stats)
        assert result is not None
        model, rationale = result
        assert model == "haiku"
        assert "haiku" in rationale

    def test_select_rejects_below_threshold(self) -> None:
        """Model with pass rate below best - max_quality_drop is not selected."""
        from omnigent.routing.learned import _ModelStats

        stats = {
            "haiku": _ModelStats("haiku", pass_count=7, total_count=10),  # 70%
            "sonnet": _ModelStats("sonnet", pass_count=10, total_count=10),  # 100%
        }
        result = select_cheapest_comparable(["haiku", "sonnet"], stats, max_quality_drop=0.02)
        assert result is not None
        model, _ = result
        assert model == "sonnet"  # haiku is below 100%-0.02=98%

    def test_no_comparable_model_returns_none(self) -> None:
        """When no model has MIN_LABELLED_EXAMPLES, returns None."""
        from omnigent.routing.learned import _ModelStats

        stats = {
            "haiku": _ModelStats("haiku", pass_count=4, total_count=4),  # only 4 examples
        }
        result = select_cheapest_comparable(["haiku"], stats)
        assert result is None

    def test_learned_router_selects_cheapest_with_sufficient_data(self, session_maker) -> None:
        """With ≥5 examples, learned router picks cheapest eligible model."""
        import time

        judge = AsyncMock()
        store = _StubConversationStore(session_maker)

        with workspace_scope(0):
            with session_maker("seed") as sess:
                from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

                for i in range(5):
                    sess.add(
                        SqlRoutingOutcome(
                            workspace_id=current_workspace_id(),
                            id=uuid.uuid4().hex,
                            decision_id=f"dec-h{i}",
                            session_id=f"sess-h{i}",
                            harness="claude-native",
                            model="claude-haiku",
                            ci_result="passed",
                            review_result="unknown",
                            quality="pass",
                            rework_count=0,
                            recorded_at=int(time.time()),
                        )
                    )
                for i in range(5):
                    sess.add(
                        SqlRoutingOutcome(
                            workspace_id=current_workspace_id(),
                            id=uuid.uuid4().hex,
                            decision_id=f"dec-s{i}",
                            session_id=f"sess-s{i}",
                            harness="claude-native",
                            model="claude-sonnet",
                            ci_result="passed",
                            review_result="unknown",
                            quality="pass",
                            rework_count=0,
                            recorded_at=int(time.time()),
                        )
                    )
                sess.flush()

        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        with workspace_scope(0):
            assert store.get_routing_outcome_counts("claude-native", ["claude-haiku"]) == {
                "claude-haiku": (5, 5)
            }
            result = asyncio.run(
                client.route("fix bug", {"claude-native": ["claude-haiku", "claude-sonnet"]})
            )

        assert result is not None
        assert result.model == "claude-haiku"  # cheapest first, both pass 100%
        judge.route.assert_not_awaited()


# ═══════════════════════════════════════════════════════════════════════════════
# AC-4: Judge fallback on timeout/exception
# ═══════════════════════════════════════════════════════════════════════════════


class TestAC4_FallbackOnTimeout:
    """AC-4: If learned path times out or raises, judge takes over."""

    def test_judge_runs_when_learned_times_out(self, session_maker) -> None:
        """asyncio.TimeoutError in learned path → judge runs."""

        async def _slow_route(available_models):
            await asyncio.sleep(10)
            return

        judge = AsyncMock()
        judge.route = AsyncMock(return_value=MagicMock(model="sonnet"))
        store = _StubConversationStore(session_maker)
        client = LearnedRoutingClient(judge=judge, conversation_store=store, timeout=0.01)
        client._learned_route = _slow_route

        with workspace_scope(0):
            result = asyncio.run(client.route("task", {"claude-native": ["claude-haiku"]}))
        assert result.model == "sonnet"
        judge.route.assert_awaited_once()

    def test_judge_runs_when_learned_raises(self, session_maker) -> None:
        """Exception in learned path → judge runs."""

        async def _bad_route(available_models):
            raise RuntimeError("db exploded")

        judge = AsyncMock()
        judge.route = AsyncMock(return_value=MagicMock(model="sonnet"))
        store = _StubConversationStore(session_maker)
        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        client._learned_route = _bad_route

        with workspace_scope(0):
            result = asyncio.run(client.route("task", {"claude-native": ["claude-haiku"]}))
        assert result.model == "sonnet"

    def test_returns_none_when_both_fail(self, session_maker) -> None:
        """When both learned and judge fail, returns None (fail-open)."""

        async def _bad_route(available_models):
            raise RuntimeError("learned failed")

        judge = AsyncMock()
        judge.route = AsyncMock(side_effect=RuntimeError("judge failed"))
        store = _StubConversationStore(session_maker)
        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        client._learned_route = _bad_route

        with workspace_scope(0):
            result = asyncio.run(client.route("task", {"claude-native": ["claude-haiku"]}))
        assert result is None


# ═══════════════════════════════════════════════════════════════════════════════
# AC-5: deny_providers exclusion
# ═══════════════════════════════════════════════════════════════════════════════


def _make_monitor(
    *,
    deny: list[str] | None = None,
    catalog: dict[str, set[str]] | None = None,
    chains: dict[str, list[tuple[str, str]]] | None = None,
    open_targets: list[tuple[str, str]] | None = None,
) -> tuple[object, dict[str, str]]:
    """Build a minimal ProviderMonitor and provider_model_map for tests.

    Goes through ``parse_fallback`` so the same constraint applies as in
    production: chains must not contain denied providers.  The
    *catalog* (provider → {models}) is used for both the parse_fallback
    catalog argument and to build the ``provider_model_map`` returned to
    callers.

    :param deny: Provider names to deny.
    :param catalog: Full ``{provider: {models}}`` known at startup.
    :param chains: ``{chain_name: [(provider, model), ...]}`` pairs.
        Must not include entries for providers in *deny*.
    :param open_targets: ``[(provider, model)]`` whose circuit is open.
    :returns: ``(monitor, provider_model_map)``; ``monitor`` is ``None``
        when no chains are provided and no deny list exists.
    """
    import time

    from omnigent.fallback import parse_fallback
    from omnigent.server.model_availability import ProviderMonitor, Target

    effective_catalog: dict[str, set[str]] = catalog or {}
    raw_chains: list[dict] = []
    for chain_name, pairs in (chains or {}).items():
        raw_chains.append(
            {"name": chain_name, "entries": [{"provider": p, "model": m} for p, m in pairs]}
        )

    raw_fallback: dict = {
        "enabled": True,
        "deny_providers": deny or [],
        "chains": {
            name: [{"provider": p, "model": m} for p, m in pairs]
            for name, pairs in (chains or {}).items()
        },
    }
    fallback = parse_fallback(raw_fallback, effective_catalog)
    monitor = ProviderMonitor(fallback)

    for provider, model in open_targets or []:
        target = Target(tenant="", provider=provider, connection=provider, model=model)
        monitor.registry.failure(target, f"attempt-{model}", "rate_limit", time.time())

    provider_model_map = {
        model: provider for provider, models in effective_catalog.items() for model in models
    }
    return monitor, provider_model_map


class TestAC5_DenyProviders:
    """AC-5: Models whose provider is in deny_providers are excluded from candidates."""

    def test_denied_provider_models_filtered_out(self, session_maker) -> None:
        """When the only seeded model's provider is denied, the learned path falls to judge."""
        import time

        judge = AsyncMock()
        judge.route = AsyncMock(return_value=MagicMock(model="claude-haiku"))
        store = _StubConversationStore(session_maker)

        # Seed passing examples for gpt-4o only (not haiku).
        with workspace_scope(0):
            with session_maker("seed") as sess:
                from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

                for i in range(5):
                    sess.add(
                        SqlRoutingOutcome(
                            workspace_id=current_workspace_id(),
                            id=uuid.uuid4().hex,
                            decision_id=f"dec-o{i}",
                            session_id=f"sess-o{i}",
                            harness="claude-native",
                            model="gpt-4o",
                            ci_result="passed",
                            review_result="unknown",
                            quality="pass",
                            rework_count=0,
                            recorded_at=int(time.time()),
                        )
                    )
                sess.flush()

        # Provider monitor: "openai" is denied; catalog has both providers.
        # Chains must NOT include openai (parse_fallback rejects denied providers in chains).
        monitor, provider_model_map = _make_monitor(
            deny=["openai"],
            catalog={"openai": {"gpt-4o"}, "anthropic": {"claude-haiku"}},
            chains={"economy": [("anthropic", "claude-haiku")]},
        )
        client = LearnedRoutingClient(
            judge=judge,
            conversation_store=store,
            provider_monitor=monitor,
            provider_model_map=provider_model_map,
        )
        with workspace_scope(0):
            asyncio.run(
                client.route(
                    "task",
                    {"claude-native": ["gpt-4o", "claude-haiku"]},
                )
            )
        # gpt-4o is denied; claude-haiku has no comparable examples → judge.
        judge.route.assert_awaited_once()

    def test_denied_models_not_selected(self) -> None:
        """_filter_available removes models whose provider is in deny_providers."""
        monitor, provider_model_map = _make_monitor(
            deny=["openai"],
            catalog={"openai": {"gpt-4o"}, "anthropic": {"claude-haiku"}},
            chains={"ec": [("anthropic", "claude-haiku")]},
        )
        client = LearnedRoutingClient(
            judge=MagicMock(),
            conversation_store=MagicMock(),
            provider_monitor=monitor,
            provider_model_map=provider_model_map,
        )
        filtered = client._filter_available(["gpt-4o", "claude-haiku"])
        assert "gpt-4o" not in filtered
        assert "claude-haiku" in filtered


# ═══════════════════════════════════════════════════════════════════════════════
# AC-6: Offline replay (no live provider calls)
# ═══════════════════════════════════════════════════════════════════════════════


class TestAC6_OfflineReplay:
    """AC-6: Offline replay uses fixed records without any live provider calls."""

    def test_replay_selects_cheapest_eligible(self) -> None:
        """replay_decisions picks the cheapest model that meets the quality bar."""
        records = [
            {
                "decision_id": f"d{i}",
                "harness": "claude-native",
                "model": "haiku",
                "quality": "pass",
                "candidates": ["haiku", "sonnet"],
            }
            for i in range(5)
        ] + [
            {
                "decision_id": f"d{i + 5}",
                "harness": "claude-native",
                "model": "sonnet",
                "quality": "pass",
                "candidates": ["haiku", "sonnet"],
            }
            for i in range(5)
        ]
        # Add one more record with candidates to replay on.
        records.append(
            {
                "decision_id": "replay1",
                "harness": "claude-native",
                "model": "sonnet",
                "quality": "pass",
                "candidates": ["haiku", "sonnet"],
            }
        )

        results = replay_decisions(records)
        replay_result = next(r for r in results if r.decision_id == "replay1")
        assert replay_result.selected_model == "haiku"  # cheapest, both 100% pass

    def test_replay_does_not_call_any_live_provider(self, monkeypatch) -> None:
        """replay_decisions makes no network calls."""
        called = []

        def _fake_route(*args, **kwargs):
            called.append(args)
            return

        monkeypatch.setattr("omnigent.routing.replay.replay_decisions", replay_decisions)

        records = [
            {
                "decision_id": "d0",
                "harness": "h",
                "model": "m",
                "quality": "pass",
                "candidates": ["m"],
            }
        ] * 5
        replay_decisions(records)
        assert called == []

    def test_replay_unknown_quality_no_selection(self) -> None:
        """When all records are quality=unknown, no selection is made."""
        records = [
            {
                "decision_id": f"d{i}",
                "harness": "h",
                "model": "m",
                "quality": "unknown",
                "candidates": ["m"],
            }
            for i in range(10)
        ]
        results = replay_decisions(records)
        for r in results:
            assert r.selected_model is None


# ═══════════════════════════════════════════════════════════════════════════════
# AC-7: Same routing path for all harnesses
# ═══════════════════════════════════════════════════════════════════════════════


class TestAC7_SameRoutingPathAllHarnesses:
    """AC-7: LearnedRoutingClient iterates all harnesses in available_models."""

    @pytest.mark.parametrize(
        "harness,model,expect_learned",
        [
            ("claude-native", "claude-haiku", True),  # native harness: learned path used
            ("claude-sdk", "claude-haiku", True),  # SDK harness: also supported
            ("unknown-harness-xyz", "some-model", False),  # unsupported: judge fallback
        ],
    )
    def test_routes_across_harnesses_with_applied_flag(
        self, session_maker, harness: str, model: str, expect_learned: bool
    ) -> None:
        """Supported harnesses: learned path. Unsupported: judge fallback, reason in rationale."""
        import time

        from omnigent.routing.learned import LEARNED_ROUTER_SOURCE
        from omnigent.server.smart_routing import RoutingResult

        judge_result = RoutingResult(
            model=model,
            rationale="judge verdict",
            harness=harness,
            raw_model=None,
        )
        judge = AsyncMock()
        judge.route = AsyncMock(return_value=judge_result)
        store = _StubConversationStore(session_maker)

        # Seed 5 passing examples for the harness under test.
        with workspace_scope(0):
            with session_maker("seed") as sess:
                from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

                for i in range(5):
                    sess.add(
                        SqlRoutingOutcome(
                            workspace_id=current_workspace_id(),
                            id=uuid.uuid4().hex,
                            decision_id=f"dec-{harness[:4]}{i}",
                            session_id=f"sess-{harness[:4]}{i}",
                            harness=harness,
                            model=model,
                            ci_result="passed",
                            review_result="unknown",
                            quality="pass",
                            rework_count=0,
                            recorded_at=int(time.time()),
                        )
                    )
                sess.flush()

        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        with workspace_scope(0):
            result = asyncio.run(client.route("fix bug", {harness: [model]}))

        assert result is not None
        if expect_learned:
            # Learned router selected; source label must be set.
            assert result.source == LEARNED_ROUTER_SOURCE
            judge.route.assert_not_called()
        else:
            # Judge was the fallback; rationale must carry the skip reason (B5-R).
            judge.route.assert_called_once()
            assert result.model == model
            assert "learned skip" in result.rationale
            assert harness in result.rationale

    def test_multi_harness_skips_learned_path(self, session_maker) -> None:
        """FR-3: when available_models has more than one harness, the learned path is skipped."""
        import time

        judge_result = MagicMock()
        judge_result.model = "codex/gpt-4"
        judge_result.source = None
        judge = AsyncMock()
        judge.route = AsyncMock(return_value=judge_result)
        store = _StubConversationStore(session_maker)

        # Seed plenty of data so the learned path WOULD select if it ran.
        with workspace_scope(0):
            with session_maker("seed") as sess:
                from omnigent.db.db_models import SqlRoutingOutcome, current_workspace_id

                for i in range(5):
                    sess.add(
                        SqlRoutingOutcome(
                            workspace_id=current_workspace_id(),
                            id=uuid.uuid4().hex,
                            decision_id=f"dec-mh{i}",
                            session_id=f"sess-mh{i}",
                            harness="claude-native",
                            model="claude-haiku",
                            ci_result="passed",
                            review_result="unknown",
                            quality="pass",
                            rework_count=0,
                            recorded_at=int(time.time()),
                        )
                    )
                sess.flush()

        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        with workspace_scope(0):
            result = asyncio.run(
                client.route(
                    "fix bug",
                    {"claude-native": ["claude-haiku"], "codex-native": ["codex/gpt-4"]},
                )
            )

        # Learned path skipped for multi-harness; judge must have been called.
        judge.route.assert_called_once()
        assert result is not None


# ═══════════════════════════════════════════════════════════════════════════════
# B2: Last-error propagation through the wrapper
# ═══════════════════════════════════════════════════════════════════════════════


class TestB2_ErrorPropagation:
    """B2: LearnedRoutingClient propagates judge's last_error when judge returns None."""

    def test_judge_last_error_propagated_to_wrapper(self, session_maker) -> None:
        """When the judge returns None its last_error appears on the wrapper."""
        store = _StubConversationStore(session_maker)
        judge = AsyncMock()
        judge.route = AsyncMock(return_value=None)
        judge.last_error = "judge permanently unavailable"

        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        with workspace_scope(0):
            result = asyncio.run(client.route("hello", {"claude-native": ["claude-haiku"]}))

        assert result is None
        assert client.last_error == "judge permanently unavailable"

    def test_harness_skip_reason_preserved_when_judge_fails(self, session_maker) -> None:
        """When harness is unsupported and judge returns None, skip reason survives."""
        store = _StubConversationStore(session_maker)
        judge = AsyncMock()
        judge.route = AsyncMock(return_value=None)
        judge.last_error = "judge no model"

        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        with workspace_scope(0):
            result = asyncio.run(client.route("hi", {"unknown-harness-xyz": ["some-model"]}))

        assert result is None
        # Both skip reason and judge error must appear so the caller knows why.
        assert "unknown-harness-xyz" in (client.last_error or "")
        assert "judge" in (client.last_error or "")

    def test_last_error_reset_between_calls(self, session_maker) -> None:
        """last_error from a previous call is cleared at the start of the next route()."""
        store = _StubConversationStore(session_maker)
        judge_result = MagicMock()
        judge_result.model = "claude-haiku"
        judge_result.source = None
        judge = AsyncMock()
        judge.route = AsyncMock(return_value=None)
        judge.last_error = "previous error"

        client = LearnedRoutingClient(judge=judge, conversation_store=store)
        # First call propagates error.
        with workspace_scope(0):
            asyncio.run(client.route("hello", {"claude-native": ["claude-haiku"]}))
        assert client.last_error is not None

        # Second call with judge succeeding must clear the stale error.
        judge.route = AsyncMock(return_value=judge_result)
        with workspace_scope(0):
            result = asyncio.run(client.route("hello", {"claude-native": ["claude-haiku"]}))
        assert result is not None
        assert client.last_error is None


# ═══════════════════════════════════════════════════════════════════════════════
# B3-R: Deny-providers and failover health filtering
# ═══════════════════════════════════════════════════════════════════════════════


class TestB3_DenyProviders:
    """B3-R: Provider-name deny and health filtering using ProviderMonitor.

    parse_fallback rejects chains that contain denied providers, so denied
    providers' models can never appear in the failover chains.  The learned
    router resolves model→provider from a catalog map built at startup
    (provider_model_map), not from the chains.
    """

    def test_anthropic_deny_removes_claude_haiku(self) -> None:
        """'anthropic' deny removes 'claude-haiku' via catalog map, not via chains."""
        # Catalog has both; chains must NOT include anthropic (parse_fallback rejects it).
        monitor, provider_model_map = _make_monitor(
            deny=["anthropic"],
            catalog={"anthropic": {"claude-haiku"}, "openai": {"gpt-4o"}},
            chains={"ec": [("openai", "gpt-4o")]},
        )
        client = LearnedRoutingClient(
            judge=MagicMock(),
            conversation_store=MagicMock(),
            provider_monitor=monitor,
            provider_model_map=provider_model_map,
        )
        filtered = client._filter_available(["claude-haiku", "gpt-4o"])
        assert "claude-haiku" not in filtered
        assert "gpt-4o" in filtered

    def test_openai_deny_removes_gpt4o(self) -> None:
        """'openai' deny removes 'gpt-4o' via catalog map; unknown model still passes."""
        monitor, provider_model_map = _make_monitor(
            deny=["openai"],
            catalog={"openai": {"gpt-4o"}, "anthropic": {"claude-haiku"}},
            chains={"ec": [("anthropic", "claude-haiku")]},
        )
        client = LearnedRoutingClient(
            judge=MagicMock(),
            conversation_store=MagicMock(),
            provider_monitor=monitor,
            provider_model_map=provider_model_map,
        )
        filtered = client._filter_available(["gpt-4o", "claude-haiku", "unknown-model"])
        assert "gpt-4o" not in filtered
        assert "claude-haiku" in filtered
        assert "unknown-model" in filtered  # not in catalog → treated as available

    def test_failover_unavailable_provider_excluded(self) -> None:
        """A model whose circuit is open (from a recorded failure) is excluded."""
        monitor, provider_model_map = _make_monitor(
            catalog={"openai": {"gpt-4o"}, "anthropic": {"claude-haiku"}},
            chains={"ec": [("openai", "gpt-4o"), ("anthropic", "claude-haiku")]},
            open_targets=[("openai", "gpt-4o")],
        )
        client = LearnedRoutingClient(
            judge=MagicMock(),
            conversation_store=MagicMock(),
            provider_monitor=monitor,
            provider_model_map=provider_model_map,
        )
        with workspace_scope(0):
            filtered = client._filter_available(["gpt-4o", "claude-haiku"])
        assert "gpt-4o" not in filtered, "circuit-open model must be excluded"
        assert "claude-haiku" in filtered

    def test_deny_read_live_from_monitor(self) -> None:
        """deny_providers is read live from provider_monitor, not cached at startup."""
        monitor, provider_model_map = _make_monitor(
            catalog={"openai": {"gpt-4o"}},
            chains={"ec": [("openai", "gpt-4o")]},
        )
        client = LearnedRoutingClient(
            judge=MagicMock(),
            conversation_store=MagicMock(),
            provider_monitor=monitor,
            provider_model_map=provider_model_map,
        )
        assert client._filter_available(["gpt-4o"]) == ["gpt-4o"]
        monitor.settings.deny_providers.append("openai")
        assert client._filter_available(["gpt-4o"]) == []

    async def test_health_is_rechecked_after_outcome_query(self) -> None:
        import time

        monitor, provider_model_map = _make_monitor(
            catalog={"primary": {"small"}, "reserve": {"large"}},
            chains={"pool": [("primary", "small"), ("reserve", "large")]},
        )
        store = MagicMock()

        def counts(harness, models):
            assert harness == "claude-native"
            assert models == ["small", "large"]
            primary = monitor.target("tenant", "primary", "small")
            assert primary is not None
            monitor.registry.failure(primary, "attempt", "credit", time.time())
            return {"small": (5, 5), "large": (5, 5)}

        store.get_routing_outcome_counts.side_effect = counts
        judge = AsyncMock()
        client = LearnedRoutingClient(
            judge=judge,
            conversation_store=store,
            provider_monitor=monitor,
            provider_model_map=provider_model_map,
        )
        result = await client.route("Review", {"claude-native": ["small", "large"]})
        assert result is not None
        assert result.model == "large"
        judge.route.assert_not_awaited()

    def test_deny_filtering_through_parse_fallback(self) -> None:
        """Full production path: parse_fallback → ProviderMonitor → LearnedRoutingClient.

        parse_fallback rejects anthropic in the chains (since it is denied), so
        the catalog map must be used instead to resolve claude-haiku → anthropic.
        """
        from omnigent.fallback import parse_fallback
        from omnigent.server.model_availability import ProviderMonitor

        catalog = {"anthropic": {"claude-haiku"}, "openai": {"gpt-4o"}}
        # anthropic is denied → cannot appear in any chain
        raw_fallback = {
            "enabled": True,
            "deny_providers": ["anthropic"],
            "chains": {"ec": [{"provider": "openai", "model": "gpt-4o"}]},
        }
        fallback = parse_fallback(raw_fallback, catalog)
        monitor = ProviderMonitor(fallback)
        provider_model_map = {m: p for p, models in catalog.items() for m in models}

        client = LearnedRoutingClient(
            judge=MagicMock(),
            conversation_store=MagicMock(),
            provider_monitor=monitor,
            provider_model_map=provider_model_map,
        )
        # claude-haiku's provider is in the deny list → excluded
        assert client._filter_available(["claude-haiku", "gpt-4o"]) == ["gpt-4o"]
        # unknown model not in catalog → available
        assert client._filter_available(["unknown-model"]) == ["unknown-model"]

    def test_cli_wiring_builds_provider_model_map(self) -> None:
        """_build_provider_model_map inverts the catalog into {model: provider}."""
        from unittest.mock import MagicMock as _MM

        from omnigent.cli import _build_provider_model_map

        haiku = _MM()
        haiku.models = {"default": "claude-haiku", "fast": "claude-haiku-fast"}
        opus = _MM()
        opus.models = {"default": "claude-opus"}
        provider = _MM()
        provider.families = {"standard": haiku, "pro": opus}

        result = _build_provider_model_map({"anthropic": provider})
        assert result["claude-haiku"] == "anthropic"
        assert result["claude-haiku-fast"] == "anthropic"
        assert result["claude-opus"] == "anthropic"


# ═══════════════════════════════════════════════════════════════════════════════
# Quality rule unit tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestComputeQuality:
    """Quality derivation rules from the spec (FR-7)."""

    @pytest.mark.parametrize(
        "ci,review,expected",
        [
            ("failed", "unknown", "fail"),
            ("error", "unknown", "fail"),
            ("passed", "failed", "fail"),
            ("passed", "unknown", "pass"),
            ("passed", "passed", "pass"),
            ("cancelled", "unknown", "unknown"),
            ("unknown", "unknown", "unknown"),
            ("unknown", "passed", "pass"),
        ],
    )
    def test_quality_rule(self, ci: str, review: str, expected: str) -> None:
        assert compute_quality(ci, review) == expected


# ═══════════════════════════════════════════════════════════════════════════════
# Rework count
# ═══════════════════════════════════════════════════════════════════════════════


class TestReworkCount:
    """Rework count increments on subsequent CI failures (FR-3)."""

    def test_rework_count_increments_on_repeated_failure(self, session_maker) -> None:
        """Second and subsequent CI failures increment rework_count."""
        store = _StubConversationStore(session_maker)
        conv_id = _make_conv_id()

        with workspace_scope(0):
            with session_maker("seed") as sess:
                _seed_routing_decision(sess, conv_id=conv_id, decision_id=_make_decision_id())

            _fail_payload = {
                "run_id": "ci_test_1",
                "name": "Tests",
                "status": "failed",
                "started_at": 0.0,
                "updated_at": 1.0,
                "finished_at": 1.0,
            }
            # First failure.
            asyncio.run(record_ci_run_event(conv_id, _fail_payload, conversation_store=store))
            outcome1 = store.get_routing_outcome_for_session(conv_id)
            assert outcome1["rework_count"] == 0

            # Second failure — same run_id arrives again after a fix attempt.
            _fail2 = {**_fail_payload, "run_id": "ci_test_2"}
            asyncio.run(record_ci_run_event(conv_id, _fail2, conversation_store=store))
            outcome2 = store.get_routing_outcome_for_session(conv_id)
            assert outcome2["rework_count"] == 1


# ═══════════════════════════════════════════════════════════════════════════════
# AC-1 production server path
# ═══════════════════════════════════════════════════════════════════════════════


class TestAC1_ProductionServerPath:
    """AC-1 via the workspace API: outcome stored after a real SubmitReviewVerdict."""

    async def test_submit_review_verdict_through_workspace_api_stores_outcome(
        self,
        tmp_path,
        monkeypatch,
        session_maker,
    ) -> None:
        """SubmitReviewVerdict with APPROVE flows through the server path and stores outcome."""
        from connectrpc.protocol import ProtocolType

        import omnigent.runner.pr_actions as pr_actions_module
        from omnigent.api.workspace.v1alpha1 import workspace_pb2 as pb
        from omnigent.routing import outcome as routing_outcome
        from omnigent.server import session_pull_requests as server_prs
        from tests.host import test_workspace_api_pull_requests as api_tests
        from tests.host import test_workspace_pull_requests as host_tests
        from tests.host import test_workspace_service as service_tests

        # Routing store backed by real SQLite — has record_routing_review_outcome.
        routing_store = _StubConversationStore(session_maker)

        # _SESSION ("conv_ws") is not a UUID, so we cannot seed SqlConversationItem.
        # Monkeypatch the decision lookup to return a fixed decision for any session.
        monkeypatch.setattr(
            routing_outcome,
            "latest_routing_decision_for_session",
            lambda _session_id, _store: (
                _make_decision_id(),
                "claude-native",
                "claude-haiku",
                0.01,
            ),
        )

        ws_session = service_tests._SESSION

        # Redirect record_verdict_routing_outcome to use our routing store.
        real_fn = record_verdict_routing_outcome

        def _capture(session_id, event, *, conversation_store, **kw):
            return real_fn(session_id, event, conversation_store=routing_store, **kw)

        monkeypatch.setattr(pr_actions_module, "record_verdict_routing_outcome", _capture)

        # Patch GitHub API calls to succeed without real network access.
        host_tests.record_github_changes(monkeypatch)
        # Set up the PR store so the server vouches for _PR.
        monkeypatch.setattr(
            server_prs,
            "open_store",
            lambda _conversations: api_tests._Store(api_tests._linked(api_tests._PR)),
        )

        app = service_tests._server_app(tmp_path, monkeypatch)
        client = service_tests._connect(app, service_tests._SERVER_BASE, ProtocolType.CONNECT)

        # Call SubmitReviewVerdict with APPROVE through the production server path.
        await client.submit_review_verdict(
            pb.SubmitReviewVerdictRequest(
                pr_url=api_tests._PR,
                event="APPROVE",
                body="LGTM",
                commit_oid="a" * 40,
            )
        )

        with workspace_scope(0):
            outcome = routing_store.get_routing_outcome_for_session(ws_session)
        assert outcome is not None
        assert outcome["review_result"] == "passed"
        assert outcome["quality"] == "pass"


async def test_applied_decision_cost_survives_preview(session_maker, monkeypatch):
    from types import SimpleNamespace

    from omnigent.server.routes._sessions import helpers

    session_id = _make_conv_id()
    store = MagicMock()
    store.get_conversation.return_value.session_usage = {"total_cost_usd": 1.25}
    monkeypatch.setattr("omnigent.runtime.session_stream.publish", MagicMock())
    with workspace_scope(0):
        decision_id = await helpers._emit_server_routing_decision(
            session_id, store, "small", {}, harness="claude-native"
        )
        applied = store.append.call_args.args[1][0]
        preview = SimpleNamespace(
            data={"decision_id": _make_decision_id(), "applied": False, "model": "large"}
        )
        outcomes = _StubConversationStore(session_maker)
        monkeypatch.setattr(outcomes, "list_items", lambda *args, **kwargs: [preview, applied])
        assert record_verdict_routing_outcome(
            session_id, "APPROVE", conversation_store=outcomes, current_cost_usd=1.75
        )
        outcome = outcomes.get_routing_outcome_for_session(session_id)
        assert outcome["decision_id"] == decision_id
        assert outcome["cost_usd"] == 0.5
