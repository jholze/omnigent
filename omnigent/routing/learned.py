"""Learned model router: selects the cheapest model that meets a quality bar.

The learned router wraps the existing Smart Routing judge.  It selects when
at least one candidate model of the same harness has 5 labelled (pass/fail)
outcome examples; otherwise the judge decides.

A model is comparable when it has at least :data:`MIN_LABELLED_EXAMPLES`
labelled examples.  Among comparable models of the same harness the router
picks the cheapest whose pass rate is at least
``best_pass_rate - max_quality_drop`` (default :data:`DEFAULT_MAX_QUALITY_DROP`).

The router does **not** select a model for a harness where
:func:`~omnigent.models.model_override.harness_supports_model_override` returns
``False``.  In that case the judge runs and the decision is recorded with
``applied=False`` and a reason.

Provider failover is a separate layer.  Providers listed in ``deny_providers``
or marked unavailable by failover are excluded from the candidate set.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omnigent.server.model_availability import ProviderMonitor
    from omnigent.server.smart_routing import RoutingClient, RoutingResult
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

#: Minimum labelled examples before a model is comparable.
MIN_LABELLED_EXAMPLES: int = 5

#: Maximum pass-rate drop allowed when choosing a cheaper model.
#: A candidate is eligible when its pass rate >= best_pass_rate - max_quality_drop.
DEFAULT_MAX_QUALITY_DROP: float = 0.02

#: source label written onto routing decisions made by the learned router.
LEARNED_ROUTER_SOURCE: str = "learned"


@dataclass(frozen=True)
class _ModelStats:
    model: str
    pass_count: int
    total_count: int

    @property
    def pass_rate(self) -> float:
        return self.pass_count / self.total_count if self.total_count else 0.0

    @property
    def is_comparable(self) -> bool:
        return self.total_count >= MIN_LABELLED_EXAMPLES


def _build_stats(outcomes: list[dict[str, Any]]) -> dict[str, _ModelStats]:
    """Group outcomes by model and compute pass rates from labelled (pass/fail) records only."""
    counts: dict[str, list[int]] = {}
    for row in outcomes:
        quality = row.get("quality", "unknown")
        if quality not in {"pass", "fail"}:
            continue  # skip unknown — only labelled records count
        model = row.get("model", "unknown")
        if model not in counts:
            counts[model] = [0, 0]
        counts[model][1] += 1  # labelled total
        if quality == "pass":
            counts[model][0] += 1  # pass count
    return {
        model: _ModelStats(model=model, pass_count=v[0], total_count=v[1])
        for model, v in counts.items()
    }


def select_cheapest_comparable(
    candidates: list[str],
    stats: dict[str, _ModelStats],
    *,
    max_quality_drop: float = DEFAULT_MAX_QUALITY_DROP,
) -> tuple[str, str] | None:
    """Select cheapest candidate meeting the quality bar.

    :param candidates: Candidate model ids, ordered **cheapest first**.
    :param stats: Per-model labelled outcome statistics for the same harness.
    :param max_quality_drop: Maximum allowed drop below the best pass rate.
    :returns: ``(model_id, rationale)`` or ``None`` when no model is comparable.
    """
    comparable = [s for model, s in stats.items() if s.is_comparable and model in candidates]
    if not comparable:
        return None

    best_rate = max(s.pass_rate for s in comparable)
    threshold = best_rate - max_quality_drop

    # candidates is cheapest-first; pick first one that meets the bar.
    eligible_set = {s.model for s in comparable if s.pass_rate >= threshold}
    for model in candidates:
        if model in eligible_set:
            rationale = (
                f"Learned router: {model!r} pass rate "
                f"{stats[model].pass_rate:.1%} >= threshold "
                f"{threshold:.1%} (best {best_rate:.1%} - {max_quality_drop:.2f}); "
                f"{stats[model].total_count} labelled examples."
            )
            return model, rationale

    return None


class LearnedRoutingClient:
    """A routing client that uses labelled outcomes to select models.

    Wraps a *judge* (the existing :class:`~omnigent.server.smart_routing.LLMRoutingClient`)
    as the fallback.  The learned choice runs BEFORE the judge and replaces it
    when a comparable candidate exists.  When the learned router cannot decide —
    or times out or raises — the judge runs instead.  If the judge also fails,
    the caller falls back to the harness model (the existing fail-open behaviour).

    :param judge: The existing judge routing client.
    :param conversation_store: Store that provides labelled outcome data.
    :param provider_monitor: Live health and deny-list source; ``None`` disables
        provider filtering (deny list unreachable when fallback is off).
    :param provider_model_map: ``{model_id: provider_name}`` built from the
        provider catalog at startup.  Used to resolve a model's provider without
        relying on the failover chains (which never contain denied providers).
    :param max_quality_drop: Quality drop threshold (default 0.02).
    :param timeout: Per-call timeout in seconds (default 2.0, well under the
        judge's own 9s budget — the learned path adds no live model call).
    """

    def __init__(
        self,
        judge: RoutingClient,
        *,
        conversation_store: ConversationStore,
        provider_monitor: ProviderMonitor | None = None,
        provider_model_map: dict[str, str] | None = None,
        max_quality_drop: float = DEFAULT_MAX_QUALITY_DROP,
        timeout: float = 2.0,
    ) -> None:
        self._judge = judge
        self._conversation_store = conversation_store
        self._provider_monitor = provider_monitor
        self._provider_model_map: dict[str, str] = provider_model_map or {}
        self._max_quality_drop = max_quality_drop
        self._timeout = timeout
        self.last_error: str | None = None
        self._unsupported_harness_reason: str | None = None

    @property
    def permanently_unavailable(self) -> bool:
        """Delegate permanent-unavailability to the judge."""
        return bool(getattr(self._judge, "permanently_unavailable", False))

    def _get_model_provider(self, model: str) -> str | None:
        """Resolve provider name for *model* from the startup catalog map.

        Uses the catalog map (not the failover chains) because parse_fallback
        rejects chains that contain denied providers, so denied models are never
        in a chain and would be invisible to chain-based lookups.
        """
        return self._provider_model_map.get(model)

    def _is_model_available(self, model: str) -> bool:
        """Return False if the model's provider is denied or its circuit is open.

        When provider_monitor is None (fallback disabled) no deny list is
        available and all models are treated as available.
        """
        if self._provider_monitor is None:
            return True
        provider = self._get_model_provider(model)
        if provider is None:
            return True  # not in catalog — allow; unknown models are not filtered
        if provider in self._provider_monitor.settings.deny_providers:
            return False
        from omnigent.db.db_models import current_workspace_id

        return not self._provider_monitor.registry.any_unavailable(
            provider, model, current_workspace_id()
        )

    def _filter_available(self, models: list[str]) -> list[str]:
        """Remove models whose provider is denied or whose circuit is open."""
        return [m for m in models if self._is_model_available(m)]

    async def route(
        self,
        message: str,
        available_models: dict[str, list[str]],
    ) -> RoutingResult | None:
        """Pick the best model using learned outcomes, falling back to the judge.

        :param message: The user's first message text.
        :param available_models: Harness id → model ids, cheapest first.
        :returns: A :class:`RoutingResult` or ``None``.
        """
        self.last_error = None
        self._unsupported_harness_reason = None
        try:
            learned = await asyncio.wait_for(
                self._learned_route(available_models),
                timeout=self._timeout,
            )
        except (TimeoutError, Exception):  # noqa: BLE001
            _logger.warning("learned router: failed or timed out, falling back to judge")
            learned = None

        if learned is not None:
            return learned

        # Latch and clear the skip reason before calling the judge so it is
        # always visible even when the judge succeeds and clears last_error.
        harness_skip_reason = self._unsupported_harness_reason
        self._unsupported_harness_reason = None
        if harness_skip_reason:
            self.last_error = harness_skip_reason

        # Fall back to judge.
        try:
            result = await self._judge.route(message, available_models)
            if result is None:
                from omnigent.server.smart_routing import routing_last_error

                judge_error = routing_last_error(self._judge)
                if harness_skip_reason:
                    self.last_error = f"{harness_skip_reason}; judge: {judge_error}"
                else:
                    self.last_error = judge_error
                return None
            if harness_skip_reason:
                # Persist the skip reason in the rationale so it reaches the
                # routing-decision record even when the judge succeeds.
                result = dataclasses.replace(
                    result,
                    rationale=f"{result.rationale} (learned skip: {harness_skip_reason})",
                )
            return result
        except Exception:
            _logger.warning("learned router: judge also failed", exc_info=True)
            if harness_skip_reason:
                self.last_error = f"{harness_skip_reason}; judge also failed"
            else:
                self.last_error = "learned router and judge both failed"
            return None

    async def _learned_route(
        self,
        available_models: dict[str, list[str]],
    ) -> RoutingResult | None:
        """Attempt learned selection; return None to fall back to judge."""
        from omnigent.models.model_override import harness_supports_model_override
        from omnigent.server.smart_routing import RoutingResult

        # FR-3: for multi-harness calls, the judge selects the harness first;
        # the learned path only acts within a single already-chosen harness.
        if len(available_models) > 1:
            return None

        result: RoutingResult | None = None
        for harness, models in available_models.items():
            if not harness_supports_model_override(harness):
                self._unsupported_harness_reason = (
                    f"harness {harness!r} does not support model override"
                )
                continue
            candidates = self._filter_available(models)
            if not candidates:
                continue
            outcomes = await asyncio.to_thread(
                self._conversation_store.get_labelled_routing_outcomes, harness
            )
            stats = _build_stats(outcomes)
            selection = select_cheapest_comparable(
                candidates, stats, max_quality_drop=self._max_quality_drop
            )
            if selection is not None:
                model, rationale = selection
                result = RoutingResult(
                    model=model,
                    rationale=rationale,
                    harness=harness,
                    raw_model=None,
                    source=LEARNED_ROUTER_SOURCE,
                )
                break

        return result
