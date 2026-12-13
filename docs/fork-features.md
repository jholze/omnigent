# Fork features (jholze/omnigent)

This index covers every user- and operator-visible feature the fork adds on
top of upstream omnigent-ai/omnigent v0.25.0 (commit `19841e2118`). Details
live on the linked pages; this page is a lookup table, not a guide.

Nothing here is targeted upstream. The fork carries all features below across
every upstream sync.

---

## Feature index

### Deployment and repo workflow

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Fork repo workflow | Upstream sync, local deploy with rollback, PR path, label automation, draft releases | `scripts/fork/` | [docs/fork-workflow.md](fork-workflow.md) |
| Public base URL | Canonical origin for manager-webhook links and other server-generated URLs | `OMNIGENT_PUBLIC_BASE_URL` | [docs/manager-webhook.md](manager-webhook.md#public-link-origin) |

### Agent orchestration

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| CI runs in sessions | `omnigent ci run` streams test-suite progress into the session; composer chip, popover, agent wake-up | `OMNIGENT_CI_EVENTS` (deprecated), auto-detected | [docs/ci-runs.md](ci-runs.md) |
| Stall watchdog | Server marks a silent turn stalled and auto-interrupts it so a buffered message can start the next turn | `OMNIGENT_STALL_AFTER_S` (default 300 s), `OMNIGENT_STALL_INTERRUPT_AFTER_S` (default 600 s), `OMNIGENT_STALL_AUTO_INTERRUPT` | (see `omnigent/server/stall_watchdog.py`) |
| Sub-agent additions | Children inherit host/workspace/project; `sys_session_archive`; `session_answer_child` tool; idle-parent wake | — | [docs/mcp.md](mcp.md) |
| Session worktree guard | `create_session` creates/binds a git worktree; `block_working_dir_changes` policy blocks stray worktrees | `--git-branch` on `omnigent session create`, `git` object on MCP `create_session` | [docs/mcp.md](mcp.md#git-worktrees-and-create_session), [docs/POLICIES.md](POLICIES.md#block_working_dir_changes) |

### MCP endpoint extensions

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Automation tools | `automation_create/list/get/update/delete/run_now/runs_list` over `/v1/scheduled-tasks` | (requires automations enabled) | [docs/mcp.md](mcp.md) |
| Session nesting | `parent_session_id` on `create_session`; results queued in parent inbox | — | [docs/mcp.md](mcp.md) |
| Stall field | `list_sessions` rows include `stalled` boolean | — | [docs/mcp.md](mcp.md) |

### Agent accounts and admin

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Agent accounts | Bot identities with their own tokens; project scope; rate limits; audit log | `OMNIGENT_CHAT_AGENT_SECRET`, `OMNIGENT_AGENT_ACCOUNT_LIMIT`, `OMNIGENT_AGENT_MCP_RPM`, `OMNIGENT_BOT_SESSION_QUOTA` | [docs/agent-accounts.md](agent-accounts.md) |
| Admin CLI | `omnigent admin agent-account create\|list\|revoke` without HTTP | `OMNIGENT_CHAT_AGENT_SECRET`, `OMNIGENT_AGENT_ACCOUNT_LIMIT`, `--plist` | [docs/agent-accounts.md](agent-accounts.md) |

### Approval and security

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Approval policy | Server decides native harness permission cards; workspace R/W approved, risky → bot escalation, dangerous → deny | (ADR-0012, always on) | [docs/APPROVAL_POLICY.md](APPROVAL_POLICY.md) |
| Bot push | Durable outbox pushes approval requests to project member bots; `bot_push_*` tools; `OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST` for local testing | `OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST` | [docs/APPROVAL_POLICY.md](APPROVAL_POLICY.md#bot-push) |

### Session lifecycle

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Manager webhook | Server pushes lifecycle events (`session.awaiting_decision`, `.completed`, `.failed`, `.resumed`, `.decision_resolved`) to your endpoint | `OMNIGENT_MANAGER_WEBHOOK_SECRET`, `OMNIGENT_MANAGER_WEBHOOK_SECRET_PREVIOUS` | [docs/manager-webhook.md](manager-webhook.md) |

### Communication

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Team chat | Persistent channels, DMs, threads, mentions that open agent sessions; MCP `chat_*` tools | `OMNIGENT_FEATURES=team_chat`, `OMNIGENT_CHAT_AGENT_SECRET`, `OMNIGENT_AGENT_CHAT_POST_RPM`, `OMNIGENT_BOT_SESSION_QUOTA` | [docs/team-chat.md](team-chat.md) |

### Authentication

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| Google login | Google OIDC sign-in beside password accounts; native desktop sign-in handoff | `OMNIGENT_OIDC_CLIENT_ID`, `OMNIGENT_OIDC_CLIENT_SECRET`, `OMNIGENT_OIDC_REDIRECT_URI`, `OMNIGENT_OIDC_ALLOWED_DOMAINS` | (see `omnigent/server/google_accounts.py`) |

### Agent onboarding

| Feature | What it adds | Flag / Env / CLI | Reference |
|---|---|---|---|
| MCP agent onboarding | Guided questionnaire for new agent accounts; owner approval gate; `onboarding_*` MCP tools | `OMNIGENT_FEATURES=agent_onboarding`, `OMNIGENT_ONBOARDING_GUIDES_DIR`, `OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES`, `OMNIGENT_ONBOARDING_ALLOW_CLOCK` | [docs/APPROVAL_POLICY.md](APPROVAL_POLICY.md#callback-setup-onboarding) |

### Agents and process docs (fork-local)

| Feature | What it adds | Reference |
|---|---|---|
| Lead team config | `agents/lead/config.yaml` with R1–R4 leads; `docs/omnigent-agents.md` | [docs/omnigent-agents.md](omnigent-agents.md) |
| UX builder agent | `agent-configs/ux-builder`; review checklist | [docs/ux/](ux/) |

---

## Environment variable summary

| Variable | Feature | Default |
|---|---|---|
| `OMNIGENT_CI_EVENTS` | CI runs (deprecated; auto-detected) | — |
| `OMNIGENT_STALL_AFTER_S` | Stall watchdog: mark stalled | `300` |
| `OMNIGENT_STALL_INTERRUPT_AFTER_S` | Stall watchdog: auto-interrupt | `600` |
| `OMNIGENT_STALL_AUTO_INTERRUPT` | Stall watchdog: skip interrupt, keep mark | `1` (true) |
| `OMNIGENT_CHAT_AGENT_SECRET` | Agent accounts, team chat | (required) |
| `OMNIGENT_AGENT_ACCOUNT_LIMIT` | Max agent accounts per owner | (none) |
| `OMNIGENT_AGENT_MCP_RPM` | Agent account MCP rate limit | `120` |
| `OMNIGENT_AGENT_CHAT_POST_RPM` | Chat post rate limit per account per channel | `30` |
| `OMNIGENT_BOT_SESSION_QUOTA` | Sessions per agent account per 24 h | (none) |
| `OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST` | Bot push to localhost (testing only) | `0` |
| `OMNIGENT_MANAGER_WEBHOOK_SECRET` | Manager webhook signing key | (required to enable) |
| `OMNIGENT_MANAGER_WEBHOOK_SECRET_PREVIOUS` | Manager webhook key rotation | — |
| `OMNIGENT_PUBLIC_BASE_URL` | Canonical server origin for external links | — |
| `OMNIGENT_OIDC_CLIENT_ID` | Google login OAuth client id | — |
| `OMNIGENT_OIDC_CLIENT_SECRET` | Google login OAuth client secret | — |
| `OMNIGENT_OIDC_REDIRECT_URI` | Google login OAuth redirect URI | — |
| `OMNIGENT_OIDC_ALLOWED_DOMAINS` | Google login: restrict to these email domains | (none = any) |
| `OMNIGENT_ONBOARDING_GUIDES_DIR` | Onboarding: directory of `<project_id>.yaml` guides | — |
| `OMNIGENT_ONBOARDING_ORCHESTRATOR_HANDLES` | Onboarding: handles that may approve | — |
| `OMNIGENT_ONBOARDING_ALLOW_CLOCK` | Onboarding: allow clock-based scheduling | `0` |

`OMNIGENT_FEATURES` accepts a comma-separated list; fork-added values:
`team_chat`, `agent_onboarding`.
