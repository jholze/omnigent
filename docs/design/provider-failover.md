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
  deny_providers: [excluded]
  precheck: {enabled: true, low_used_percent: 95}
  chains:
    economy:
      - {provider: primary, model: small, quota_pool: primary-account}
      - {provider: reserve, model: compact}
  cooldown:
    rate_limit: {base_s: 60, max_s: 900, honor_retry_after: true}
    usage_limit: {s: 18000}
    credit: {s: 86400, probe_every_s: 900}
```

`enforce` is the default mode. `observe` records advisory decisions without switching. Denial applies in both modes. The server rejects denied chain entries and skips unknown catalog entries. Provider names and ACP slugs share the denial namespace. A chain accepts a list or an object with `entries`. An eligible primary must match exactly one chain position. Switching follows later distinct providers in order. List only destinations allowed to receive the conversation. Price and account balances are not queried.

The OpenAI Agents SDK uses named providers with a compatible OpenAI family, endpoint, wire API and credentials. For ACP, name the primary by built-in harness slug or configured agent slug. Destinations must be configured ACP agents with compatible MCP and prompt settings and support the requested model. Embedded ACP commands and other harnesses have no automatic switch. With zero switches, ambiguous membership or no usable alternative the normal executor runs unchanged.

## How a turn runs (AC-2, AC-3, AC-9, AC-11, AC-13)

With a plan, the executor owns retries. Rate limits including capacity errors get one retry with jitter before switching. Transport errors and 5xx responses get one same-target retry and then surface their error. This replaces the SDK retry count for planned turns. A valid Retry-After sets a minimum delay when enabled. If it exceeds the remaining 60-second sleep budget the executor skips that retry. Credit and quota failures advance immediately. Policy denial ends the attempt. Exhaustion returns a non-retryable error including provider messages.

Any emitted executor item, observed ACP tool or permission request, or instrumented tool invocation prevents replay. A qualifying failure then ends the turn and defers selection until the next turn. ACP retries start a fresh session with replayed history. Opaque CLI activity outside these signals cannot be detected. Applied and deferred choices produce routing decisions and log entries. Server previews are observe-only.

Each session executor holds an independent in-memory breaker. Rate cooldown doubles up to the configured cap. Credit uses the shorter of the credit and probe intervals. After expiry the next eligible turn probes the provider. The last candidate is tried even during cooldown so a stale breaker cannot prevent every request. No background probes run. Restarting the executor loses health and pending deferrals. Concurrent sessions can probe independently.

**Usage → Provider health** shows the server-side registry. It is fed by attributable terminal results and by the routing decisions executors relay for each failed target. A reset clears the server row, and executors drop their copy at their next turn because the next health snapshot no longer lists it.

## Quota pre-check

`fallback.precheck` (on by default while fallback is enabled) shares what one session learned about exhausted targets with every session of the same owner. Entries that share credit or usage limits within one provider can declare the same `quota_pool`.

- In `enforce` mode the server adds `provider_health` to each forwarded turn: every open, unexpired chain target with its reason and the seconds it stays open. An executor with a plan mirrors it into its own breaker before the turn. The existing selection then skips those targets without sending them a request, and the routing decision says `skipped before request` with the reason. A target the snapshot omits is reset unless the executor saw it fail in the last 5 seconds. An executor started by an older server keeps its own health.
- A harness without a plan that accepts a per-turn model (for example pi, claude-sdk or codex) runs the turn on the first later chain entry its live catalog lists and that is not open. Nothing is stored. Without such an entry, or when the catalog is unavailable, the turn is sent unchanged.
- In `enforce` mode, Smart Routing drops models with an open or low row from its candidates, unless that leaves none. A pick made that way runs for this turn only, so the preferred model returns after recovery.
- `observe` mode sends no snapshot and drops no routing candidate. When the server can resolve the session's primary, it records a preview decision instead.
- Codex rate-limit windows at or above `low_used_percent` mark the Codex pool low until the window resets. Low is shown in Usage and avoided by routing; it does not switch a running session.
- When nothing is left, the executor names the last failed target in a final decision before the terminal error. Bots receive `session.failed` with `quota: {reason, target, retry_after_at}`; `reason.code` is unchanged.

Limits: no balance or billing API is read, so a credit-only provider is known to be empty only after its first 402. Health lives in memory, so a server restart forgets it. A native session cannot change provider without a relaunch; it fails fast with the reason and retry time instead.

A non-ACP session rejects a `model_override` its harness catalog does not list, at create (including the MCP `create_session` tool) and on PATCH, with `invalid_input`. Native terminals are not checked, because their pickers also take aliases and custom gateway models. When the catalog is unavailable the value is accepted and one warning is logged.

## Boundaries and extension points (AC-19)

`omnigent/runtime/workflow.py` resolves launch bindings. `inner/provider_fallback.py` controls attempts and `runtime/harnesses/_executor_adapter.py` forwards decisions for transcript storage. `server/model_availability.py` implements classification and registry operations. Native hooks, custom policy modules, automations, workflows, scripted sessions and session API edits do not own this replay loop. Policies can deny work but do not redirect it.

There is no durable breaker or chain selection, shared probe lease, WAIT/ASK scheduler, cross-harness handoff, purpose routing, strict routing or budget enforcement by this feature. `purposes`, `strict`, `cross_harness`, `budgets` and `provider_allowlist` are reserved. A nonempty allowlist disables switching. Do not rely on these settings for access control.
