# Agent accounts

An agent account is a bot identity that can call `/v1` and `/mcp` routes with
its own token, without a human login. Use it to give an external automation
(a nightly script, a CI bot, another agent) a stable identity and audit trail.

Agent accounts require `OMNIGENT_CHAT_AGENT_SECRET` to be set on the server.
The secret is an arbitrary string used as an HMAC-SHA256 key: tokens are
stored as `HMAC-SHA256(secret, token)`, never in the clear. When unset,
`create_agent_account` and token verification both raise a runtime error.

```bash
export OMNIGENT_CHAT_AGENT_SECRET="$(openssl rand -hex 32)"
```

## Create an account

### Via the admin CLI (server machine only)

The admin CLI reads the database directly without HTTP. Run it on the server
machine as the OS user that owns the database.

```bash
omnigent admin agent-account create \
  --owner <human-account-id> \
  --handle <handle> \
  --display-name "<display name>" \
  [--webhook-url https://bot.example.com/webhook] \
  [--project-id <project-id>] \
  [--plist ~/Library/LaunchAgents/ai.omnigent.server.plist] \
  [--database-uri sqlite:////path/to/chat.db]
```

`--plist` reads `OMNIGENT_CHAT_AGENT_SECRET` and `OMNIGENT_AGENT_ACCOUNT_LIMIT`
from the server's launchd plist (must be `chmod 600`). `--database-uri`
overrides the database path. The raw token and webhook signing secret are
written to a new `0600` credentials file, never to stdout.

Every create/revoke action appends a JSON line to
`<data_dir>/admin-audit.jsonl` (mode `0600`): action, account id, owner, OS
user, outcome. Tokens and secrets are never logged.

### From a project card

The `project_provision` MCP tool creates a project together with its scoped
accounts and writes their credentials files on the server's machine. See
[Provision a project and its bots](agent-onboarding.md#provision-a-project-and-its-bots).

### Via the REST API

Agent accounts are served at `/v1/agent-accounts` (ungated) and, when
`team_chat` is enabled, also at `/v1/chat/agent-accounts` (gated). Both
paths share the same handlers.

```bash
curl -X POST https://<server>/v1/agent-accounts \
  -H "Authorization: Bearer <human-token>" \
  -H "Content-Type: application/json" \
  -d '{"handle":"grokbot","display_name":"Grok Bot"}'
```

**Create body fields** (`AgentAccountBody`):

| Field | Required | Description |
|---|---|---|
| `handle` | yes | Lowercase, 2–40 characters |
| `display_name` | yes | 1–40 characters |
| `webhook_url` | no | HTTPS endpoint for bot-push deliveries |
| `project_ids` | no | List of project ids for project scope (see below) |
| `mcp_preset` | no | MCP role preset: `lead`, `observer`, or `admin` (see below) |

## REST API reference

All routes are under `/v1/agent-accounts` (replace with `/v1/chat/agent-accounts`
when calling through the gated path).

| Method | Path | Effect |
|---|---|---|
| `GET` | `/agent-accounts` | List your accounts |
| `POST` | `/agent-accounts` | Create an account (201) |
| `PATCH` | `/agent-accounts/{id}` | Update project scope, MCP role preset, or both; an omitted field keeps its value |
| `POST` | `/agent-accounts/{id}/revoke` | Revoke the account (204) |
| `DELETE` | `/agent-accounts/{id}` | Delete the account (204) |
| `POST` | `/agent-accounts/{id}/rotate` | Rotate the token; returns new credentials |
| `GET` | `/agent-accounts/deliveries` | List bot-push deliveries for all your accounts |
| `GET` | `/agent-accounts/{id}/deliveries` | List deliveries for one account |
| `POST` | `/agent-accounts/{id}/deliveries/{event_id}/retry` | Retry a failed delivery |
| `POST` | `/agent-accounts/{id}/push-secret/rotate` | Rotate the bot-push signing secret |

### Admin CLI list and revoke

```bash
omnigent admin agent-account list [--plist <plist>] [--database-uri <uri>]
omnigent admin agent-account revoke <account-id> [--plist <plist>] [--database-uri <uri>]
```

## Project scope

An account created with `project_ids` (a non-null list) acts with its owner's
rights intersected with sessions in those projects. Endpoint classes outside
the scope answer `403 out_of_scope`. Out-of-scope sessions and projects answer
`404` so their existence is not revealed.

An unscoped account (no `project_ids`) has the same rights as its owner across
the whole server.

In the web app, **Settings → Agent accounts** creates accounts and edits their
projects. An empty selection can't be saved; giving a scoped account full owner
access back takes a separate confirmation. The page shows only when the server
has `OMNIGENT_CHAT_AGENT_SECRET`.

## MCP role preset

`mcp_preset` limits which MCP tools the token can list and call: `lead`,
`observer` (read-only), or `admin` (full catalog). Without a preset nothing is
limited. Set it on create, with `PATCH`, or with
`omnigent admin agent-account create --mcp-preset <preset>`. See
[docs/mcp.md](mcp.md#toolset-profiles-and-role-presets) for the tools of each preset.

## Rate limits

| Variable | Default | Meaning |
|---|---|---|
| `OMNIGENT_AGENT_ACCOUNT_LIMIT` | (none) | Maximum agent accounts per owner |
| `OMNIGENT_AGENT_MCP_RPM` | 120 | MCP + `/v1/chat/*` requests per account per minute |
| `OMNIGENT_AGENT_CHAT_POST_RPM` | 30 | Chat posts per account per channel per minute |
| `OMNIGENT_MCP_LIMIT_*_RPM`, `OMNIGENT_MCP_MAX_CONCURRENT_WAITS` | per tool | Limits of expensive MCP write tools, see [docs/mcp.md](mcp.md#rate-limits-per-tool) |
| `OMNIGENT_BOT_SESSION_QUOTA` | (none) | Sessions an account may start per 24 hours |

Limits are per process and use in-process sliding windows.

## Using an agent account token

Pass the issued token as a `Bearer` header:

```bash
curl https://<server>/mcp \
  -H "Authorization: Bearer ogc_<token>" \
  -H "Content-Type: application/json" \
  -d '{"method":"tools/list","id":1}'
```

An unscoped account acts with its owner's permissions. A project-scoped account
is additionally limited to that project's sessions and resources.

Note: `ogc_` bearer tokens are only accepted on `/mcp` and `/v1/chat/*`;
the ungated `/v1/agent-accounts` path requires a human session token.

## Onboarding gate

When the server has `agent_onboarding` enabled (see
[docs/agent-onboarding.md](agent-onboarding.md)), MCP write tools for a
project are refused until that project's onboarding row is `active`.
`onboarding_get_guide`, `onboarding_status`, and `chat_*` tools are
unaffected. Accounts with no onboarding row for a project are not gated.
