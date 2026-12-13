# Provider failover in core

## Extension inventory (AC-19)

Paths below are relative to `omnigent/`. The runner knows what executed. The server owns selection. An external supervisor cannot reliably reconstruct either fact from a terminal message.

| Capability | Verdict and boundary |
| --- | --- |
| Native hooks in `harnesses/*/hook.py` | Use Claude and Codex prompt/tool gates and available tool failure observations, Kimi pre-tool and Devin lifecycle signals. Stop and post-tool notifications arrive too late to prevent effects. Treat other CLI families including Qwen and Pi as opaque unless they supply equivalent evidence. No portable hook can intercept every provider failure, replace credentials or start a replacement turn. |
| `server/session_hooks.py` | Use for optional telemetry only. The bounded asynchronous turn-end queue can drop events. |
| `policies/types.py`, `policies/builtins/cost.py` | Use prompt, tool call, tool result and output checks where supported. ALLOW, ASK, DENY and permitted label writes give custom Python modules state across evaluations. Neither label mutation nor a stateful factory provides a provider redirect. Hard budget denial ends selection. |
| `server/scheduled/workflow_automations.py`, `runtime/workflow.py` | Use scheduling for future resumes. Workflow step failure, branching and retry concern whole tasks and cannot certify safe model request replay. |
| `session_create_cli.py`, `server/routes/sessions/routes_core.py`, `routes_events.py` | Use scripted creation, fork, resume and event stream for orchestration and visibility. A model edit or resending the last input cannot atomically replace a live provider binding or prove the previous attempt harmless. |
| `spec/types.py`, `onboarding/provider_config.py` | Extend agent provider/auth resolution and model overrides with a validated complete binding. Keep secrets in existing resolvers. |
| `runner/launch_failure.py` | Extend native terminal classification. CLI retries are opaque and remain on the same binding. |
| `runtime/harnesses/_executor_adapter.py` | Extend final SDK errors after SDK retries. Executor event translation must preserve status and retry delay and identify one terminal attempt. |
| `runtime/llm_retry.py` | Use in-process same-target retries. Report once after exhaustion and charge all layers to a shared deadline. |
| `server/smart_routing.py`, `runner/turn_routing.py` | Extend candidate selection, routing decisions and pre-execution replay. External router preference is advisory. |
| `server/model_availability.py`, `server/model_fallback.py` | New registry on `runtime/caps.py` and ordered selector. Router outage latches lack account scope and recovery. |

## Configuration and recovery

`fallback.enabled` defaults to false. `mode` defaults to `enforce`. `observe` records `would_switch_to` without redirecting. Explicit `deny_providers` applies whenever enabled, including defaults, inherited, spawn, unrouted and error paths. Reject denied entries and warn and skip unknown catalog entries. `chains` maps IDs to ordered provider/model pairs or `{strict, entries}`. `purposes` maps labels to chain IDs. Optional project/agent `provider_allowlist` restricts context transfer. Provider `budgets` are soft caps only.

Scope each closed breaker by tenant, provider, connection/account and model. Share quota windows only within an explicitly named account pool. Deduplicate attempt IDs under the same lock as updates. Record failures, reason, last success/failure/probe and open_until. Open on rate pressure (exponential 60–900 seconds respecting Retry-After), exhausted window (18000 seconds), credit (86400 seconds with 900-second probe opportunities), or auth/disabled endpoint (reset or config change). Configure durations under `cooldown`. At expiry atomically lease one half-open probe. Success closes, failure reopens. User/session budget blocks expire at period end outside provider state.

## Routing and safety

Persist purpose and chain ID at selection alongside session overrides. Never infer them from a model. Resolve purpose before complexity, intersect allowed chain with policy and capability constraints, filter availability, then consider an in-chain router preference. Strict chains wait or ask on missing required labels, timeout, empty set or registry failure. Ordinary routing can retain a permitted default. Check deny rules again at binding.

Respect manual pins unless `model_fallback_override` is on (off disables switching, null inherits). Recheck all policies, tool support, context size, structured output and wire compatibility. Bind provider, connection, auth, endpoint, protocol and harness together. Lock running sessions to their family. `cross_harness` defaults to `subagents`, with `never` and `always` limited to creation boundaries.

Replay only with positive evidence that no tool or side effect ran. Otherwise ASK. Persist attempted targets, counters and pending resumes. Never revisit failed targets. Bound retries by deadline and `max_switches_per_turn` (2). WAIT until recovery with a six-hour configurable unattended ceiling, ASK interactively or STOP on denial or exhaustion.

## Review units

1. Observation, denial, health and reset (AC-1 through AC-5, AC-13 previews, AC-15, AC-19, AC-20). No automatic redirects.
2. Durable state and strict proactive routing (AC-6 through AC-8, AC-18). Separate schema review before activation.
3. Same-family rebinding, replay, policy and override enforcement (AC-9 through AC-14, AC-16, AC-17). Depends on durable attempt evidence.
4. Creation-time family changes, provider budgets, balance probes and explicit handoff as separate follow-ups.
