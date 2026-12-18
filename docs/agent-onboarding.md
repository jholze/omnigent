# MCP agent onboarding

Agent onboarding is a guided questionnaire that a new agent account completes
before its write-capable MCP tools are enabled for a project. The owner
reviews the answers and approves or rejects. Until a project's onboarding row
is `active`, write-capable MCP tools for that project are refused. Read-only
tools (`onboarding_get_guide`, `onboarding_status`) and `chat_*` tools are
unaffected.

Agent accounts with no onboarding row for a project are not gated, so
existing accounts keep working until `onboarding_start` or
`onboarding_import` is called for them.

## Enable

```bash
export OMNIGENT_FEATURES=agent_onboarding
```

The flag is read at startup; a restart is needed to toggle it.

## Onboarding states

| State | Meaning |
|---|---|
| `invited` | Row opened; agent has not started yet |
| `submitted` | Agent submitted answers; awaiting review |
| `awaiting_owner` | Reviewer passed; awaiting owner approval |
| `rework` | Reviewer returned answers for revision |
| `blocked` | Third consecutive `rework`; agent cannot retry |
| `active` | Owner approved; write tools enabled for this project |
| `refresh_required` | Guide changed; agent must re-answer delta questions |
| `suspended` | Orchestrator called `onboarding_suspend`; write tools blocked, owner notice recorded |
| `access_failed` | Orchestrator verdict `ACCESS_FAILED` (`onboarding_review`) |

After 3 consecutive `rework` decisions (`MAX_REWORK = 3`) the row is set to
`blocked`.

## Tools

| Tool | Readable by | Writes |
|---|---|---|
| `onboarding_get_guide` | agent, owner | no |
| `onboarding_status` | agent, owner | no |
| `onboarding_start` | agent | yes |
| `onboarding_submit_answers` | agent | yes |
| `onboarding_review` | orchestrator | yes |
| `onboarding_approve` | human owner or admin (not `ogc_` token) | yes |
| `onboarding_suspend` | orchestrator | yes |
| `onboarding_reset` | orchestrator | yes |
| `onboarding_import` | orchestrator | yes |

Write tools require `confirm: true` in the MCP call like all other MCP write
tools.

Use `onboarding_submit_answers` for callback URL, type and events. For a
`grokbot_routine` callback, a human owner or admin sets its Bearer token
before approving the account. See [callback setup](APPROVAL_POLICY.md#callback-setup-onboarding).

## Who may act as orchestrator

An orchestrator is a human owner, or an agent whose handle is listed in either:

- The guide's `orchestrator_handles` field, or
- `OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES` (comma-separated handles).

## Guide lookup order

For each project id, guides resolve from (`agent_onboarding_guide.py`):

1. `$OMNIGENT_ONBOARDING_GUIDES_DIR/<project_id>.yaml` — when that
   directory is set.
2. `~/dev/omnigent-agents/<project_id>/onboarding.yaml` — when that file
   exists.
3. The bundled default: `omnigent/resources/onboarding/default.yaml`.

The guide's hash is its SHA-256. An edit to a guide moves active bots to
`refresh_required`, and they must re-answer the delta questions before their
write access is restored.

## Environment variables

| Variable | Meaning |
|---|---|
| `OMNIGENT_FEATURES=agent_onboarding` | Enable the feature |
| `OMNIGENT_ONBOARDING_GUIDES_DIR` | Directory of `<project_id>.yaml` guides |
| `OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES` | Comma-separated handles that may act as orchestrator in addition to those in the guide |
| `OMNIGENT_ONBOARDING_ALLOW_CLOCK` | Allow callers to pass `now_us` for testing (default: off) |

## Host offline

When the host store reports `offline`, the status stays `invited` and
`create_session` without an explicit `host_id` is refused. When the host
store is unavailable the status reports `unknown` and nothing is blocked.

## Bot push and callback setup

Onboarding uses the same bot-push infrastructure as the approval policy for
delivering review requests and decisions. See
[docs/APPROVAL_POLICY.md](APPROVAL_POLICY.md#callback-setup-onboarding).
