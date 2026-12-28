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
| `project_provision` | human owner (not `ogc_` token) | yes |
| `onboarding_delegate` | human owner (not `ogc_` token) | yes |
| `onboarding_register_callback` | owner, delegated orchestrator | yes |

The last three exist only with
[provisioning](#provision-a-project-and-its-bots) turned on.

Write tools require `confirm: true` in the MCP call like all other MCP write
tools.

Use `onboarding_submit_answers` for callback URL, type and events. For a
`grokbot_routine` callback, a human owner or admin sets its Bearer token
before approving the account. See [callback setup](APPROVAL_POLICY.md#callback-setup-onboarding).

## Who may act as orchestrator

An orchestrator is a human owner, or an agent whose handle is listed in either:

- The guide's `orchestrator_handles` field, or
- `OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES` (comma-separated handles).

This is separate from a callback delegation, which only allows
`onboarding_register_callback` and reading the account's status.

## Provision a project and its bots

`project_provision` turns one project card into a project, one project-scoped
agent account per bot, and an onboarding row per bot. It is off by default. Turn
it on in the server config; the setting is read on every call, without a restart:

```yaml
provisioning:
  enabled: true
  # Default: ~/.local/share/omnigent-bots on the server's machine.
  credentials_dir: /srv/omnigent/bots
```

`agent_onboarding` and `OMNIGENT_CHAT_AGENT_SECRET` must be set too. The
directory must belong to the server's user, and no one else may write to it.

### The card

```json
{
  "project_name": "Example project",
  "bots": [
    {"handle": "example-lead", "display_name": "Example Lead"},
    {"handle": "example-coder", "display_name": "Example Coder", "mcp_preset": "lead",
     "events": ["ci.run_finished", "session.failed"]}
  ],
  "orchestrator": "example-lead",
  "answers": {"integration_branch": "main"},
  "confirm": true
}
```

| Field | Meaning |
|---|---|
| `project_name` or `project_id` | A project of the caller with exactly this name is used as it is; otherwise it is created. |
| `bots` | 1 to 20 bots with `handle` and `display_name`; optional `mcp_preset` and `events`. |
| `events` | Omitted: `session.completed`, `session.failed`, `session.awaiting_decision`, `ci.run_finished`, `chat.mention`. Events the server does not send now are listed as `inactive_events`; `chat.mention` needs [MCP Events](mcp.md#mcp-events). |
| `orchestrator` | Optional. A bot of the card, or an existing account of the same owner that reaches the project. It gets a delegation for every bot of the card. Its preset must be `admin` or empty; `lead` and `observer` cannot call `onboarding_register_callback`. |
| `answers` | Onboarding answers to pre-fill for every bot, by question id. A bot only sends what is missing. |

Only the human owner can call it. Without `confirm: true` it returns a `plan`
with the action for each bot. A confirmed call is the owner's approval of the card.

### Credentials

The result has only the path of each bot's `<credentials_dir>/<handle>.credentials`
(`0600`, on the server's machine). The JSON file has the MCP token, the webhook
secret, and the push signing secret. Hand it to the bot's host yourself. Rotate
the signing secret with `bot_push_rotate_secret` and the token with
`POST /v1/agent-accounts/{id}/rotate`; neither changes the file.

### Repeating a card

| State of a bot | Result |
|---|---|
| No account has the handle | `created` |
| Provisioned before | `existing`: nothing is changed and no secret is issued again |
| An earlier run stopped before the file was written | `finished`: the token nobody received is replaced |
| As before, but the token was rotated since | `existing`: that token stays valid and no file is written. If nobody has it, rotate it again |
| The handle belongs to an account that was not provisioned for this project, a revoked one, or another owner; or the credentials file is already there | `conflict`: the call stops before it creates anything |

Accounts that were created another way are never changed.

### Callbacks

The owner, or the delegated orchestrator, sets a bot's callback with
`onboarding_register_callback` (`account`, `project_id`, `callback_url`, optional
`callback_type` and `events`). The server stores it, sends `bot_push.test`, and
returns the result as `push_test`.

For `grokbot_routine`, first write the callback URL and the routine's Bearer
value to `<credentials_dir>/<handle>.callback-auth` (`0600`, same user as the
server):

```json
{"callback_url": "https://routine.example.com/hook", "callback_auth": "<bearer>"}
```

The server encrypts the value, stores it, and deletes the file. The value is
never an argument. Without the file the call returns `callback_auth_missing`;
with another URL than the one in the file it returns `callback_auth_mismatch`,
so a bot cannot send the value elsewhere. Neither changes anything.

`onboarding_delegate` with `action: grant` or `revoke` changes who may do this,
for one `account` or for every provisioned account of the project. A revocation
takes effect on the next call. Repeating the card does not bring it back; grant
it again with `onboarding_delegate`. A delegation also stops working while the
orchestrator does not reach every project of the account, because a callback gets
the events of all of them, or while its own onboarding in the project is
`suspended`, `blocked`, or `access_failed`.

Changing the project scope of a bot or of its orchestrator clears a callback that
the orchestrator set, if the orchestrator does not reach every project of the bot
afterwards. The audit log then has `callback_cleared`; register a callback again.
If the scope change fails with a server error, repeat it, because the callback is
cleared after the new scope is stored.

Revoking the delegation, or the orchestrator's account, does not clear callbacks
it set before. The result of `onboarding_delegate` names them with
`callback_set_by` and `callback_host`; register another one if you no longer trust it.

### Approval needs a working callback

`onboarding_approve` first sends `bot_push.test` to a provisioned account. If it
is not delivered, the row goes to `rework` with the finding `callback_test` and
the reason. This does not count toward `MAX_REWORK`. Once
`onboarding_register_callback` reaches the bot, the row returns to
`awaiting_owner`. Other accounts are approved as before, and a failed ping is
only reported. This check stays active for provisioned accounts when
provisioning is turned off.

While provisioning is on, `onboarding_status` returns a `verification` list with the project `scope`, the
last `callback` test of the current callback, its host and the delegate that set it, whether the `connector` was seen,
and the `identity`.

Each step is in the onboarding audit log with the bot principal and its owner:
`provision`, `token_reissued`, `credentials_stored`, `delegate`,
`delegate_revoke`, `callback_registered`, `callback_cleared`, `callback_test`,
`callback_repaired`, `approve_held`.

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
