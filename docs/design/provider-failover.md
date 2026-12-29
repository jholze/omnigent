# Provider failover

Judge configuration, learned routing, quota pre-check, and chain setup are
in [Model routing](../model-routing.md).

## Configuration (AC-1, AC-4, AC-5, AC-20)

Fallback is off unless `fallback.enabled` is true. Configure the server and the runner with the same settings. Plans are built at harness launch. The following example assumes two configured OpenAI-compatible providers. Substitute their catalog names and model IDs.

```yaml
fallback:
  enabled: true
  mode: enforce
  max_switches_per_turn: 2
  max_attempts_per_turn: 6
  retry_window_s: 300
  deny_providers: [excluded]
  purposes: {review: critique}
  provider_allowlist: {helper: [primary, reserve]}
  exhausted: {attended: ask, unattended: wait, max_wait_s: 21600}
  precheck: {enabled: true, low_used_percent: 95}
  chains:
    economy:
      - {provider: primary, model: small, quota_pool: primary-account}
      - {provider: reserve, model: compact, tools: true, context_window: 128000}
    critique:
      strict: true
      entries:
        - {provider: reserve, model: careful}
  cooldown:
    rate_limit: {base_s: 60, max_s: 900, honor_retry_after: true}
    usage_limit: {s: 18000}
    credit: {s: 86400, probe_every_s: 900}
```

`enforce` is the default mode. `observe` records advisory decisions without switching. Denial applies in both modes. The server rejects denied chain entries and skips unknown catalog entries. Provider names and ACP slugs share the denial namespace. A chain accepts a list or an object with `entries`. An eligible primary must match exactly one chain position. Switching follows later distinct providers in order. List only destinations allowed to receive the conversation. Price and account balances are not queried.

The OpenAI Agents SDK uses named providers with a compatible OpenAI family, endpoint, wire API and credentials. For ACP, name the primary by built-in harness slug or configured agent slug. Destinations must be configured ACP agents with compatible MCP and prompt settings and support the requested model. Embedded ACP commands and other harnesses have no automatic switch. With zero switches, ambiguous membership or no usable alternative the normal executor runs unchanged.

## How a turn runs (AC-2, AC-3, AC-9, AC-11, AC-13)

With a plan, the executor owns retries. All requests, retries and switches of one turn share `max_attempts_per_turn` and `retry_window_s`; the first request is always sent. Rate limits including capacity errors get one retry with jitter before switching. Transport errors and 5xx responses get one same-target retry and then surface their error. This replaces the SDK retry count for planned turns. A valid Retry-After sets a minimum delay when enabled. If it exceeds the remaining 60-second sleep budget the executor skips that retry. Credit, quota, `auth` (401, 403) and `endpoint_disabled` failures advance immediately. Policy denial ends the attempt. Exhaustion returns a non-retryable error including provider messages.

Any emitted executor item, observed ACP tool or permission request, or instrumented tool invocation prevents replay. A qualifying failure then ends the turn and defers selection until the next turn. ACP retries start a fresh session with replayed history. Opaque CLI activity outside these signals cannot be detected. Applied and deferred choices produce routing decisions and log entries. Server previews are observe-only.

Each session executor holds its own breaker and takes over the server's shared one before every turn. Rate cooldown doubles up to the configured cap. Credit uses the shorter of the credit and probe intervals. `auth` and `endpoint_disabled` stay open until a manual reset or, after a server restart, a changed provider configuration. After expiry the server gives the probe to one turn; other sessions see the target as blocked until that turn finishes or 120 seconds pass. The last candidate is tried even during cooldown so a stale breaker cannot prevent every request. No background probes run. With the pre-check off no health is shared, so concurrent sessions probe independently.

**Usage → Provider health**, `GET /v1/model-availability` and `omnigent model-availability` show the server-side registry. It is fed by attributable terminal results and by the routing decisions executors relay for each failed target. A reset clears the server row, and executors drop their copy at their next turn because the next health snapshot no longer lists it.

## Chains, purposes and pins (AC-6, AC-7, AC-10, AC-16, AC-17)

In `enforce` mode the server sends its decision with every forwarded message as `fallback: {switch, chain_id, strict, outside, providers}`. An older runner or executor ignores the field and keeps the behavior of its launch plan.

- **Purpose.** `sys_session_send` with `args.purpose`, or the session label `omnigent.fallback.purpose`, names an entry of `purposes`. The chain and its strictness are stored on the new session, so a chain that is later removed from the configuration still fails closed. A model chosen by Smart Routing is stored with the only chain that lists it. Without a stored chain the model must match exactly one chain, as before.
- **Strict.** A strict chain uses only its own entries. A new session starts on its first model that fits the harness and the provider the session runs on. Clearing the model never returns to the agent's default: a terminal gets the first fitting chain model, unless Smart Routing serves it. A turn of another harness for which nobody named a model gets one from the chain by name, and a model outside the chain is rejected with `invalid_input` at create and on PATCH. An executor with a plan moves into the chain before its first request. Another harness can change only its model, not its provider. It gets the first listed chain model for the turn from the entries of its own provider (from all entries when its provider is not known), or the turn is refused with `strict_chain_unavailable` and no request. The same happens when the server cannot decide because of an error. A message to a native terminal is refused when the session's provider or the model the terminal reports is outside the chain. If only the terminal left the chain, for example through a typed `/model`, and the session's own pick is inside, Claude, Codex, OpenCode and Pi terminals get that pick with the message. A fork keeps the chain and starts on one of its models. Smart Routing offers a strict session only chain models and chooses nothing when none is available. Use the same configuration on the runner; an older runner cannot enforce this.
- **Pins.** A model picked by hand or named by an orchestrator is not switched, even when routing had chosen the same model before. The session field `model_fallback_override` (`on`, `off` or null) changes that: `on` allows the switch, `off` forbids every switch. A model chosen by routing, a parent's routed model and an agent's default model may switch. A strict chain applies in every case.
- **Allowlist.** `provider_allowlist` maps a project id, an agent name or a sub-agent name to the providers a session may switch to. All matching lists are intersected. It limits switches, not the session's own provider. Without a server decision an executor does not switch while an allowlist is configured.
- **Capabilities.** An entry with `tools: false` is skipped when the turn has tools. An entry is skipped when the text of the turn clearly exceeds its `context_window`, which defaults to the model catalog's value. Structured output is not checked, because no planned harness requests it.

Every alternative runs through the same policy checks as the first target. A switch binds provider, endpoint, credentials, wire API and model together and stays inside the harness family.

## When nothing is left (AC-14)

The turn ends with a routing card that names one of three states. `exhausted.attended` applies to sessions a person uses, `exhausted.unattended` to sub-agents and sessions started by an automation.

| State | What happens |
|---|---|
| `wait` | A one-time scheduled task continues the session when the first target this session can use recovers. Healthy chain entries it cannot run do not count. A harness without a fallback plan cannot change its provider, so it waits for the target that failed, even if another model of its chain is healthy. For a sub-agent it messages the root session, which decides whether the work is still needed |
| `ask` | Nothing runs. The card asks for another model or a later message |
| `stop` | Nothing runs and nothing is planned |

A resumed session is told to continue and to check what is already done; the failed turn is never replayed. A message that arrives first cancels the task. Repeated waits count together: past `max_wait_s`, without scheduled tasks, or when every target waits for a reset, `wait` becomes `ask` (attended) or `stop` (unattended).

A strict chain that has no usable model never waits, because no provider recovers from that.

Native terminal sessions end with the provider's own message and `session.failed`; they get no end-state card.

## Persistence and rollout (AC-18)

The table `provider_health` keeps the breakers across a server restart. Only a server with fallback enabled reads it, once per process, and writes it, on state changes and at most once a minute for repeated successes. If the table is missing or unavailable, health stays in memory and one warning is logged per outage. Run the migration before enabling fallback. Pending resumes are scheduled tasks and session labels, so they also survive a restart. Several server processes do not see each other's changes until they restart.

## Quota pre-check

`fallback.precheck` (on by default while fallback is enabled) shares what one session learned about exhausted targets with every session of the same owner. Entries that share credit or usage limits within one provider can declare the same `quota_pool`.

- In `enforce` mode the server adds `provider_health` to each forwarded turn: every open, unexpired chain target with its reason and the seconds it stays open. An executor with a plan mirrors it into its own breaker before the turn. The existing selection then skips those targets without sending them a request, and the routing decision says `skipped before request` with the reason. A target the snapshot omits is reset unless the executor saw it fail in the last 5 seconds. An executor started by an older server keeps its own health.
- A harness without a plan that accepts a per-turn model (for example pi, claude-sdk or codex) changes only the model, never the provider. It runs the turn on the first later chain entry with another model that its live catalog lists and that is not open. The catalog decides, so the entry may name another provider. When the server knows the session's own provider, the card names that one, and the result of the turn counts only for it: the entry's provider was not asked. Otherwise the card and the result use the entry's provider. What a turn runs on is fixed when it starts: a model picked or a message sent meanwhile does not change which target its result counts for. A message that the runner holds until the running turn ends keeps its own record. The next turn starts on the session's own model again. A harness process keeps the last model it was given, so for an agent without a configured model the server names that model in every turn after the first switch or pick. The server learns that model from turns that nobody named a model for, and stores it in the label `omnigent.fallback.default_model`; what a pinned, routed or switched turn reports does not count. Until such a turn has succeeded once, an agent without a configured model gets no switch, and its failures open no breaker if the provider is unknown too. The session's stored model stays as it is. Without such an entry, or when the catalog is unavailable, the turn is sent unchanged.
- In `enforce` mode, Smart Routing drops models with an open or low row from its candidates, unless that leaves none. A pick made that way runs for this turn only, so the preferred model returns after recovery.
- `observe` mode sends no snapshot and drops no routing candidate. When the server can resolve the session's primary, it records a preview decision instead.
- Codex rate-limit windows at or above `low_used_percent` mark the Codex pool low until the window resets. Low is shown in Usage and avoided by routing; it does not switch a running session.
- When nothing is left, the executor names the last failed target in a final decision before the terminal error. Bots receive `session.failed` with `quota: {reason, target, retry_after_at}`; `reason.code` is unchanged.

Limits: no balance or billing API is read, so a credit-only provider is known to be empty only after its first 402. A native session cannot change provider without a relaunch; it fails fast with the reason and retry time instead.

A non-ACP session rejects a `model_override` its harness catalog does not list, at create (including the MCP `create_session` tool) and on PATCH, with `invalid_input`. Native terminals are not checked, because their pickers also take aliases and custom gateway models. When the catalog is unavailable the value is accepted and one warning is logged.

## Boundaries and extension points (AC-19)

`omnigent/runtime/workflow.py` resolves launch bindings. `inner/provider_fallback.py` controls attempts, `server/model_fallback.py` decides chain, pins and end states, and `runtime/harnesses/_executor_adapter.py` forwards decisions for transcript storage. `server/model_availability.py` implements classification and registry operations. Native hooks, custom policy modules, automations, workflows, scripted sessions and session API edits do not own this replay loop. Policies can deny work but do not redirect it.

Not implemented: `budgets`, `cross_harness` other than `subagents`, balance or billing probes, and the handoff of a running session to another harness family. Setting the first two logs a warning.
