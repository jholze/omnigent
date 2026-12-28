# Quota pre-check for provider failover – Requirements Spec
Version: 0.7 · Date: 2026-12-15 · Status: reviewed, MCP note and rollout request recorded, ready for implementation · Owner: Jens Holze · Author: Spec (Grok Bot)
Repo: jholze/omnigent (fork), verified against commit 18536cac (origin/main, 15.12.2026). Design: `05-design.md`. Reviews: `06-review-loop-1.md` … `06-review-loop-5.md`, verdict `06-review.md`. Draft v0.1 kept as `04-requirements-v0.1.md`.

## 1. Context & problem

Omnigent chooses models by task complexity: Smart Routing (`omnigent/server/smart_routing.py`) and the learned model routing being built on `feat/model-routing` (`specs/model-routing/00-intake.md` v0.3). Neither looks at quota or credit.

Fork PR #231 added provider failover. It switches to the next entry of a configured chain only **after** a provider answered with a credit, usage-limit or rate-limit failure, and only inside sessions whose harness runs `TurnFallback` (ACP harnesses and the OpenAI Agents SDK harness). It is opt-in (`fallback.enabled: false`) and prod 6767 has no `fallback:` block [A-1].

Jens, 15.12.2026: when credits run out a session fails and a dependent process can hang for a whole day. Make the existing quota handling smarter: if the model we would use has no quota left, or far too little, switch automatically to a fallback model — by extending what Omnigent already has (22:04: "bestehende Funktionalitäten nutzen und ergänzen, anstatt alles neu zu bauen").

### 1.1 What exists today (verified in code at 18536cac)

| Area | File / symbol | What it does | What it does not do |
|---|---|---|---|
| Config | `omnigent/fallback.py` – `Fallback`, `Chain`, `Entry`, `Cooldown`, `parse_fallback()` (11–97) | Validates `fallback:` (`enabled`, `mode`, `max_switches_per_turn`, `deny_providers`, `chains`, `cooldown.*`). `extra="forbid", strict=True`. A chain entry that is also denied makes `parse_fallback()` raise (87–88). | `budgets`, `provider_allowlist`, `purposes`, `strict`, non-`subagents` `cross_harness` only logged as unsupported; a non-empty `provider_allowlist` disables switching. No `quota_pool` field on `Entry`. |
| Plan at launch | `configure_acp_fallback()`, `candidates()`, `TurnPlan`, `AcpPlan` (107–197); called from `runtime/workflow.py` 2032–2034, 2241–2243 (ACP) and 2370–2399 (SDK, `HARNESS_OPENAI_AGENTS_FALLBACK`); consumed in `inner/openai_agents_sdk_harness.py` 285–312 and `inner/acp_executor.py` 1903–1956 | Per-session plan of later **distinct providers** of the one chain the primary belongs to; only bindings the harness can run. Only in `mode: enforce` (130–131). | Fixed at launch. No plan for pi, claude-sdk, codex, qwen, native harnesses. |
| Turn replay | `inner/provider_fallback.py` – `TurnFallback.run()` (60–189), `decision()` (36–57) | Tries origin then alternatives; skips a target whose health is not `closed` unless it is the **last index** (87–94); one same-target retry for transport/rate-limit, sleep budget 60 s; credit/usage_limit advance immediately; on exhaustion yields a non-retryable "No available provider in the configured chain" error (178–185); emits `routing_decision` (`router_source: fallback`, reason `cooldown` for a skipped target). | Own in-memory `AvailabilityRegistry` per executor (31, monotonic clock); nothing learned by other sessions; last failed target of an exhausted turn appears in no decision. |
| Classification & health | `server/model_availability.py` – `classify_failure()`, `Target`, `Health`, `AvailabilityRegistry`, `SwitchPreview`, `ProviderMonitor` | 402/"insufficient balance" → `credit`; quota texts → `usage_limit`; 429/capacity → `rate_limit`; 401/403 → `auth`. Breaker: usage_limit 18000 s, credit `min(86400, 900)` = 900 s, rate-limit exponential. `_pool()` keys credit/usage_limit by `quota_pool` **within one provider/connection** (98–99). | `quota_pool` never populated. `None` for `modelNotFound`. No "low" notion. |
| Server monitor | `cli.py` 5301–5332 (only when `fallback.enabled`); `orchestration.py` `_observe_provider_result()` 10956–11014 | One registry per server process (wall clock `time.time()`), fed from terminal events; observe mode emits a preview. | Never influences a turn. Attributes only when the agent declares `executor.auth: {type: provider}` (`_resolve_session_provider_entry()` 2006–2025); relayed fallback decisions (persisted at 11670–11700) are not fed to it. In memory only. |
| Health UI/API | `routes/usage.py` 273–296; `web/src/pages/UsagePage.tsx` 195–240; `web/src/lib/usageApi.ts`; `web/src/components/blocks/StatusBlocks.tsx` ~1077 | Provider health cards with state, reason, `open_until`/last_* as local time, reset button; routing cards "Provider switched"/"Fallback preview". | No "low", no pool; reset does not reach executor registries (`docs/design/provider-failover.md` 35). |
| Complexity routing | `smart_routing.py` `route_session_harness()` 2148, catalog `_fetch_runner_catalog()`/`_load_runner_catalog()` 350–420 (cached, 5 s timeout); applied in `orchestration.py` ~8963–9010 (auto harness) and ~9200–9227 (per turn, persisted as `model_override`) | Picks harness/model from the live catalog. | Ignores health and quota; a pick is pinned on the session. |
| Per-turn model | `runner_body["model_override"]` (`orchestration.py` ~9227) → runner `app.py` 6787–6794 → `CreateResponseRequest.model_override` → `ExecutorConfig.model` (`_executor_adapter.py` 297) | Existing path that lets a turn run on another model of the same harness. | – |
| Lifecycle webhooks | `server/session_outbox.py` `record_session_failed()` 539–563, called from `helpers.py` ~5501 on the status edge to `failed` | Durable `session.failed` with `reason: {code}`, deduped per failed episode. | No quota reason, target or retry time. |
| Model validation | `models/model_override.py` `validate_model_override()` (shape); `orchestration.py` `_validate_session_model_selection()` 15885–15937 (PATCH, via `routes_core.py` 4887–4909); `routes/_session_create_validation.py` 340–349 `validate_acp_model()` (create) | Shape check everywhere; harness/model check **for ACP only**. | Non-ACP harnesses return early (15902–15908): this is how `claude-opus-5-5` was stored on a Codex session on 15.12.2026 and failed with `modelNotFound`. |

### 1.2 Is remaining quota or credit readable before a request?

**No remaining-credit (balance) signal is read anywhere** (`docs/design/provider-failover.md` 23: "Price and account balances are not queried"). Signals:
1. **Availability registry after a prior quota failure** — the only signal consumed today.
2. **Codex `account/rateLimits/updated`** — received and dropped (`inner/codex_executor.py` 4821–4827). Shape not modelled; a third-party client maps it as `{limitId, planType, primary/secondary: {usedPercent, resetsAt, windowDurationMins}}` [A-3].
3. `x-ratelimit-*` headers (`model_signer_service.py` 231) are per-minute rate limits, not quota — out of scope (NG-8).
4. Claude Code statusLine (`harnesses/claude_native/status.py`) is read for `context_window` and `cost` only [Q-4].

### 1.3 Related specs
- Learned model routing `specs/model-routing/00-intake.md` v0.3, FR-7: the learned router shall not select a denied provider or one failover marked unavailable. This spec provides that signal (`eligible_models()`, FR-010) and does not edit that ticket.
- Paused quota-balancing requirements v0.3: not found in the fork, `/workspace` or the bot store [Q-1]; vocabulary of PR #231 is used.

### 1.4 What this delivers and what it cannot [NEW v0.5 2026-12-15: limits in one place]

| Situation | Behaviour after this ticket |
|---|---|
| Session on ACP / OpenAI Agents SDK harness, chain configured, primary known exhausted (any session) | Next turn starts directly on the next eligible chain entry; no request to the exhausted target (FR-004–FR-006). |
| Session on pi / claude-sdk / codex whose live catalog can run the next chain entry | Next turn runs on that entry as a turn-only model override; nothing stored (FR-021). |
| Native session that would need a **different provider** (e.g. Codex on the ChatGPT subscription, Claude Code subscription) | Cannot switch without relaunch (provider pinned at launch: `harnesses/codex_native/app_server.py` 4482–4740, 4899). Fails fast with reason and retry time; bots are told (FR-011). New/auto turns avoid it (FR-010). |
| "Far too little" on Codex | Detected from the rate-limit windows (≥ 95 % used) and avoided by routing (FR-007, FR-010). A running Codex session is not switched. |
| "Far too little" on credit-only providers (DeepSeek, Qwen) | **Not detectable before the first 402**; no balance API is polled (NG-2). After the first 402 every session skips the provider for 15 min, then one probe. |
| Nothing left anywhere | One bounded request at most, then terminal failure within 60 s, `session.failed` with `quota.retry_after_at` (FR-009, FR-011). |
| Server restart | Health is lost (memory only); first turn may hit the exhausted target once, then switches (R-2). |

## 2. Goals & success metrics

| ID | Goal | Metric / target |
|---|---|---|
| G-1 | A turn does not start on a target Omnigent already knows has no quota; it starts on the next eligible chain target. | 0 provider requests to a target that is `open` (credit/usage_limit) with `open_until` in the future when an eligible alternative exists (AC-001, AC-004, AC-028). |
| G-2 | No session or dependent process waits for hours on exhausted quota. | Session reaches `failed` within 60 s after the turn's last classified provider error; bots get `session.failed` with `quota.reason` and `quota.retry_after_at` (AC-011, AC-012). [CHANGED v0.2: cited AC-010 (Smart Routing) by mistake] |
| G-3 | Complexity routing only picks among targets that have quota, and returns to the preferred model after recovery. | 0 routing picks of an open/low model when an alternative exists; no pin of a quota-filtered pick (AC-010, AC-027). [CHANGED v0.2/v0.5: cited AC-008; no-pin added] |
| G-4 | Fallback follows Jens' cost rule: cheap provider with credit (currently Qwen), not Claude; DeepSeek again after top-up. | AC-005, AC-006, AC-027. |
| G-5 | A model the session harness cannot run is rejected when it is set, not stored. | 0 stored `model_override` values absent from an available harness catalog (AC-014, AC-020). |

## 3. Non-goals
- NG-1 No second router, routing service, gateway or proxy. The server adds health data; choices stay in `candidates()` + `TurnFallback.run()` and Smart Routing.
- NG-2 No polling of provider balance or billing APIs [Q-2 resolved: no].
- NG-3 No paused quota-balancing features (`budgets`, `purposes`, `provider_allowlist`, `strict`), no WAIT/ASK scheduler, no durable breaker across restarts.
- NG-4 No harness change inside a running session; `cross_harness` stays `subagents`.
- NG-5 No change to the model-routing ticket, the `feat/model-routing` worktree, the `equent-lead` role YAML, or any EQUent session.
- NG-6 No prod 6767 deploy and no change to the prod `config.yaml` in this ticket's implementation (C-5).
- NG-7 No automatic resume when quota recovers [Q-6].
- NG-8 [NEW v0.2] No use of `x-ratelimit-*` headers as a quota signal.
- NG-9 [NEW v0.5] No provider switch that needs a relaunch of a native session.

## 4. Roles
| Role | Interest |
|---|---|
| Jens (owner) | Sessions keep working on cheap models; nothing hangs silently. |
| Project bots (manager-webhook receivers, e.g. Spec) | Clear `session.failed` with quota reason and retry time. |
| Session agent (lead, coder, reviewer) | Turn runs on a target that has quota. |
| Operator | Configures chains, sees health/low/reset times in Usage. |

## 5. Scope
One complete delivery; every Must ships together (no v1/v2). Impossible parts are stated in §1.4, not deferred silently.

## 6. Glossary
- **target**: provider + connection + model (`Target`). **pool**: models of one provider/connection sharing `quota_pool`.
- **open**: breaker state with `open_until`; **expired** when `open_until` ≤ now. **low**: separate `low_until` timestamp on a health row, never a breaker state; read only by routing and UI.
- **snapshot**: list of unexpired open rows sent with a turn, durations relative (`open_for_s`).
- **plan**: the executor `TurnPlan`/`AcpPlan` built at launch.
- Times: server rows epoch seconds; cross-process values relative seconds; payloads ISO-8601 UTC; UI Europe/Berlin.

## 7. Functional requirements
Status: **exists** = reference only; **adapt** = existing code changed as named; **new** = new code inside the named existing module. Design details per requirement in `05-design.md` (D-n).

### A1 Shared health

| ID | Requirement (EARS) | Prio | Status | Notes |
|---|---|---|---|---|
| FR-001 | While `fallback.enabled` and `fallback.precheck.enabled` are true, the server shall use its single `ProviderMonitor.registry` as the shared health source for the pre-check of every session in that server process. | Must | adapt (`model_availability.py`, `cli.py` 5301–5332) | No second registry. |
| FR-002 | When the relay receives a `routing_decision` item with `router_source: "fallback"` and `reason` ∈ {`credit`, `usage_limit`, `rate_limit`} and `skipped_before_request` not true, the server shall record a failure for `from_target` in the shared registry under the session owner's tenant, with `decision_id` as the attempt key. | Must | adapt (`orchestration.py` relay 11670–11700) | D-3. `cooldown` and skip decisions are not failures. [CHANGED v0.2: rule made explicit; v0.4: source = relayed decisions] |
| FR-003 | Where a chain entry declares `quota_pool`, the registries shall key `credit` and `usage_limit` health of that provider/connection by the pool, so all its models in the pool are treated together. | Must | adapt (`Entry`, `ProviderMonitor.targets()`, `TurnFallback.run()` pass `quota_pool` into `Target`) | Pool scope is one provider/connection (`_pool()` blanks only `model`). [CHANGED v0.2] |
| FR-019 | When `TurnFallback.run()` ends with no available provider, the executor shall emit one `routing_decision` with `applied: false`, `reason` = the last classified reason, `from_target` = the last failed target and no `would_switch_to`, before the terminal error. | Must | adapt (`provider_fallback.py` 178–185) | D-3. [NEW v0.3] |

### A2 Pre-check before the turn

| ID | Requirement (EARS) | Prio | Status | Notes |
|---|---|---|---|---|
| FR-004 | While the pre-check is on and `fallback.mode` is `enforce`, when the server forwards a turn to the runner, it shall add `provider_health` to the runner body: every shared-registry row of the owner's tenant that is `open` with `open_until` in the future, as `{provider, model, quota_pool, reason, open_for_s}`, and an empty list when there is none. | Must | new (`orchestration.py` ~9226; `ProviderMonitor.snapshot()`) | D-1. No provider request. [CHANGED v0.4: server ships health, does not choose] |
| FR-005 | When an executor with a fallback plan starts a turn whose request carries `provider_health`, it shall set each listed plan target to `open` with the given reason until now + `open_for_s`, and reset each plan target that is not listed and whose local failure is older than 5 s, before `TurnFallback.run()` selects. | Must | adapt (runner `app.py` 6787–6794, `CreateResponseRequest`, `_executor_adapter.py` 297, `TurnFallback.sync()`, `AvailabilityRegistry.seed()`) | D-1. The existing `run()` skip loop then chooses; no new ordering. [CHANGED v0.4] |
| FR-006 | When `run()` skips a target because its health is not `closed`, the next applied `routing_decision` shall carry that target's health reason (not `cooldown`) and `skipped_before_request: true`; the switch counts against `max_switches_per_turn` as today. | Must | adapt (`provider_fallback.py` 87–105, `entities/conversation.py` 857–875) | D-2. Never writes `model_override`. [CHANGED v0.4] |
| FR-007 | When the Codex harness executor receives `account/rateLimits/updated` whose `limitId` is `codex` or absent, the system shall set `low_until` = the window's `resetsAt` on the shared `codex` pool row if any window's `usedPercent` ≥ `fallback.precheck.low_used_percent`, and clear it otherwise. | Must | new (`codex_executor.py` 4821–4827, `QuotaSignal`, SSE `provider.quota`, `mark_low`) | D-5. Gate: A-3. Does not switch a running Codex session (Q-5). [CHANGED v0.2: header signal removed; v0.4: path defined] |
| FR-008 | While `fallback.mode` is `observe`, the server shall send no `provider_health`, change no target, and, when it can resolve the session primary and that primary is open, emit a preview `routing_decision` with `applied: false` and `skipped_before_request: true`. | Must | adapt (`SwitchPreview.verdict()`) | No executor plan exists in observe mode (`fallback.py` 130–131). [CHANGED v0.3] |
| FR-009 | If every plan target is open, then the executor shall keep the existing rule: exactly one request, to the last eligible plan entry in chain order, or to the first target whose `open_until` has passed (probe). | Must | exists (`provider_fallback.py` 87–94, `reserve_probe()`) | If that request fails with a quota reason, FR-011 applies and no further request is sent. Credit probe after 900 s. [CHANGED v0.2: earliest open_until rule did not exist] |
| FR-021 | While the pre-check is on and mode is `enforce`, when a turn is forwarded for a session whose harness has no fallback plan and supports model override, and the turn's model matches exactly one provider's open, unexpired shared row, the server shall run this turn on the first later `candidates()` entry that the session's live catalog lists and that is not open, as a turn-only `model_override` without persisting it, and emit an applied `routing_decision` with `skipped_before_request: true`. | Must | adapt (`orchestration.py` ~9200–9227, `candidates()`, `_fetch_runner_catalog()`, `_routed_turn_model_spelling()`) | D-9. No eligible entry or no catalog → as today (fail-fast). [NEW v0.5] |

### A3 Complexity routing respects quota

| ID | Requirement (EARS) | Prio | Status | Notes |
|---|---|---|---|---|
| FR-010 | When Smart Routing builds its candidate models (`route_session_harness()` and the per-turn judge), it shall drop every model for which `eligible_models()` reports an open unexpired or low row, unless that leaves no candidate, in which case the unfiltered list is used. | Must | adapt (`smart_routing.py`; new `eligible_models()` in `model_availability.py`) | D-6. The learned router's FR-7 uses the same function when it merges; this ticket does not touch that branch. |
| FR-020 | If the FR-010 filter removed at least one candidate, then the server shall apply the routed model to this turn only and shall not persist it as `model_override`. | Must | adapt (`orchestration.py` ~9209–9216 and auto path ~9000) | Auto-harness: the harness is still persisted (fixed); only the model is turn-only. [NEW v0.5] |

### A4 No silent hang when nothing is left

| ID | Requirement (EARS) | Prio | Status | Notes |
|---|---|---|---|---|
| FR-011 | If a session enters `failed` with an error that `classify_failure()` maps to `credit`, `usage_limit` or `rate_limit`, then `record_session_failed()` shall add `quota: {reason, target, retry_after_at}` to the `session.failed` payload, leaving `reason.code` unchanged; `retry_after_at` is ISO-8601 UTC from the error's `retry_after`, else the earliest unexpired shared `open_until` of that target, else `null`. | Must | adapt (`session_outbox.py` 539, `helpers.py` ~5501; `provider_fallback.py` sets `retry_after` on exhaustion) | D-8. Native harnesses too. [CHANGED v0.2: `reason` collided with existing `reason.code`] |
| FR-012 | The system shall offer an executor only fallback targets its fixed harness can run: for ACP and SDK sessions through the existing launch-time binding checks; native sessions get no in-session provider fallback. | Must | exists (`configure_acp_fallback()` 137–155; `workflow.py` 2377–2391) | [CHANGED v0.3: native catalog check moved to FR-013/FR-021] |

### A5 Reject a model the harness cannot run

| ID | Requirement (EARS) | Prio | Status | Notes |
|---|---|---|---|---|
| FR-013 | When a caller sets `model_override` at create (`POST /v1/sessions`, incl. MCP `create_session`) or on an existing session (`PATCH /v1/sessions/{id}`) for a non-ACP harness and the harness catalog is available, the server shall reject a model the catalog does not list with HTTP 400 `invalid_input` naming the harness, and shall not store it. | Must | adapt (`_validate_session_model_selection()` 15885; `routes_core.py` 4887–4909; `_session_create_validation.py` 340–349) | D-7. ACP keeps its existing check. [CHANGED v0.3: create + MCP path; extends existing validator] |
| FR-014 | If the harness catalog is unavailable (no runner, HTTP error, the existing 5 s timeout, or an empty listing), then the server shall accept the value as today and log one warning with session id and harness. | Must | new | |

### A6 Configuration and visibility

| ID | Requirement (EARS) | Prio | Status | Notes |
|---|---|---|---|---|
| FR-015 | The system shall accept `fallback.precheck: {enabled: bool = true, low_used_percent: int 1–100 = 95}` and optional `quota_pool` on chain entries, validated by `parse_fallback()`, and reject other values at startup. | Must | adapt (`fallback.py`) | No new top-level key. [CHANGED v0.5: default stated] |
| FR-016 | While `fallback.enabled` is false or the block is absent, the system shall behave exactly as at 18536cac. | Must | exists | Prod 6767 today. |
| FR-017 | The Usage → Provider health view shall additionally show `quota_pool`, "low" with `low_until` as Europe/Berlin time, and list low-only rows; the existing reset shall clear open and low state and take effect in executors at their next turn. | Must | adapt (`usage.py`, `UsagePage.tsx`, `usageApi.ts`; D-4) | Mobile in the same ticket (NFR-006). [CHANGED v0.2/v0.3] |
| FR-018 | The routing decision card shall show "skipped before request · <reason>" when `skipped_before_request` is true, and "No provider left · <reason>" for an FR-019 decision. | Must | adapt (`StatusBlocks.tsx` ~1077 + type) | |

## 8. Acceptance criteria
Times are Europe/Berlin. "Test instance" = C-5. Unit/integration tests live next to the touched module under `tests/`.

**AC-001 (FR-001, FR-004, FR-005, FR-006)** [CHANGED v0.4 2026-12-15: mechanism is the health snapshot; reason now comes from the registry and the skip flag is added]
~~Given a test instance with fallback.enabled true, mode enforce, chain "economy" = [deepseek/deepseek-chat, qwen/qwen-plus] ⏎ And session S1 got HTTP 402 "Insufficient Balance" from deepseek at 22:00:00 ⏎ When session S2, launched with primary deepseek/deepseek-chat, starts a turn at 22:01:00 ⏎ Then no request is sent to deepseek for that turn ⏎ And the turn runs on qwen/qwen-plus ⏎ And S2's transcript contains one routing_decision with router_source "fallback", reason "credit", applied true, from_target "deepseek/deepseek-chat", would_switch_to "qwen/qwen-plus"~~
```gherkin
Given fallback.enabled true, mode enforce, precheck on, chain "economy" = [deepseek/deepseek-chat, qwen/qwen-plus]
  And session S1 (ACP or SDK harness) got HTTP 402 "Insufficient Balance" from deepseek at 22:00:00 and switched
When session S2, launched with primary deepseek/deepseek-chat, starts a turn at 22:01:00
Then no request is sent to deepseek for that turn
  And the turn runs on qwen/qwen-plus
  And S2's transcript has one routing_decision with router_source "fallback", reason "credit", applied true, skipped_before_request true, from_target "deepseek/deepseek-chat", would_switch_to "qwen/qwen-plus"
  And S2's stored model_override is unchanged
```
Evidence: integration test with fake runner + stub providers counting requests; repeated live in AC-026.

**AC-002 (FR-002)** [unchanged v0.1]
```gherkin
Given chain "economy" = [deepseek/deepseek-chat, qwen/qwen-plus, zai/glm-4.6]
  And inside one turn of S1 deepseek fails with 402 and qwen fails with "quota exceeded"
When the turn completes on zai/glm-4.6
Then the shared registry shows deepseek open with reason credit and qwen open with reason usage_limit
  And zai is closed
```
Evidence: relay unit test feeding the two decision items.

**AC-003 (FR-003)** [unchanged v0.1; scope clarified in FR-003: same provider only]
```gherkin
Given entries qwen/qwen-plus and qwen/qwen-max both declare quota_pool "qwen-account"
When qwen/qwen-plus fails with "quota exceeded"
Then the registry reports qwen/qwen-max as open with reason usage_limit until the same open_until
```
Evidence: registry unit test (server and executor registry).

**AC-004 (FR-004, FR-005)** [CHANGED v0.2 2026-12-15: zai cannot be both in a chain and in deny_providers (parse_fallback raises)]
~~Given deepseek is open with reason credit until 22:15:00 and qwen and zai are closed ⏎ And chain "economy" = [deepseek/deepseek-chat, zai/glm-4.6, qwen/qwen-plus] with deny_providers [zai] ⏎ When a turn starts at 22:05:00 for a session with primary deepseek/deepseek-chat ⏎ Then the turn runs on qwen/qwen-plus ⏎ And no request is sent to deepseek or zai~~
```gherkin
Given deepseek is open with reason credit until 22:15:00, zai is open with reason rate_limit until 22:06:00, qwen is closed
  And chain "economy" = [deepseek/deepseek-chat, zai/glm-4.6, qwen/qwen-plus]
When a turn starts at 22:05:00 for a session with primary deepseek/deepseek-chat
Then the turn runs on qwen/qwen-plus
  And no request is sent to deepseek or zai
```
Evidence: integration test, request counter per stub.

**AC-005 (FR-005, G-4, C-3)** [unchanged v0.1]
```gherkin
Given the acceptance config chain "economy" = [deepseek/deepseek-chat, qwen/qwen-plus] and no Claude entry
  And deepseek returns 402
When the next turn starts
Then the turn runs on qwen/qwen-plus
  And no Claude model is requested
```
Evidence: integration test; live in AC-026.

**AC-006 (FR-009, G-4)** [unchanged v0.1; depends on credit cooldown min(86400, 900) = 900 s]
```gherkin
Given deepseek opened with reason credit at 22:00:00 and cooldown.credit.probe_every_s is 900
  And DeepSeek has been topped up
When the first turn after 22:15:00 starts
Then that turn probes deepseek/deepseek-chat
  And on success deepseek is closed and later turns run on deepseek again
```
Evidence: integration test with injected clocks (server wall clock, executor monotonic).

**AC-007 (FR-007)** [CHANGED v0.4 2026-12-15: a running Codex session cannot switch provider; the low signal feeds routing and UI]
~~Given a Codex-harness session whose last account/rateLimits/updated reported a window at 97 percent used ⏎ And fallback.precheck.low_used_percent is 95 ⏎ And the Codex catalog of that session lists a model in another quota_pool that the chain names ⏎ When the next turn starts ⏎ Then the turn runs on that model and the routing decision reason is "usage_limit_low" ⏎ Given no chain entry is runnable by the Codex harness ⏎ Then the turn runs on the primary and a warning "quota low, no eligible fallback" is logged once per window~~
```gherkin
Given a Codex-harness session whose account/rateLimits/updated reports limitId "codex", primary usedPercent 97, resetsAt 23:00:00
  And fallback.precheck.low_used_percent is 95
When the relay processes the provider.quota event
Then the shared codex pool row has low_until 23:00:00
  And a new harness_override "auto" session classified SIMPLE is not routed to a codex model when another harness can serve it
  And the running Codex session keeps its model and logs "quota low, no eligible fallback" once for that window
Given a later notification with usedPercent 40
Then low_until is cleared
Given a notification with limitId "codex_spark" or an unknown shape
Then no row changes and the raw payload appears in no log
```
Evidence: codex_executor test with recorded notification (real shape from A-3 check) + relay test.

**AC-008 (FR-008)** [CHANGED v0.3 2026-12-15: observe mode has no executor plan; preview only when the primary is resolvable]
~~Given fallback.mode observe and deepseek open with reason credit ⏎ When a turn starts for a session with primary deepseek/deepseek-chat ⏎ Then the turn is sent to deepseek ⏎ And a routing_decision with applied false and would_switch_to "qwen/qwen-plus" is stored~~
```gherkin
Given fallback.mode observe and deepseek open with reason credit
When a turn starts for a session whose agent declares executor.auth provider deepseek and model deepseek-chat
Then the turn is sent to deepseek and the runner body has no provider_health
  And a routing_decision with applied false, skipped_before_request true and would_switch_to "qwen/qwen-plus" is stored
Given the session primary cannot be resolved
Then no routing_decision is stored and the turn is sent unchanged
```
Evidence: server unit test.

**AC-009 (FR-009, FR-011)** [CHANGED v0.2 2026-12-15: existing rule is the last plan entry, not earliest open_until; failure branch added]
~~Given deepseek open until 22:15:00 and qwen open until 22:10:00 ⏎ When a turn starts at 22:05:00 ⏎ Then exactly one request is sent, to qwen/qwen-plus~~
```gherkin
Given chain [deepseek/deepseek-chat, qwen/qwen-plus], deepseek open until 22:15:00 and qwen open until 22:10:00
When a turn starts at 22:05:00
Then exactly one request is sent, to qwen/qwen-plus
Given that request returns 402
Then no further request is sent in that turn and the turn ends as in AC-011
```
Evidence: executor unit test.

**AC-010 (FR-010)** [unchanged v0.1]
```gherkin
Given a session with harness_override "auto" and live catalog {pi: [deepseek-chat, qwen-plus, claude-sonnet-5-5]}
  And deepseek is open with reason credit
When Smart Routing classifies the message as SIMPLE
Then the routed model is not deepseek-chat
Given all three targets are open
Then Smart Routing chooses from the unfiltered list as today
```
Evidence: smart_routing unit test.

**AC-011 (FR-011, FR-019, G-2)** [CHANGED v0.2/v0.3 2026-12-15: payload uses a new quota object (reason.code unchanged); 60 s start point defined; exhaustion decision added]
~~Given manager_webhook.enabled true with one bot receiver on a test instance ⏎ And chain "economy" = [deepseek/deepseek-chat, qwen/qwen-plus] and both return 402 ⏎ When a turn runs at 22:00:00 ⏎ Then within 60 s the session shows a terminal error containing "credit", "qwen/qwen-plus" and the retry time 22:15:00 (Europe/Berlin in UI) ⏎ And the bot receives session.failed with failure_kind "quota", reason "credit" and retry_after_at ⏎ And the session is not left in a running state~~
```gherkin
Given manager_webhook.enabled true with one bot receiver on the test instance
  And chain "economy" = [deepseek/deepseek-chat, qwen/qwen-plus], both return 402
When a turn runs at 22:00:00
Then within 60 s after the last 402 the session status is failed
  And the transcript shows a routing_decision "No provider left · credit" naming qwen/qwen-plus and an error with retry time 22:15 (Europe/Berlin)
  And the bot receives session.failed with reason.code as before and quota {reason "credit", target "qwen/qwen-plus", retry_after_at "<ISO-8601 UTC of 22:15:00>"}
  And the session is not left running
```
Evidence: integration test; live in AC-026 with the real bot receiver.

**AC-012 (FR-011)** [CHANGED v0.2 2026-12-15: payload field names follow the quota object]
~~Given a codex-native session with no fallback chain ⏎ When Codex reports a usage-limit error ⏎ Then the turn ends with failure_kind "quota", reason "usage_limit" within 60 s ⏎ And session.failed is delivered once, not once per retry~~
```gherkin
Given a codex-harness session with no fallback plan
When the Codex app-server reports a usage-limit error with willRetry false
Then the session status is failed within 60 s
  And session.failed carries quota.reason "usage_limit" and is delivered once, not once per retry
```
Evidence: codex executor/forwarder test with fake app-server; outbox row count.

**AC-013 (FR-012, NG-9)** [CHANGED v0.3 2026-12-15: native harnesses have no TurnFallback; no in-session provider switch]
~~Given a codex-native session launched on the ChatGPT subscription ⏎ And chain entries [codex/gpt-5.6-terra, anthropic/claude-opus-5-5] ⏎ When codex/gpt-5.6-terra is open with reason usage_limit ⏎ Then claude-opus-5-5 is not selected ⏎ And the turn ends as in AC-012~~
```gherkin
Given a codex-harness session on the ChatGPT subscription whose live catalog lists only Codex models
  And a chain [openai/gpt-5.6-terra, anthropic/claude-opus-5-5]
When the session's model is open with reason usage_limit
Then no anthropic model is requested or stored
  And the turn ends as in AC-012
```
Evidence: server unit test (FR-021 finds no catalog entry) + AC-012 path.

**AC-014 (FR-013)** [unchanged v0.1]
```gherkin
Given a session with harness codex whose live catalog lists [gpt-5.6-terra, gpt-5.6-mini]
When PATCH /v1/sessions/{id} sets model_override "claude-opus-5-5"
Then the response is 400 invalid_input mentioning "codex"
  And the stored model_override is unchanged
```
Evidence: route test; live in AC-026.

**AC-015 (FR-014)** [CHANGED v0.2 2026-12-15: 'unavailable' defined: no runner, HTTP error, existing 5 s timeout or empty listing]
~~Given the runner models endpoint times out ⏎ When PATCH sets model_override "gpt-5.6-mini" ⏎ Then the value is stored and one warning is logged~~
```gherkin
Given the runner models endpoint is unavailable (timeout after 5 s, HTTP 5xx, or empty listing)
When PATCH sets model_override "gpt-5.6-mini"
Then the value is stored and exactly one warning with session id and harness is logged
```
Evidence: route test, one case per unavailability kind.

**AC-016 (FR-015)** [unchanged v0.1]
```gherkin
Given fallback.precheck.low_used_percent is 120
When the server starts
Then startup fails with a validation error naming fallback.precheck.low_used_percent
```
Evidence: config unit test.

**AC-017 (FR-016)** [unchanged v0.1]
```gherkin
Given a config without a fallback block
When the existing test suite for fallback, smart routing and sessions runs
Then all tests pass unchanged and no pre-check code path is entered
```
Evidence: CI + a test asserting runner body has no provider_health.

**AC-018 (FR-017, FR-018, NFR-006)** [CHANGED v0.3/v0.6 2026-12-15: reset must reach executors; low row and tap-target size added]
~~Given deepseek open with reason credit until 22:15:00 on the test instance ⏎ When Jens opens Usage → Provider health at 390 px and at 1440 px width ⏎ Then the row shows "credit", "open" and "22:15" without horizontal scrolling ⏎ And pressing reset sets the row to closed and the next turn uses deepseek ⏎ And the transcript of the switched session shows "skipped before request · credit"~~
```gherkin
Given deepseek open with reason credit until 22:15:00 and the codex pool low until 23:00:00 on the test instance
When Jens opens Usage → Provider health at 390×844 and at 1440×900
Then the deepseek card shows "open", "credit" and "22:15" and the codex card shows "low" and "23:00", without horizontal scrolling
  And the reset button is at least 44 px high at 390 px width
  And pressing reset on deepseek sets the card to closed and the next turn of an existing session with primary deepseek runs on deepseek
  And the transcript of a switched session shows "skipped before request · credit"
```
Evidence: Playwright at both sizes with screenshots attached to the PR; integration test for the executor reset.

**AC-019 (FR-019, FR-002)** [NEW v0.3 2026-12-15: last failed target of an exhausted turn must reach the shared registry]
```gherkin
Given chain "economy" = [deepseek/deepseek-chat, qwen/qwen-plus, zai/glm-4.6] and max_switches_per_turn 1
  And in one turn of S1 (primary deepseek) deepseek and then qwen return 402, so the turn is exhausted
When S2 with primary qwen/qwen-plus starts a turn within 15 min
Then the runner body of S2 lists qwen in provider_health
  And the turn runs on zai/glm-4.6 with no request to qwen
```
Evidence: integration test.

**AC-020 (FR-013)** [NEW v0.3 2026-12-15: create path and MCP tool were not covered]
```gherkin
Given a codex harness whose cached catalog lists [gpt-5.6-terra, gpt-5.6-mini]
When POST /v1/sessions creates a session with harness codex and model_override "claude-opus-5-5"
Then the response is 400 invalid_input mentioning "codex" and no session is created
When the same request is sent through the MCP create_session tool of the test instance
Then the tool result is an error carrying that message
```
Evidence: route test + live MCP call in AC-026.

**AC-021 (NFR-003)** [NEW v0.2 2026-12-15: NFR-003 had no AC]
```gherkin
Given snapshot building or seeding raises an exception
When a turn starts
Then the turn runs exactly as at 18536cac and one warning is logged
```
Evidence: fault-injection test on server and executor side.

**AC-022 (FR-002, FR-006)** [NEW v0.2 2026-12-15: edge case: skip decisions are not failures]
```gherkin
Given a relayed routing_decision with reason "cooldown", or with skipped_before_request true
When the relay processes it
Then the shared registry is unchanged
```
Evidence: relay unit test.

**AC-023 (FR-004, FR-005)** [NEW v0.2 2026-12-15: edge cases: nothing open, old server, max switches]
```gherkin
Given the pre-check is on and no row is open
Then the runner body carries provider_health [] and the turn runs on the primary
Given a request without provider_health (older server)
Then the executor registry is not changed
Given max_switches_per_turn 1, chain [deepseek, zai, qwen], deepseek open via provider_health, and zai returns 402
Then qwen is not tried (switch budget used) and the turn ends as in AC-011
```
Evidence: executor and server unit tests.

**AC-024 (FR-015)** [NEW v0.2 2026-12-15: happy path for config parsing]
```gherkin
Given fallback: {enabled: true, chains: {economy: [{provider: deepseek, model: deepseek-chat, quota_pool: ds}, {provider: qwen, model: qwen-plus}]}} without a precheck key
When the server starts
Then precheck.enabled is true and low_used_percent is 95 and the existing fallback examples still parse
```
Evidence: config unit test.

**AC-025 (NFR-004)** [NEW v0.2 2026-12-15: NFR-004 had no AC]
```gherkin
Given a planted secret string in a provider error, a Codex rateLimits payload and a provider API key
When a quota failure, a provider.quota event and a session.failed delivery happen
Then the secret appears in no log line, transcript item, outbox row or provider_health payload
```
Evidence: test modelled on test_codex_executor.py 'credential-must-not-be-logged'.

**AC-026 (C-5, live acceptance)** [NEW v0.6 2026-12-15: standing rule 13.12.2026: API changes count as done only after a live test against the real endpoints]
```gherkin
Given the test instance from the PR head with the Appendix A chain, real Qwen credentials, a real bot webhook receiver, and a failing primary (exhausted real account, else a local stub returning the real DeepSeek 402 body, Q-8)
When the implementer runs AC-001, AC-005, AC-011, AC-014, AC-018 and AC-020 against the instance's real REST and MCP endpoints
Then GET usage shows the provider_health rows, POST /model-availability/reset works, PATCH and POST /v1/sessions reject the Codex/Claude mismatch, MCP create_session returns the error, the bot receives session.failed with the quota object, and a real Qwen turn completes after the switch
  And request/response excerpts (secrets redacted) and screenshots are attached to the PR
```
Evidence: live run log in the PR. Prod re-test after a later deploy is a post-deploy step, not part of tonight.

**AC-027 (FR-020, G-3, G-4)** [NEW v0.5 2026-12-15: a quota-filtered pick must not be pinned]
```gherkin
Given a session without model_override, Smart Routing active, deepseek open with reason credit
When Smart Routing routes the turn to qwen-plus because deepseek was filtered
Then the turn runs on qwen-plus and the stored model_override stays empty
When deepseek is closed again and the next turn is classified the same way
Then that turn may be routed to deepseek-chat
```
Evidence: orchestration test.

**AC-028 (FR-021)** [NEW v0.5 2026-12-15: harnesses without TurnFallback must switch when their catalog allows it]
```gherkin
Given a pi-harness session on deepseek-chat whose live catalog lists [deepseek-chat, qwen-plus], chain [deepseek/deepseek-chat, qwen/qwen-plus], deepseek open with reason credit
When a turn starts
Then the runner body model_override is qwen-plus for this turn, no request goes to deepseek
  And a routing_decision with router_source "fallback", applied true, skipped_before_request true is stored
  And the stored model_override is unchanged
```
Evidence: orchestration test + per-harness test that the turn ran on the overridden model (A-9).

**AC-029 (FR-021)** [NEW v0.5 2026-12-15: edge cases]
```gherkin
Given the catalog does not list any later chain entry, or the catalog is unavailable, or the model matches open rows of two providers
When a turn starts
Then the turn is forwarded unchanged (and fails fast per AC-011 if the provider refuses)
  And in the unavailable case one warning is logged
```
Evidence: orchestration unit tests.

## 9. Non-functional requirements

| ID | Characteristic (25010) | Requirement | Metric & threshold | Verification |
|---|---|---|---|---|
| NFR-001 | Performance efficiency | The pre-check adds no provider request; the snapshot rides on the existing runner forward; FR-021 uses the cached runner catalog. | 0 extra provider requests per turn; ≤ 1 runner catalog read per session per catalog TTL | Transport mock counting requests [CHANGED v0.4] |
| NFR-002 | Performance efficiency | Snapshot build + executor seed are cheap. | p95 < 5 ms per turn over 1000 turns with 50 chain targets | Microbenchmark test |
| NFR-003 | Reliability | A pre-check exception never blocks a turn. | Turn runs as at base; 1 warning | AC-021 |
| NFR-004 | Security | No credential, API key or raw rate-limit payload is logged or stored; only numbers cross process boundaries. | 0 occurrences of a planted secret | AC-025 |
| NFR-005 | Compatibility | Existing fallback behaviour and config stay valid; `session.failed` keeps `reason.code`. | All PR #231 tests pass; examples parse | CI, AC-017, AC-024 |
| NFR-006 | Interaction capability | Changed UI works on phone and desktop in this ticket (Jens rule 20.10.2026, NFR-032). | No horizontal scroll, changed tap targets ≥ 44 px at 390×844; intact at 1440×900 | AC-018 Playwright |
| NFR-007 | Functional suitability | GUI tests run before handover. | Playwright for AC-018 green on the final head | Screenshots in PR |
| NFR-008 | Maintainability | No parallel router or duplicated selection logic. | Alternatives come only from `candidates()` (plans, FR-021) and `run()`; routing filter only from `eligible_models()` | Review checklist |
| NFR-009 | Reliability | Bounded time to a terminal state when nothing is left. | ≤ 60 s from the turn's last classified provider error to status `failed` | AC-011, AC-012 [NEW v0.3] |

## 10. Constraints & interfaces
- C-1 Extend, don't rebuild (Jens, 15.12.2026 22:04). Modules: the complete list in `05-design.md` "Files touched". Forbidden: a second router, routing service, gateway or proxy.
- C-2 Harness fixed after start; failover and routing never change it and never store a model the harness cannot run.
- C-3 Cost rule (Jens, 13.12.2026): fallback for a provider without balance is another cheap provider with credit (currently Qwen), not Claude; the provider is used again once topped up. Enforced by chain order (Appendix A) and probe recovery; no provider names in code. Do not put `anthropic` in `deny_providers` for this: `configure_acp_fallback()` raises for a denied primary and would break Claude sessions.
- C-4 [CHANGED v0.3] [CHANGED v0.7 2026-12-15: MCP create_session already accepts git] Implementation in a **local Omnigent coding session** with its own worktree and branch, started via `POST /v1/sessions` or MCP `create_session` with `git: {branch_name: "feat/quota-precheck", base_branch: "main"}` (rule 13.12.2026; the connected MCP `create_session` already exposes `git`), on an Opus-class model (complex work, rule 13.12.2026; Jens 22:07 "mit einem guten Modell"). PR to `jholze/omnigent`; reviews through Omnigent: DeepSeek (automatic Qwen fallback on 402, rule 13.12.2026), then Opus. The older rule (19.10.2026) named a Cloud Agent; conflict recorded as Q-9, default = local session. Merge to main once the review gate and DoD are met (standalone feature, not an epic).
- C-5 Acceptance runs on a test instance: a separate server from the PR worktree on a free port not in {6767, 6791, 6792, 6794}, its own config and data dir, started and stopped by the implementing session. Live test per AC-026 (rule 13.12.2026). Prod 6767: deploy and the prod `fallback:` block wait for Jens' explicit deploy OK **and** an idle 6767 including EQUent sessions. Nothing on prod tonight.
- C-6 Coordinate with `feat/model-routing`: its FR-7 uses `eligible_models()`; whichever merges second wires its router to that one function. Do not touch that branch.

## 11. Data & migration
No database migration. Registry state in memory (NG-3). New optional config fields with defaults. New optional fields: `provider_health` in the runner `/events` body and `CreateResponseRequest`; `skipped_before_request` on routing decisions; `quota` in `session.failed`; `low_until`, `quota_pool` in the usage report rows. Receivers ignoring unknown fields keep working [A-4].

## 12. Traceability

### 12.1 Goals
| Goal | FR/NFR | AC |
|---|---|---|
| G-1 | FR-001–FR-006, FR-008, FR-009, FR-019, FR-021, NFR-001–NFR-003 | AC-001–AC-004, AC-008, AC-009, AC-019, AC-021–AC-023, AC-028, AC-029 |
| G-1 ("far too little") | FR-007 | AC-007 |
| G-2 | FR-011, FR-019, NFR-009 | AC-011, AC-012 |
| G-3 | FR-010, FR-020 | AC-010, AC-027 |
| G-4 | FR-005, FR-009, FR-020, C-3 | AC-005, AC-006, AC-027 |
| G-5 | FR-012, FR-013, FR-014 | AC-013, AC-014, AC-015, AC-020 |
| all | FR-015–FR-018, NFR-004–NFR-008, C-5 | AC-016–AC-018, AC-024–AC-026 |

### 12.2 Coverage per Must FR [NEW v0.3: replaces the unchecked v0.1 claim]
| FR | Happy | Edge / error |
|---|---|---|
| FR-001 | AC-001 | AC-017 (off), AC-021 |
| FR-002 | AC-002 | AC-022 |
| FR-003 | AC-003 | AC-024 (pool parse) |
| FR-004 | AC-001, AC-004 | AC-023 (empty, old server), AC-008 (observe: none) |
| FR-005 | AC-001, AC-004 | AC-023, AC-021, AC-018 (reset) |
| FR-006 | AC-001 | AC-022, AC-023 (switch budget) |
| FR-007 | AC-007 (low set) | AC-007 (clear, other limitId, unknown shape), AC-025 |
| FR-008 | AC-008 | AC-008 (unresolvable) |
| FR-009 | AC-009, AC-006 | AC-009 (402 branch) |
| FR-010 | AC-010 | AC-010 (all open) |
| FR-011 | AC-011 | AC-012 (native), AC-025 |
| FR-012 | AC-001 | AC-013 |
| FR-013 | AC-014, AC-020 | AC-015 |
| FR-014 | AC-015 | AC-015 (three kinds) |
| FR-015 | AC-024 | AC-016 |
| FR-016 | AC-017 | – (is itself the "off" case) |
| FR-017 | AC-018 | AC-018 (reset reaches executor) |
| FR-018 | AC-018, AC-011 | AC-011 (exhaustion text) |
| FR-019 | AC-011, AC-019 | AC-009 |
| FR-020 | AC-027 | AC-027 (recovery) |
| FR-021 | AC-028 | AC-029 |

## 13. Assumptions
- A-1 Prod 6767 has no `fallback:` and no `routing:` block (parent's check, 15.12.2026 evening; not re-read). Owner: Spec, re-check at deploy time.
- A-2 Server and runner of one instance use the same `fallback:` settings (`docs/design/provider-failover.md`).
- A-3 Codex `account/rateLimits/updated` carries `limitId`, `primary/secondary.usedPercent`, `resetsAt` (epoch s). Corroborated by a third-party client (t3code `codexUsageLimits.ts`), not by the installed schema. Owner: implementer, step 1 of the order in `05-design.md`; FR-007 only proceeds if it holds.
- A-4 Manager-webhook receivers ignore unknown JSON fields.
- A-5 [now verified, v0.4] Executor `routing_decision` events reach the server relay (`_executor_adapter.py` 1441–1442; persisted at `orchestration.py` 11670–11700).
- A-6 [NEW v0.4] Codex reports a usage-limit stop with `willRetry` not true, which the forwarder already treats as terminal (`harnesses/codex_native/forwarder.py` 499). Owner: implementer, AC-012.
- A-7 [NEW v0.4] Omnigent review sessions that should fall back DeepSeek → Qwen run on a harness covered by FR-005 (ACP/SDK) or FR-021 (catalog lists both). Owner: implementer, list the review harness in the PR.
- A-8 [NEW v0.5] Provider names `deepseek` and `qwen` in Appendix A match the prod `providers:` section. Owner: Spec at deploy time.
- A-9 [NEW v0.6] pi, claude-sdk and codex executors honour a per-turn `model_override` (`ExecutorConfig.model`). Owner: implementer, one test per harness; a harness that fails is excluded from FR-021 and listed in the PR.

## 14. Open questions

| ID | Question | Owner | Blocks | Status / default |
|---|---|---|---|---|
| Q-1 | Where is the paused quota-balancing document v0.3? | Jens / Spec | No | Not found; PR #231 vocabulary. |
| Q-2 | "Far too little": thresholds; balance polling? | Jens | No | **Resolved v0.2**: Codex `usedPercent ≥ 95`; no balance polling (NG-2); credit-only providers only after the first 402 (§1.4). |
| Q-3 | How does the shared health reach `TurnFallback`? | Spec | No | **Resolved v0.4** in `05-design.md` D-1 (snapshot with the turn, seed, existing `run()`). |
| Q-4 | Does Claude Code expose subscription quota? | Implementer | No | Not verified; Claude native uses registry + fail-fast only. |
| Q-5 | Can a running native session switch provider? | Spec | No | **Resolved v0.4 from code: no** (provider pinned at launch). Fail-fast + routing; same-harness model switch via FR-021. |
| Q-6 | Auto-resume a quota-failed turn when the pool recovers? | Jens | No | Not in this delivery; bots get `retry_after_at`. |
| Q-7 | Keep A5 (model/harness check) here? | Jens | No | Keep (shared catalog logic, same incident). |
| Q-8 | [NEW v0.6] Is there a real exhausted provider account for the live 402? | Jens | No | Default: local stub returns the real DeepSeek 402 body for the failing primary; Qwen, REST, MCP and bot receiver are real. |
| Q-9 | [NEW v0.3] Cloud Agent (rule 19.10.2026) or local Omnigent session (rule 13.12.2026, parent's report of Jens' preference)? | Jens | No | Default: local Omnigent session (C-4). |

## 15. Risks

| ID | Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|---|
| R-1 | Server opens a healthy target through wrong attribution. | Low | Medium | FR-002 uses per-attempt decisions with explicit `from_target`; AC-002, AC-022. |
| R-2 | Registry lost on restart. | High | Low | Accepted (NG-3): one failed request, then switch. |
| R-3 | Fallback sends the conversation to an unwanted provider. | Low | High | Only configured chain entries, `deny_providers`, no Claude in the economy chain (C-3). |
| R-4 | Codex payload differs from A-3. | Medium | Medium | Gate before FR-007; unknown shapes ignored. |
| R-5 | Merge conflict with `feat/model-routing` (`smart_routing.py`, `orchestration.py`). | Medium | Medium | C-6: one shared `eligible_models()`. |
| R-6 | Feature stays off on prod without a `fallback:` block. | High | High | Appendix A ready for Jens' deploy OK. |
| R-7 | [NEW v0.4] Snapshot race: next turn dispatched before the relay recorded the previous failure. | Low | Low | Executor keeps fresh local failures (5 s rule, D-1); worst case one extra failed request. |
| R-8 | [NEW v0.5] Turn-only override on a harness that ignores per-turn models. | Medium | Medium | A-9 test per harness; exclude failing harnesses. |

## 16. Definition of done
1. All Must FRs implemented as in `05-design.md`; full test suite green; each marked AC has a passing test on the final head.
2. Playwright AC-018 at 390×844 and 1440×900 green; screenshots in the PR.
3. AC-026 live acceptance on the test instance, evidence in the PR (secrets redacted).
4. `docs/design/provider-failover.md` updated (pre-check, snapshot, reset reaches executors, limits from §1.4).
5. Reviews through Omnigent: DeepSeek (Qwen on 402), then Opus; findings resolved.
6. No deploy to 6767, no prod config change, no edit of `feat/model-routing`, EQUent sessions or the `equent-lead` YAML.

## Appendix A — proposed config (acceptance now; prod only after Jens' deploy OK and idle 6767)
```yaml
fallback:
  enabled: true
  mode: enforce
  max_switches_per_turn: 2
  precheck:
    enabled: true
    low_used_percent: 95
  chains:
    economy:
      - {provider: deepseek, model: deepseek-chat}
      - {provider: qwen, model: qwen-plus}
```
Provider names per A-8. No Claude entry (C-3).

## MCP and external bots [NEW v0.7 2026-12-15: Jens asked whether external bots need new tools]

No new MCP tool is required. FR-013 rejects a model the harness catalog does not list through the existing MCP `create_session` tool, with HTTP 400 `invalid_input` naming the harness (AC-020). FR-011 adds `quota: {reason, target, retry_after_at}` to the existing `session.failed` payload. Bots that ignore unknown fields keep working. The git field on MCP `create_session` is already present and is not part of this feature.

## Rollout [NEW v0.7 2026-12-15: Jens asked to implement, test, and roll out]

NG-6 and C-5 said this ticket's implementation does not deploy prod 6767. On 15.12.2026 at 22:44 Jens asked to add what is necessary to the tickets, implement, test, and roll out. That is the deploy request for this change. The deploy still uses `deploy-local.sh` and still waits until no session is running on 6767, EQUent included. Ports 6791, 6792 and 6794 stay untouched.

## Changelog

| Version | Date | AC | Change | Reason | Approved by |
|---|---|---|---|---|---|

| 0.1 | 2026-12-15 | AC-001 – AC-018 | Initial draft | Jens asked on 15.12.2026 to specify a quota pre-check as an extension of the existing failover | – (draft) |
| 0.2 | 2026-12-15 | AC-004, AC-009, AC-011, AC-012, AC-015; new AC-021 – AC-025 | Loop 1 (29148 individual quality): FR-009 corrected to existing rule; AC-004 invalid config fixed; `session.failed` uses `quota` object; header signal removed; quota_pool scope; units; G-2/G-3 AC IDs | Defects found against code @ 18536cac | Jens' standing authorization 15.12.2026 22:07 (review + implement) |
| 0.3 | 2026-12-15 | AC-008, AC-011, AC-013, AC-018; new AC-019, AC-020 | Loop 2 (consistency/traceability): per-FR coverage table; FR-019 exhaustion decision; observe mode; native has no in-session fallback; create/MCP path; reset reaches executors; C-4 conflict noted | Contradictions and coverage gaps | same |
| 0.4 | 2026-12-15 | AC-001, AC-007 | Loop 3 (fit with code): server ships a health snapshot, executor's existing `run()` chooses (Q-3 resolved, `05-design.md`); Q-5 resolved (no provider switch without relaunch); decisions feed the registry; Codex low path | Second selection path and unattributable failures in v0.3 | same |
| 0.5 | 2026-12-15 | new AC-027 – AC-029 | Loop 4 (Jens' intent): no pin of quota-filtered picks (FR-020); turn-only failover for harnesses without `TurnFallback` (FR-021); §1.4 limits; Appendix A | DeepSeek-after-top-up and automatic switch were not met for routed and pi/claude-sdk/codex sessions | same |
| 0.6 | 2026-12-15 | AC-018; new AC-026 | Loop 5 (agent readiness): evidence per AC; test-instance definition; live acceptance AC-026; A-9; DoD; tap-target check | Implementer must not guess | same |
| 0.7 | 2026-12-15 | C-4 changed | MCP `create_session` already exposes `git`. No new MCP tool: rejection stays on `create_session`, and `session.failed` gains the quota object. Rollout requested by Jens at 22:44, still only via deploy-local.sh and only when 6767 is idle. | Jens, 15.12.2026 22:44 | pending |
