# Quota pre-check — design note
Version: 0.6 · Date: 2026-12-15 · Companion to `04-requirements.md` v0.6 · Base 18536cac
Purpose: remove guesswork for the implementer. Every step names the existing code it extends. Nothing here adds a router, a service or a proxy.

## D-1 How the shared health reaches the executor (resolves Q-3)

Problem: the server registry (`ProviderMonitor.registry`) knows failures from all sessions; each executor's `TurnFallback` has its own registry and a plan fixed at launch. The plan bindings (commands, credentials, `FALLBACK_n_*` env) exist only in the harness process, and the server often cannot resolve a session's provider (`_resolve_session_provider_entry()` needs `executor.auth: {type: provider}`).

Decision: **ship data, not a decision.** The server attaches a health snapshot to each turn; the executor seeds its registry; the unchanged `TurnFallback.run()` skip loop (`provider_fallback.py` 87–94) makes the choice.

Path (same path `model_override` already takes):
1. Server, `orchestration.py` where `runner_body` is finished (~9226–9250, next to `runner_body["model_override"]`): if `get_caps().provider_monitor` is set, `settings.mode == "enforce"` and `settings.precheck.enabled`, set `runner_body["provider_health"] = monitor.snapshot(tenant, time.time())`. Tenant = session owner, resolved as in `_observe_provider_result()` (`get_session_owner(..., owner_only=True) or RESERVED_USER_LOCAL`). The field is always present (possibly `[]`) while the pre-check is on.
2. `ProviderMonitor.snapshot(tenant, now)` (new method): rows for `targets(tenant)` whose effective health is `open` and `open_until > now`: `{provider, model, quota_pool|null, reason, open_for_s: open_until - now}`. Relative seconds only — never epoch or monotonic values across processes.
3. Runner `runner/app.py` ~6787–6794: copy `msg_body["provider_health"]` into `harness_body` when it is a list (the body is built field by field; it must be threaded explicitly, like `model_override`).
4. `server/schemas.py` `CreateResponseRequest` (1174): add `provider_health: list[dict[str, Any]] | None = None`. `MessageEvent.to_create_request()` (`runtime/harnesses/_scaffold.py` 309–327) already forwards extras.
5. `runtime/harnesses/_executor_adapter.py` `run_turn()` (~288–297): `extra["provider_health"] = request.provider_health` when not None.
6. `AcpExecutor` (`acp_executor.py` 1956, `self._fallback.run(attempt)`) and the SDK executor (`openai_agents_sdk_executor.py` 1827–1861, `fallback.run(attempt)`): immediately before `run()`, call `sync(config.extra.get("provider_health"))` on that `TurnFallback`.
7. `TurnFallback.sync(rows)` (new): ignore when `rows is None` (old server). For each plan target (origin + alternatives) build the `Target("session", provider, provider, model, quota_pool)` used in `run()`; if a row matches (same provider and model, or same provider and quota_pool), call `registry.seed(target, reason, time.monotonic() + open_for_s)`; if no row matches and the local row is `open`, call `registry.reset(target)` (server is authoritative — this is what makes the Usage reset reach executors, D-4).
8. `AvailabilityRegistry.seed(target, reason, open_until)` (new, `model_availability.py`): set the row (pool key for credit/usage_limit, as `failure()` does) to `state="open", reason, open_until`; does not increment `failures` and does not touch `_seen`.

Why not `registry.failure(..., retry_after=open_for_s)`: `failure()` adds the full cooldown (`max(delay, retry_after)`) and bumps the rate-limit exponent, so seeding would extend breakers on every turn.

Race accepted (R-7): a failure in turn N is recorded on the server when the relay sees the decision item; if turn N+1 is dispatched before that, the executor's own registry still has it (local rows are reset only for targets the snapshot omits **and** whose local `last_failure` is older than 5 s). Worst case: one extra request that fails and switches.

## D-2 Reason and flag on a pre-check switch (FR-006, FR-018)

In `run()`, when a target is skipped (the `continue` at 94), set `reason_label = health.reason or "cooldown"` and `skipped = True`. `decision()` gets `skipped_before_request: bool | None`. Add the same optional field to the routing-decision entity in `entities/conversation.py` (857–875, `exclude_if None`), to `helpers.py` 9525 key copy list, and to the web type used by `StatusBlocks.tsx`.

## D-3 Server records executor failures (FR-002, FR-019)

In the relay branch that persists `routing_decision` items (`orchestration.py` ~11670–11700), after `_routing_decision_item_from_sse()`: if `router_source == "fallback"` and `reason in {"credit","usage_limit","rate_limit"}`, split `from_target` at the first `/` (provider names cannot contain `/`: `Name` pattern `fallback.py` 8), build the owner-tenant `Target` (with `quota_pool` from config), and call `monitor.registry.failure(target, decision_id, reason, time.time())`. Decisions with reason `cooldown` or with `skipped_before_request` true are not failures and are not recorded.

FR-019: at the exhaustion branch (`provider_fallback.py` 178–185), before yielding the terminal error, yield `decision(last_failed_entry, None, last_reason, False)` with `would_switch_to` omitted, plus set `retry_after` on the terminal `ExecutorError` to `max(0, earliest_open_until_monotonic - time.monotonic())` over the plan targets.

## D-4 Usage reset reaches executors (FR-017)

Existing `POST /model-availability/reset` clears the server row (`usage.py` 286–296). Because the snapshot omits the target afterwards, D-1 step 7 resets the executor row at its next turn. Update `docs/design/provider-failover.md` line 35 accordingly.

## D-5 Codex "low" signal (FR-007)

1. `codex_executor.py` 4821–4827: stop dropping `account/rateLimits/updated`; parse `params` defensively per A-3 (`rateLimits` or the snapshot at top level; `limitId`, `primary/secondary.usedPercent`, `resetsAt` epoch s). Unknown shape → ignore, debug log without payload.
2. Yield new `QuotaSignal(ExecutorEvent)` `{pool: limitId or "codex", used_percent: max of windows, resets_at: epoch s of the window that crossed}` — numbers only. Keep it non-progress for the idle watchdog (as today).
3. `_executor_adapter.py`: emit SSE `{"type": "provider.quota", ...}`; relay handles it exclusively (no transcript item) and calls `monitor.registry.mark_low(Target(owner, "codex", "codex", "", quota_pool=pool), low_until=resets_at)` when `used_percent >= precheck.low_used_percent`, or `clear_low` when below.
4. `Health` gets `low_until: float | None = None` (epoch s on the server). Not a breaker state; `run()` ignores it.
5. Warning "quota low, no eligible fallback" logged once per (pool, resets_at).
Pre-build gate: verify A-3 against the installed Codex app-server (e.g. its generated JSON schema or a captured notification on the test instance). If `usedPercent` is absent, stop FR-007 and report; the rest proceeds.

## D-6 Routing filter (FR-010)

`eligible_models(monitor, tenant, candidates: dict[worker, list[_RunnerModel]], now) -> same shape` in `model_availability.py`. A model is filtered when any shared row with the same model id is `open` with `open_until > now`, or has `low_until > now`, or (worker `codex`) the `codex` pool row is open/low. If filtering empties every worker, return the input unchanged. Call it in `route_session_harness()` and the per-turn judge path in `smart_routing.py` right after the catalog is loaded. The learned router (model-routing FR-7) calls the same function when it lands; this ticket does not touch that branch.

## D-7 Model must fit the harness (FR-013, FR-014)

- PATCH (`routes_core.py` ~4887–4909): before the `to_thread(_validate_session_model_selection, ...)` call, for non-ACP harnesses fetch `_fetch_runner_catalog(session_id, runner_client)`; pass `catalog_models: set[str] | None` into `_validate_session_model_selection()` (`orchestration.py` 15885), which today returns early for non-ACP (15902–15908). New branch: if `catalog_models` is a non-empty set and the model is not in it → `OmnigentError(..., code=ErrorCode.INVALID_INPUT)` naming the harness. Worker key = the session harness as used by Smart Routing (`_AUTO_ROUTING_HARNESSES` = claude-sdk, codex, pi).
- Create (`_session_create_validation.py` 340–349): same check against the cached probe listing for the harness (`model_catalog.py` ~1478); empty listing = unavailable.
- Unavailable catalog (no runner yet, HTTP error, the existing 5 s timeout, empty listing) → accept as today + one warning with session id and harness (FR-014).
- Smart Routing already picks only catalog models and guards Claude panes via `_routed_turn_model_spelling()` (8450) — no change.

## D-8 `session.failed` quota block (FR-011)

`record_session_failed(..., quota: dict | None = None)` adds `data["quota"] = {"reason", "target", "retry_after_at"}` when given. Caller `helpers.py` ~5501: classify the `ErrorDetail` with `classify_failure(message, status, code)`; when the reason is credit/usage_limit/rate_limit, build the block: `target` from the FR-019 decision of this turn if present, else the resolved session provider/model, else `null`; `retry_after_at` = ISO-8601 UTC from `detail.retry_after` (the relay already reads it, `orchestration.py` ~10978–10980) else the earliest unexpired shared `open_until` for that target, else `null`. `reason.code` unchanged.

## D-9 Turn-only failover for harnesses without `TurnFallback` (FR-021)

Where: server turn path in `orchestration.py`, after Smart Routing has set `effective_runner_override` (~9225) and before `runner_body["model_override"]` is written (~9227).
Applies when: pre-check on, mode `enforce`, the session harness has no executor plan — harness not `acp`, not an ACP CLI slug (`ACP_CLI_HARNESSES`, `acp_cli_harnesses.py` 92), and not the OpenAI Agents SDK harness — **and** `harness_supports_model_override(harness)` is true (`models/model_override.py` 303–322). Per-turn honouring of `model_override` is the same mechanism Smart Routing's per-turn route relies on (runner `app.py` 6787–6794, `_executor_adapter.py` 297); A-9 requires a test per harness (pi, claude-sdk, codex) that the turn actually ran on the overridden model.
Steps:
1. `M` = `effective_runner_override or conv.model_override or conv.reported_model`. If none → do nothing.
2. Rows = shared rows (owner tenant) with `model == M`, effective state `open`, `open_until > now`. Exactly one provider must match; zero → nothing; several → nothing + debug log.
3. `chain_id, entries = candidates(settings, row.provider, M)` — the existing function, same distinct-provider rule as executor plans.
4. Catalog = `_fetch_runner_catalog(session_id, runner_client)` (cached, 5 s timeout). First entry whose model is listed for the session's worker and whose shared health is not open/unexpired → `effective_runner_override = entry.model` for this turn, translated with `_routed_turn_model_spelling()`; if it returns `None`, try the next entry.
5. Do **not** call `update_conversation(model_override=...)`. Emit `_emit_server_routing_decision(...)` with `router_source="fallback"`, `applied=True`, `reason=row.reason`, `from_target`, `would_switch_to`, `skipped_before_request=True`.
6. No eligible entry → send as today (the request fails fast, FR-011).
Catalog unavailable → send as today, one warning.

## Files touched (complete list)
`omnigent/fallback.py`, `omnigent/server/model_availability.py`, `omnigent/inner/provider_fallback.py`, `omnigent/inner/acp_executor.py`, `omnigent/inner/openai_agents_sdk_executor.py`, `omnigent/inner/executor.py` (`QuotaSignal`), `omnigent/inner/codex_executor.py`, `omnigent/runtime/harnesses/_executor_adapter.py`, `omnigent/runner/app.py`, `omnigent/server/schemas.py`, `omnigent/entities/conversation.py`, `omnigent/server/routes/_sessions/orchestration.py`, `omnigent/server/routes/_sessions/helpers.py`, `omnigent/server/smart_routing.py`, `omnigent/server/session_outbox.py`, `omnigent/server/routes/usage.py`, `omnigent/server/routes/sessions/routes_core.py`, `omnigent/server/routes/_session_create_validation.py`, `web/src/pages/UsagePage.tsx`, `web/src/lib/usageApi.ts`, `web/src/components/blocks/StatusBlocks.tsx` (+ its routing-decision type), `docs/design/provider-failover.md`, tests next to each.

## Implementation order (each step green before the next)
1. A-3 check (Codex payload) — record the real shape in the PR description.
2. Config: `precheck`, `Entry.quota_pool` (FR-015/016) + tests.
3. Registry: `seed`, `snapshot`, `low_until`, `mark_low`, `eligible_models` (D-1, D-5, D-6) + unit tests.
4. Executor: `sync`, reason/flag on skip, exhaustion decision + `retry_after` (D-1, D-2, D-3) + tests.
5. Threading server → runner → harness → executor (D-1 steps 1–6) + integration test with a fake runner.
6. Server: record decisions (D-3), turn-only failover (D-9), routing filter + no-pin (D-6, FR-020).
7. Fail-fast payload (D-8); model/harness validation (D-7) incl. MCP create.
8. Codex low signal (D-5) — only if step 1 passed.
9. UI (FR-017/018) + Playwright at 390×844 and 1440×900.
10. Docs (`provider-failover.md`), full suite, live acceptance (AC-026) on the test instance.
