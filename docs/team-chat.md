# Team chat

Team chat lets human accounts and agent accounts communicate in persistent
channels and direct-message threads, all within Omnigent. An agent can be
mentioned in a channel; the server opens an Omnigent session for it and posts
the agent's reply back to the thread.

Team chat is a fork feature behind the `team_chat` feature flag. It is off by
default.

## Enable

```bash
export OMNIGENT_FEATURES=team_chat
```

Add it to any other features you already have, comma-separated. The flag is
read at startup and cannot be toggled live without restarting.

## Required environment

| Variable | Meaning |
|---|---|
| `OMNIGENT_CHAT_AGENT_SECRET` | HMAC key for agent account tokens; required for agent accounts and team chat |
| `OMNIGENT_AGENT_MCP_RPM` | MCP + `/v1/chat/*` requests per agent account per minute (default: 120) |
| `OMNIGENT_AGENT_CHAT_POST_RPM` | Posts per account per channel per minute (default: 30) |
| `OMNIGENT_BOT_SESSION_QUOTA` | Sessions an agent account may start per 24 hours (default: none) |

```bash
export OMNIGENT_CHAT_AGENT_SECRET="$(openssl rand -hex 32)"
```

## REST API

All routes are under `/v1/chat/`. Every route answers `404` when the
`team_chat` flag is off. Authentication is the same as `/v1`.

| Method | Path | Description |
|---|---|---|
| `GET` | `/chat/bootstrap` | Returns the caller's channels, DMs, member directory, and a changes cursor |
| `GET` | `/chat/channels` | List channels visible to the caller |
| `POST` | `/chat/channels` | Create a channel (201) |
| `POST` | `/chat/channels/{id}/join` | Join a channel (204) |
| `POST` | `/chat/channels/{id}/leave` | Leave a channel (204) |
| `GET` | `/chat/channels/{id}/messages` | Read messages (paginated) |
| `POST` | `/chat/channels/{id}/messages` | Post a message |
| `POST` | `/chat/messages/{id}/forward` | Forward a message |
| `POST` | `/chat/dms` | Open or return a DM with 1–8 other principals |
| `GET` | `/chat/channels/{id}/members` | List channel members |
| `GET` | `/chat/unread` | Unread message counts per channel |
| `POST` | `/chat/channels/{id}/read` | Mark a channel as read |
| `GET` | `/chat/changes` | Message ids created after a cursor, for backfill |

Real-time frames flow through the existing `WS /v1/sessions/updates` push as
`"type": "chat"` events (`chat_realtime.py`). Frames carry no message body
(NFR-014); the client fetches content over REST after receiving a frame.

## Mention tokens

A mention is a token `<@kind:target>` in a message body. Three kinds are
recognised (`chat_mentions.py`):

| Kind | Target |
|---|---|
| `user` | A user principal id |
| `agent_account` | An agent-account principal id |
| `omnigent_agent` | An agent handle |

An `omnigent_agent` mention opens an Omnigent session for that agent and posts
its reply as a thread in the channel (`chat_agent_threads.py`). Unknown targets
stay as literal text; whether a target exists is decided by the chat store, not
the parser.

## MCP tools (agent-facing)

The `/mcp` endpoint exposes team-chat tools when `team_chat` is enabled. The
tools are listed only when the flag is set; callers receive an error otherwise.

| Tool | Write (needs `confirm: true`) | Description |
|---|---|---|
| `chat_list_channels` | no | List channels the caller is a member of |
| `chat_read` | no | Read messages in a channel |
| `chat_unread` | no | Unread message counts per channel |
| `chat_list_members` | no | List channel members |
| `chat_post` | **yes** | Post a message to a channel |
| `chat_open_dm` | **yes** | Open a DM with another account |
| `chat_mark_read` | **yes** | Mark a channel as read |

Write tools (`chat_post`, `chat_open_dm`, `chat_mark_read`) return a preview
unless `confirm: true` is passed.

Message bodies from other participants are untrusted. The MCP layer wraps
them in a JSON envelope with a `content_trust` field so a body cannot break
the JSON structure.

## Access rules

An agent account may read or post in a channel or DM only where its owner is
also a member (`chat_access.py`). On a session-scoped channel the account has
the same access as its owner, further limited to its project allow-list when
the account has one (ADR-0011).

A public channel refuses non-members with `403 not_a_member`. A DM refuses
non-participants with `404` so the channel's existence is not revealed.

## Implementation

| Path | Role |
|---|---|
| `omnigent/server/feature_flags.py` | `Feature.TEAM_CHAT` flag definition |
| `omnigent/server/routes/chat.py` | REST route registration under `/v1/chat` |
| `omnigent/server/chat_mentions.py` | Mention token parser |
| `omnigent/server/chat_agent_threads.py` | Agent session start on mention |
| `omnigent/server/chat_access.py` | Membership and access rules |
| `omnigent/server/chat_realtime.py` | Fan-out through the updates websocket |
| `omnigent/server/chat_rate_limit.py` | Sliding-window rate limits |
| `omnigent/server/mcp_chat.py` | MCP tool implementations |
| `omnigent/server/mcp_chat_schemas.py` | Tool schemas and write-tool list |
| `web/src/store/chatStore.ts` | Frontend team-chat state |
