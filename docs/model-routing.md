# Model routing

How a session gets a model, how past outcomes can replace the judge, and how
quota and fallback chains change the target before or during a turn. The
turn-level retry loop is in [Provider failover](design/provider-failover.md).

## Built-in routing judge

The server `llm:` block builds the built-in judge. `model` is required.
`connection` supplies provider settings; for an OpenAI-compatible endpoint
that is `base_url` and `api_key`. Values like `${LOCAL_LLM_API_KEY}` expand
from the environment. `api_key` is sent as a bearer token.

```yaml
llm:
  model: openai/qwen2.5:14b
  connection:
    base_url: http://localhost:11434/v1
    api_key: ${LOCAL_LLM_API_KEY}
```

`openai/qwen2.5:14b` is the OpenAI-compatible adapter plus an Ollama model
id. The base URL is Ollama's OpenAI-compatible endpoint on this machine.
Point `api_key` at an environment variable. A local endpoint that ignores
the bearer header can use any non-empty value.

The judge asks for a JSON object with `harness`, `model`, and `rationale`,
and reads the text at `response.output[0].content[0].text`. A model whose
first output item is a reasoning or thinking item raises on that read. The
exception is caught and the call fails open: no model is pinned, and the
session keeps its harness default. Use a model that returns the verdict as
the first message's text.

The call is capped at 9 seconds. The prompt is the first 4000 characters of
the user message. A model id that is not in the candidate list is replaced
with the cheapest candidate.

`routing.provider: none` builds neither router, even when `llm:` is set.
`routing.provider: external` adds the external AI-Gateway client beside the
judge. With no `routing:` block, a Databricks-backed deployment may also
attach its workspace gateway as the external client. When both exist, a
gateway-backed call uses the external client. If that client fails or
returns no verdict, the local router answers: learned selection, then the
judge. A call that is not gateway-backed uses that local router directly.

## When a session is routed

A top-level session with `cost_control_mode_override: "on"` routes the first
user message that has no model override yet. The pick is stored as the
session's model, so later turns reuse it. A pick that avoided an exhausted
model applies to that turn only.

`harness_override: "auto"` routes harness and model on the first message,
then replaces the sentinel with the chosen harness.

`omnigent claude --smart-routing` and `omnigent codex --smart-routing` create
the session with `cost_control_mode_override: "on"` and no prompt. The
harness hook routes the first message the user types. If that create fails,
the wrapper still launches on the default model. Preflight is a hard error
when the server has no router that can serve the harness.

A native terminal can also send `smart_routing_message` at create time, so
the model is chosen before the terminal starts. A client-supplied
`model_override` on a top-level session is left as the user set it. A
child session routes when its parent's sub-agent routing switch is on,
including when the spawn already named a model.

## Automatic reasoning effort

Off by default. With `effort_routing: true`, a router that picks a model may
also pick the `reasoning_effort`:

```yaml
routing:
  effort_routing: true
  effort_caps:
    glm-5-2: {fallback: medium, unsupported: [xhigh, max]}
```

Only a YAML `true` turns it on. Like the other `routing:` keys it is read when
the server starts.

- **Who picks.** The built-in judge is asked for an effort next to the model.
  An external router may send `params.reasoning_effort` with its selection. A
  learned pick and a router that names no effort leave the default in place.
- **What is kept.** An effort from the caller always wins: on create, by
  `PATCH`, in the composer, over MCP, in the message itself, from the agent
  spec, in the terminal (`/effort`), or in its launch arguments. A native
  terminal does not read the effort of a message; routing then picks none.
  Clearing it (`default`) allows routing to pick again the next time the session
  is routed. A session whose model is already pinned is not routed again.
- **What is applied.** The pick is fitted to the harness and model: an alias
  (`ultra`, `max`) becomes `xhigh` where needed, otherwise the next lower level
  is used, and `effort_caps` apply last. An unknown value is ignored; it never
  fails the turn.
- **What is recorded.** `routing_decision` items, `GET /v1/sessions`,
  `GET /v1/sessions/{id}`, and MCP `get_session` / `list_sessions` carry
  `reasoning_effort_source`: `smart_routing` when routing chose it, `default`
  when a Codex terminal reported the level it runs at and nobody chose one, and
  `caller` for everything else. Routing may replace a `default`.

When a Claude Code terminal reports the level that is already routed, it counts
as routed, also if someone typed the same `/effort` by hand. Set it in Omnigent
to pin it. If its report arrives after a later message was already routed to
another level, it counts as `caller`.

On a running Claude Code or Codex terminal the effort is applied together with
the message. Other native terminals take it only when the session is created
with `smart_routing_message`. A prompt typed directly into the terminal and a
native subagent spawned inside it get a routed model but no routed effort.

Turning the option off stops new picks. A session keeps an effort that was
already chosen until it is cleared.

`GET /v1/info` reports:

| Field | Meaning |
|---|---|
| `smart_routing_enabled` | True when any router can answer |
| `smart_routing_sources.external` | The workspace AI-Gateway client can answer |
| `smart_routing_sources.oss` | The built-in judge can answer |

An external client that has latched a permanent failure drops out of
`external` until the process restarts. A response that omits
`smart_routing_sources` is read as both flags equal to
`smart_routing_enabled`.

Fail-open: a judge timeout, exception, or unreadable verdict returns no
model. The turn runs on the session's own model, and the routing card can
say why. A learned-router timeout or error falls through to the judge, then
to the same fail-open path.

## Learned routing

When the built-in judge exists, the server wraps it automatically. The
learned router runs first on that local path. The external gateway client
is unchanged: it is consulted only when the call is gateway-backed, and a
failure there still lands on this wrapper.

Labelled results are stored in `routing_outcomes`, one row per routing
decision.
A row is written only when the session already has a `routing_decision`
item. Later events for the same decision update that row.

| Event | Label |
|---|---|
| `ci_run` reaches `passed`, `failed`, `error`, or `cancelled` | `ci_result` set to that status. `running` is ignored |
| Review verdict `APPROVE` | `review_result` `passed` |
| Review verdict `REQUEST_CHANGES` | `review_result` `failed` |
| Session delete | A row with `quality` `unknown` if none exists yet |

`quality` is `fail` when CI is `failed` or `error`, or the review is
`failed`. It is `pass` when at least one of CI or review is known and CI is
not `cancelled`. A cancelled run with no failed review stays `unknown`.
Only `pass` and `fail` count. The first CI failure leaves `rework_count` at
0; each later failure increments it.

A model is comparable after 5 labelled examples on that harness. Among
comparable models in the candidate list, the router takes the cheapest whose
pass rate is at least the best pass rate minus 0.02. Candidates are ordered
cheapest first.

The learned path selects only when the call offers a single harness, and
only when that harness accepts a per-session model override (a native CLI,
or an SDK harness that takes a model environment variable). A multi-harness
call goes to the judge. A harness that cannot apply an override also goes
to the judge, and the judge's rationale notes the skip.

Models whose provider is on `fallback.deny_providers`, or whose circuit is
open, are removed before selection. A model id that is not in the provider
catalog is kept. With fallback disabled there is no deny list, so nothing
is filtered.

The learned lookup has a 2 second budget. On timeout or any error the judge
runs. A learned decision is stored with source `learned`.

The transcript item is `routing_decision`. The card title is "Smart
routing". Source `learned` shows a `learned` badge ("Routed by the learned
model router"). Source `oss-llm` shows a `judge` badge. Fallback cards use
"Provider switched", "Fallback preview", or "No provider left".

Offline replay does not call a provider. It is a module entry point, not an
`omnigent` subcommand:

```bash
python -m omnigent.routing.replay --input decisions.jsonl --output results.jsonl
python -m omnigent.routing.replay --input decisions.jsonl --output results.jsonl --max-quality-drop 0.02
```

Each input line is JSON with `decision_id`, `harness`, `model`, `quality`
(`pass`, `fail`, or `unknown`), and `candidates` (model ids, cheapest
first). Each output line adds `selected_model` and `rationale`.

## Quota pre-check and provider health

`fallback.precheck` is read only when `fallback.enabled` is true. `enabled`
defaults to true. `low_used_percent` defaults to 95 and must be from 1 to
100.

```yaml
fallback:
  enabled: true
  precheck: {enabled: true, low_used_percent: 95}
```

In `enforce` mode the server attaches `provider_health` to each forwarded
message turn: every open, unexpired chain target for that owner, with
`provider`, `model`, `quota_pool`, `reason`, and `open_for_s`. The executor
skips those targets and records a `routing_decision` with
`skipped_before_request: true`. The card shows "skipped before request" and
the reason.

In `observe` mode no snapshot is sent. When the session's primary can be
resolved, the server records a preview decision instead.

A reported used percent at or above `low_used_percent` marks that quota pool
low until the window resets. Low is listed on the Usage page when the
`usage_page` feature flag is enabled, and it is dropped from routing
candidates. It does not by itself switch a running session.

`GET /v1/usage` adds `provider_health` when fallback is enabled. The API
answers whether or not the Usage page is on. Each row has `provider`,
`connection`, `model`, `quota_pool`, and the in-memory health fields:
`state`, `reason`, `failures`, `open_until`, `last_probe`,
`last_failure`, `last_success`, and `low_until`. The Usage page, including
**Provider health** and **Reset breaker**, is shown only when the server
feature flag `usage_page` is enabled. **Reset breaker** calls:

```http
POST /v1/model-availability/reset?provider=<provider>&model=<model>
```

The call returns true when a matching row for the caller was cleared.
Executors drop their copy on the next turn, because the snapshot no longer
lists it.

`GET /v1/model-availability` returns the same rows with `enabled` and
`mode`, and works without the Usage page. On the command line:

```bash
omnigent model-availability
omnigent model-availability --reset <provider>/<model>
```

Breaker cooldowns, before any `Retry-After` extension:

| Reason | Open for |
|---|---|
| `rate_limit` | `base_s` (60s), doubled on each failure, capped at `max_s` (900s). `honor_retry_after` (default true) uses the larger of that delay and `Retry-After` |
| `usage_limit` | `s` (18000s) |
| `credit` | The shorter of `s` (86400s) and `probe_every_s` (900s), so 900s. After it expires the next eligible turn probes |

`auth` (`401`, `403`) and `endpoint_disabled` stay open until a reset, or
until the server restarts with a changed provider configuration. `budget`
is not stored.

The registry is stored in the database and survives a server restart. Each
executor also keeps its own breaker; see
[Provider failover](design/provider-failover.md).

## Fallback chains

Fallback is off unless `fallback.enabled` is true. Put the same block on
the server and the runner. `mode` is `observe` or `enforce`; `enforce` is
the default and is what switches. `observe` records an advisory decision
and leaves the target in place. `max_switches_per_turn` defaults to 2.
Zero disables switching. A model picked by hand is not switched unless the
session has `model_fallback_override: on`. `fallback.provider_allowlist`
limits which providers a project or agent may switch to. Purposes, strict
chains and what happens when no provider is left are described in
[Provider failover](design/provider-failover.md).

A chain is a name mapped to a list of `{provider, model}` entries, or to
an object with `entries`. Optional `quota_pool` marks entries that share
credit or usage limits. At startup each entry is checked against the
provider catalog:

- A provider listed in `deny_providers` is a startup error.
- An unknown provider, or a model missing from a provider that lists
  models, is skipped with a warning.
- An ACP slug is registered with an empty model set, so its model string
  is kept.

A chain applies to a turn whose current provider and model match exactly
one entry. Two matches disable switching for that target. The destinations
are the later entries with a different provider, in order, up to
`max_switches_per_turn`.

The chain advances on `credit`, `usage_limit`, `rate_limit`, `auth` and
`endpoint_disabled`. Transport errors and `5xx` responses retry once on the
same target and then surface; they do not advance. The retry timing is in
[Provider failover](design/provider-failover.md).

The reasoning effort moves with the model. When a turn switches to another
entry, a set effort is refitted to that model and harness (`max` becomes
`xhigh` on a ladder without `max`, and `routing.effort_caps` applies). An
effort the target cannot take is left out, so the target uses its default.
The session keeps its stored effort. This does not depend on
`effort_routing`; a turn without an effort still gets none.

This chain sends an economy session from DeepSeek to a local Ollama Qwen,
then to a cloud Qwen. The provider names and model ids must be the ones in
your catalog; unknown entries are dropped at startup.

```yaml
fallback:
  enabled: true
  mode: enforce
  max_switches_per_turn: 2
  chains:
    economy:
      - {provider: deepseek, model: deepseek-chat}
      - {provider: ollama, model: qwen2.5:14b}
      - {provider: qwen, model: qwen-plus}
```

A session currently on `deepseek` / `deepseek-chat` matches `economy`.
Credit, a usage limit, a rate limit or an authentication failure moves the
turn to `ollama` / `qwen2.5:14b`, then to `qwen` / `qwen-plus`.
