# Fork features (jholze/omnigent)

This index covers every user- and operator-visible feature the fork adds on
top of upstream omnigent-ai/omnigent v0.25.0 (commit `19841e2118`). Details
live on the linked pages; this page is a lookup table, not a guide.

Nothing here is targeted upstream. The fork carries all features below across
every upstream sync.

---

See the [upstream drift audit](fork/upstream-drift-audit.md) for sync dispositions and follow-up checks. Last reconciled against upstream `6421b934fa` on 2026-12-19; every feature below is KEEP or ADAPT, with no RETIRE, except the items listed in the audit.

## Feature index

### Deployment and repo workflow

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Fork repo workflow | Upstream sync, local deploy and wheel rollback (`--rollback <sha>`) for system LaunchDaemons (SIGTERM and KeepAlive) and GUI LaunchAgents (kickstart), GUI-only layout rollback (`--rollback-mode <backup-dir>`), PR path, label automation (`labels.json`, `sync_labels.py`, `auto_label.py`), draft releases (`release-draft.sh`) | `scripts/fork/` | [docs/fork-workflow.md](fork-workflow.md) |
| Fork CI | `fork-ci.yml`: Python lint, Pytest (SQLite), Web, E2E UI (non-blocking) on two self-hosted Apple Silicon Mac runners; `fork-ci-linux.yml`: Linux pytest groups on GitHub-hosted `ubuntu-24.04`; both skip drafts | `.github/workflows/fork-ci.yml`, `.github/workflows/fork-ci-linux.yml` | [docs/fork-workflow.md](fork-workflow.md#2-pr-path), [.github/fork/README.md](../.github/fork/README.md) |
| Upstream-only workflows guard | Preserve on upstream syncs: every job in `ui-preview-build.yml` runs only when `github.repository == 'omnigent-ai/omnigent'`, keeping the existing gate conditions; `docs-leftovers.yml` already has the same upstream guard | `.github/workflows/ui-preview-build.yml`, `.github/workflows/docs-leftovers.yml` | [docs/fork-workflow.md](fork-workflow.md#1-upstream-sync) |
| Public base URL | Canonical origin for manager-webhook links and other server-generated URLs; must be an `http(s)` URL with a host, no credentials, no query or fragment | `OMNIGENT_PUBLIC_BASE_URL` or `public_base_url` in server config | [docs/manager-webhook.md](manager-webhook.md) |

### Agent orchestration

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| CI runs in sessions | `omnigent ci run` streams test-suite progress into the session via `OMNIGENT_CI_EVENTS` (events file path set by the runner for the pytest plugin); composer chip, popover, agent wake-up | `--name`, `--detach`, `--notify/--no-notify`, `--log`, `--server` | [docs/ci-runs.md](ci-runs.md) |
| GitHub Actions status | Session strip, push cards with superseded commits, failed-step log excerpts, sidebar overview with runners and queue, session-list badges; `GET /v1/ci/status` and `session_github_read` action `ci` | `OMNIGENT_FEATURES=ci_status` (off by default), `OMNIGENT_CI_REQUIRED_CHECKS` | [docs/ci-status.md](ci-status.md) |
| Stall watchdog | Server marks a silent turn stalled after `OMNIGENT_STALL_AFTER_S` s and auto-interrupts after `OMNIGENT_STALL_INTERRUPT_AFTER_S` s when input is buffered; at most once per 30 min; open elicitations are left alone | `OMNIGENT_STALL_AFTER_S` (default 300), `OMNIGENT_STALL_INTERRUPT_AFTER_S` (default 600), `OMNIGENT_STALL_AUTO_INTERRUPT` (default on) | [docs/mcp.md — Stall detection](mcp.md#stall-detection) |
| Chrome DevTools MCP | Pinned, headless, per-session isolated `chrome-devtools` MCP server plus its official skills, on by default for agents with unsandboxed OS access; Chrome starts on the first browser tool call | `tool_groups.chrome_devtools`, `chrome_devtools_mcp` in `.omnigent/config.yaml`, `OMNIGENT_CHROME_DEVTOOLS_MCP` | [docs/chrome-devtools-mcp.md](chrome-devtools-mcp.md) |
| Sub-agent additions | `create_session` accepts `parent_session_id` to nest a child; result queued in parent inbox; `sys_session_archive` archives the caller's own ended children; `sys_session_answer_child` answers a child's pending elicitation | — | [docs/mcp.md — Sub-agent additions](mcp.md#sub-agent-additions-fork) |
| Session worktree guard | `create_session` creates or binds a git worktree; with `session_worktree_default` every session created without `git` in a git checkout gets its own worktree and children share their parent's; `block_working_dir_changes` policy blocks stray worktrees | `git` / `no_worktree` on MCP `create_session`, `--no-worktree` on `omnigent session create`, `OMNIGENT_FEATURES=session_worktree_default`, `block_worktree: true` on the policy | [docs/mcp.md — Git worktrees](mcp.md#git-worktrees-and-create_session), [docs/POLICIES.md](POLICIES.md#block_working_dir_changes) |

### MCP endpoint extensions

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Automation tools | `automation_create/list/get/update/delete/run_now/runs_list` over `/v1/scheduled-tasks`; listed only when `/v1/scheduled-tasks` is mounted and enabled for the caller | (requires automations enabled on the server) | [docs/mcp.md](mcp.md) |
| Session nesting | `parent_session_id` on `create_session`; result queued in parent inbox | — | [docs/mcp.md](mcp.md#sub-agent-additions-fork) |
| Progress streaming | `send_message` with `wait: true` sends `notifications/progress` over SSE until the turn ends, then the result; messages have only status, seconds, and counters | `Accept: text/event-stream` plus `_meta.progressToken` on the call | [docs/mcp.md](mcp.md#progress-while-send_message-waits) |
| Agent feedback | Records failed and never-confirmed `/mcp` calls and `send_feedback` reports locally, lets in-session agents report with `sys_send_feedback` and an `intent` on `sys_*` tools, and gives each owner a weekly digest with fix hints (Space and Inbox card, `feedback_digest`, `GET /v1/mcp-feedback/digest`) | `OMNIGENT_FEATURES=mcp_feedback` (off by default) | [docs/mcp.md](mcp.md#agent-feedback) |
| Stall field | `list_sessions` rows include `stalled` boolean | — | [docs/mcp.md](mcp.md#stall-detection) |

### Agent accounts and admin

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Agent accounts | Bot identities with their own HMAC-signed tokens; project scope (out-of-scope endpoint classes → 403, out-of-scope sessions/projects → 404); MCP role presets (`lead`, `observer`, `admin`); rate limits; audit log | `OMNIGENT_CHAT_AGENT_SECRET`, `OMNIGENT_AGENT_ACCOUNT_LIMIT`, `OMNIGENT_AGENT_MCP_RPM`, `OMNIGENT_BOT_SESSION_QUOTA` | [docs/agent-accounts.md](agent-accounts.md) |
| Admin CLI | `omnigent admin agent-account create\|list\|revoke` without HTTP, reads DB directly | `OMNIGENT_CHAT_AGENT_SECRET`, `OMNIGENT_AGENT_ACCOUNT_LIMIT`, `--plist`, `--database-uri` | [docs/agent-accounts.md](agent-accounts.md) |

### Approval and security

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Approval policy | Server-side gate on native harness permission cards: workspace R/W approved, risky → bot escalation (`pending_bot`), dangerous → deny; every decision audited (ADR-0012) | (always on when server boots) | [docs/APPROVAL_POLICY.md](APPROVAL_POLICY.md) |
| Bot push | Durable outbox pushes approval requests to project member bots; `bot_push_*` tools; `OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST` for local testing | `OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST` | [docs/APPROVAL_POLICY.md — Bot push](APPROVAL_POLICY.md#bot-push) |
| MCP Events | `/mcp` speaks the MCP Events extension (`events/list`, `events/poll`, `events/subscribe`) for sessions, approvals, CI, PR checks, failovers, mentions, and onboarding; off by default | `mcp_events.enabled` in the server config | [docs/mcp.md — MCP Events](mcp.md#mcp-events) |

### Session lifecycle

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Manager webhook | Server pushes lifecycle events to your HTTPS endpoint; `session.decision_resolved` is a fork-only event | `OMNIGENT_MANAGER_WEBHOOK_SECRET`, `OMNIGENT_MANAGER_WEBHOOK_SECRET_PREVIOUS` | [docs/manager-webhook.md](manager-webhook.md) |

### Communication

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Team chat | Persistent channels, DMs, threads; `<@kind:target>` mentions open agent sessions; real-time frames through `WS /v1/sessions/updates`; MCP `chat_*` tools | `OMNIGENT_FEATURES=team_chat`, `OMNIGENT_CHAT_AGENT_SECRET`, `OMNIGENT_AGENT_CHAT_POST_RPM`, `OMNIGENT_BOT_SESSION_QUOTA` | [docs/team-chat.md](team-chat.md) |

### Authentication

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Google login | Google sign-in button in accounts mode; all four env vars plus at least one allowed domain required; native desktop sign-in handoff | `OMNIGENT_OIDC_CLIENT_ID`, `OMNIGENT_OIDC_CLIENT_SECRET`, `OMNIGENT_OIDC_REDIRECT_URI`, `OMNIGENT_OIDC_ALLOWED_DOMAINS` | [docs/google-login.md](google-login.md) |

### Agent onboarding

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| MCP agent onboarding | Guided questionnaire (`onboarding_*` MCP tools); states: `invited` → `submitted` → `awaiting_owner` → `active` (or `rework`/`blocked`); guide lookup: `OMNIGENT_ONBOARDING_GUIDES_DIR/<id>.yaml` → `~/dev/omnigent-agents/<id>/onboarding.yaml` → bundled default; write tools refused until `active` | `OMNIGENT_FEATURES=agent_onboarding`, `OMNIGENT_ONBOARDING_GUIDES_DIR`, `OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES`, `OMNIGENT_ONBOARDING_ALLOW_CLOCK` (allow `now_us` for testing) | [docs/agent-onboarding.md](agent-onboarding.md) |
| Project and bot provisioning | One owner-approved card creates a project, its project-scoped agent accounts, and pre-filled onboarding (`project_provision`); secrets go to `0600` files on the server; an orchestrator bot can be delegated to register callbacks (`onboarding_delegate`, `onboarding_register_callback`); approval needs a delivered `bot_push.test` | `provisioning.enabled`, `provisioning.credentials_dir` in the server config (off by default) | [docs/agent-onboarding.md](agent-onboarding.md#provision-a-project-and-its-bots) |

### Model routing

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Model routing | Built-in judge from the server `llm:` block, learned router from labelled outcomes, quota pre-check, and fallback chains with strict purposes, wait/ask/stop end states and stored provider health | `llm:`, `fallback:`, `model_fallback_override`, `omnigent model-availability`, `omnigent claude --smart-routing`, `omnigent codex --smart-routing`, `python -m omnigent.routing.replay` | [docs/model-routing.md](model-routing.md) |

### Agents and process docs (fork-local)

| Feature | What it adds | Reference |
|---|---|---|
| Lead team config | `agents/lead/config.yaml` with R1–R4 leads; `docs/omnigent-agents.md` | [docs/omnigent-agents.md](omnigent-agents.md) |
| UX builder agent | `agent-configs/ux-builder`; review checklist | [docs/ux/](ux/) |

---

## Environment variable summary

| Variable | Feature | Default |
|---|---|---|
| `OMNIGENT_CI_EVENTS` | CI runs: events file path injected by runner into pytest plugin | (set by `omnigent ci run`) |
| `OMNIGENT_CI_REQUIRED_CHECKS` | GitHub Actions status: JSON list of the check names that block a merge | unset (every check not named non-blocking) |
| `OMNIGENT_STALL_AFTER_S` | Stall watchdog: mark stalled | `300` |
| `OMNIGENT_STALL_INTERRUPT_AFTER_S` | Stall watchdog: auto-interrupt | `600` |
| `OMNIGENT_STALL_AUTO_INTERRUPT` | Stall watchdog: skip interrupt, keep mark | `1` (true) |
| `OMNIGENT_CHAT_AGENT_SECRET` | Agent accounts, team chat (HMAC key) | (required) |
| `OMNIGENT_AGENT_ACCOUNT_LIMIT` | Max agent accounts per owner | (none) |
| `OMNIGENT_AGENT_MCP_RPM` | Agent account MCP + chat rate limit per minute | `120` |
| `OMNIGENT_AGENT_CHAT_POST_RPM` | Chat post rate limit per account per channel per minute | `30` |
| `OMNIGENT_MCP_LIMIT_CREATE_SESSION_RPM`, `OMNIGENT_MCP_LIMIT_AUTOMATION_RUN_RPM` | Confirmed `create_session` / `automation_run_now` calls per minute, per token and project; `0` turns it off | `10` |
| `OMNIGENT_MCP_LIMIT_SEND_MESSAGE_RPM` | Confirmed `send_message` calls per minute, per token, project and session | `30` |
| `OMNIGENT_MCP_LIMIT_SESSION_WORKSPACE_WRITE_RPM`, `OMNIGENT_MCP_LIMIT_SESSION_GITHUB_WRITE_RPM`, `OMNIGENT_MCP_LIMIT_BOT_PUSH_RETRY_RPM` | Confirmed calls of these tools per minute | `20` |
| `OMNIGENT_MCP_MAX_CONCURRENT_WAITS` | Simultaneous `send_message` calls with `wait: true`, per token and project | `8` |
| `OMNIGENT_MCP_IMPLICIT_DEDUPE_SECONDS` | Seconds in which an identical `create_session` or `send_message` without an `idempotency_key` runs only once; `0` turns it off | `60` |
| `OMNIGENT_MCP_READ_HEAVY_OUTPUT` | What `get_session_items` and `session_workspace_read` (`read`, `diff`) send on protocol `2025-06-18` and newer: `text`, `compact` (structured result, short text), or `full` (both) | `text` |
| `OMNIGENT_BOT_SESSION_QUOTA` | Sessions per agent account per 24 h | (none) |
| `OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST` | Bot push to localhost (testing only) | `0` |
| `OMNIGENT_MANAGER_WEBHOOK_SECRET` | Manager webhook signing key | (required to enable) |
| `OMNIGENT_MANAGER_WEBHOOK_SECRET_PREVIOUS` | Manager webhook key rotation | — |
| `OMNIGENT_PUBLIC_BASE_URL` | Canonical server origin; must be an `http(s)` URL with a host | — |
| `OMNIGENT_OIDC_CLIENT_ID` | Google login OAuth client id | — |
| `OMNIGENT_OIDC_CLIENT_SECRET` | Google login OAuth client secret | — |
| `OMNIGENT_OIDC_REDIRECT_URI` | Google login OAuth redirect URI | — |
| `OMNIGENT_OIDC_ALLOWED_DOMAINS` | Google login: comma-separated email domains; button hidden when empty | (none = button hidden) |
| `OMNIGENT_ONBOARDING_GUIDES_DIR` | Onboarding: directory of `<project_id>.yaml` guides | — |
| `OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES` | Onboarding: comma-separated handles that may act as orchestrator in addition to those in the guide | — |
| `OMNIGENT_ONBOARDING_ALLOW_CLOCK` | Onboarding: allow callers to pass `now_us` for testing | `0` |

`OMNIGENT_FEATURES` accepts a comma-separated list; fork-added values:
`team_chat`, `agent_onboarding`.
