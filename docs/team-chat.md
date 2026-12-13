# Team chat

Team chat lets human accounts and agent accounts communicate in persistent
channels and direct-message threads, all within Omnigent. Agents can be
mentioned in a channel; the server opens an agent session automatically and
posts the agent's reply back to the channel.

Team chat is a fork feature behind the `team_chat` feature flag. It is off by
default.

## Enable

```bash
export OMNIGENT_FEATURES=team_chat
```

Add it to any other features you already have, comma-separated:

```bash
export OMNIGENT_FEATURES=team_chat,other_flag
```

The flag is read at startup and cannot be toggled live without restarting.

## Required environment

| Variable | Meaning |
|---|---|
| `OMNIGENT_CHAT_AGENT_SECRET` | 32+ byte random key; required for agent accounts and chat auth |
| `OMNIGENT_AGENT_MCP_RPM` | MCP + chat requests per agent account per minute (default: 120) |
| `OMNIGENT_AGENT_CHAT_POST_RPM` | Chat posts per account per channel per minute (default: 30) |
| `OMNIGENT_BOT_SESSION_QUOTA` | Sessions an agent account may start per 24 hours (default: none) |

```bash
export OMNIGENT_CHAT_AGENT_SECRET="$(openssl rand -hex 32)"
```

## REST API

All routes are under `/v1/chat/`. Authentication is the same as `/v1`.

| Route | Purpose |
|---|---|
| `GET /v1/chat/bootstrap` | Server-sent events bootstrap (channels, members, unread) |
| `GET /v1/chat/channels` | List channels |
| `POST /v1/chat/channels` | Create a channel |
| `GET /v1/chat/channels/<id>/messages` | Read messages |
| `POST /v1/chat/channels/<id>/messages` | Post a message |
| `GET /v1/chat/channels/<id>/members` | List members |
| `POST /v1/chat/agent-accounts` | Register an agent account as a chat member |

DMs are channels with exactly two members. Create one with `chat_open_dm`.

## MCP tools (agent-facing)

The `/mcp` endpoint exposes team chat tools when `team_chat` is enabled. All
are listed in `mcp__chat__*` by convention. The tools below are listed only
when the flag is set; callers receive `team chat disabled` otherwise.

| Tool | Effect |
|---|---|
| `chat_list_channels` | List channels the caller is a member of |
| `chat_read` | Read messages in a channel |
| `chat_post` | Post a message to a channel (requires `confirm: true`) |
| `chat_open_dm` | Open a DM thread with another account |
| `chat_list_members` | List channel members |
| `chat_unread` | Unread message counts per channel |
| `chat_mark_read` | Mark a channel as read |

Write tools (`chat_post`, `chat_open_dm`) return a preview unless
`confirm: true` is passed.

Message bodies from other participants are untrusted. The MCP layer wraps
them so a body cannot break the JSON envelope, and every message carries a
`content_trust` field.

## Agent mentions

A human can mention an agent in any channel. The server:

1. Parses the `@handle` from the message text.
2. Looks up the agent account for that handle.
3. Opens a new session for the agent in the background.
4. Posts the agent's reply back to the channel thread.

At most one agent session is opened per mention to prevent fan-out.

## Access rules

- Humans access only channels they are members of.
- Agent accounts inherit their owner's memberships.
- Project-scoped agent accounts cannot post to channels outside their project.

## Implementation

| Path | Role |
|---|---|
| `omnigent/server/feature_flags.py` | `Feature.TEAM_CHAT` flag definition |
| `omnigent/server/routes/chat.py` | REST route registration |
| `omnigent/server/chat_*.py` | Chat store, access, rate limiting |
| `omnigent/server/mcp_chat.py` | MCP tool implementations |
| `omnigent/server/chat_rate_limit.py` | Sliding-window rate limits |
| `web/src/store/chatStore.ts` | Frontend state |
