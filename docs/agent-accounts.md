# Agent accounts

An agent account is a bot identity that can call `/v1` and `/mcp` routes with
its own token, without a human login. Use it to give an external automation
(a nightly script, a CI bot, another agent) a stable identity and audit trail
separate from any human account.

Agent accounts require `OMNIGENT_CHAT_AGENT_SECRET` to be set on the server.
The secret is a 32+ byte random key used to HMAC-sign issued tokens.

```bash
export OMNIGENT_CHAT_AGENT_SECRET="$(openssl rand -hex 32)"
```

## Create an account

### Via the admin CLI (server machine only)

```bash
omnigent admin agent-account create \
  --owner <human-account-id> \
  --handle grokbot \
  --display-name "Grok Bot" \
  [--webhook-url https://bot.example.com/omnigent/webhook] \
  [--project-id <project-id>] \
  [--plist ~/Library/LaunchAgents/ai.omnigent.server.plist]
```

The token and webhook signing secret are written to a new `0600` file (never
to stdout). The plist option reads `OMNIGENT_CHAT_AGENT_SECRET`,
`OMNIGENT_AGENT_ACCOUNT_LIMIT`, and `--database-uri` from the server's
launchd plist; the plist must be `chmod 600`.

### Via the REST API (`/v1/agent-accounts`)

```bash
curl -X POST https://<server>/v1/agent-accounts \
  -H "Authorization: Bearer <human-token>" \
  -H "Content-Type: application/json" \
  -d '{"handle":"grokbot","display_name":"Grok Bot"}'
```

Required fields: `handle`, `display_name`. Optional: `webhook_url`,
`project_id` (project scope; see below).

### List and revoke

```bash
# CLI
omnigent admin agent-account list [--plist <plist>]
omnigent admin agent-account revoke <account-id> [--plist <plist>]

# REST
GET  /v1/agent-accounts          # list yours
DELETE /v1/agent-accounts/<id>   # revoke
```

## Project scope

An agent account created with `--project-id` (or `project_id` in the REST
body) can only call routes for that project's sessions and resources. It
cannot create sessions outside the project and cannot touch agent accounts or
projects. Any attempt returns `403 out_of_scope`. A project-scoped account
is audited in the same `admin-audit.jsonl` file.

## Rate limits

| Variable | Default | Meaning |
|---|---|---|
| `OMNIGENT_AGENT_ACCOUNT_LIMIT` | (none) | Maximum agent accounts per owner |
| `OMNIGENT_AGENT_MCP_RPM` | 120 | MCP + `/v1/chat/*` requests per account per minute |
| `OMNIGENT_AGENT_CHAT_POST_RPM` | 30 | Chat posts per account per channel per minute |
| `OMNIGENT_BOT_SESSION_QUOTA` | (none) | Sessions an account may start per 24 hours |

Limits are per process and use in-process sliding windows.

## Audit trail

Every `omnigent admin` create/revoke action appends a JSON line to
`<data_dir>/admin-audit.jsonl` (mode `0600`). Fields: `action`, `account_id`,
`owner`, `os_user`, `outcome`. The raw token and webhook secret are never
logged.

REST-path agent actions are recorded via `omnigent/server/agent_action_audit.py`.

## Using an agent account token

Pass the issued token as a `Bearer` header:

```bash
curl https://<server>/mcp \
  -H "Authorization: Bearer ogc_<token>" \
  -H "Content-Type: application/json" \
  -d '{"method":"tools/list","id":1}'
```

An account acts with its owner's permissions. Access to routes outside its
project scope is denied with `403`.

## MCP onboarding integration

If the server has `agent_onboarding` enabled, a new account receives an
onboarding sequence delivered through the MCP endpoint (see the
`onboarding_*` tools in [docs/mcp.md](mcp.md)). The account cannot use
write-capable tools until its onboarding is approved by the owner.
