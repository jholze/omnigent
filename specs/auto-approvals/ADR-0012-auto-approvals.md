# ADR-0012 / SPEC-AAP: Automatic approvals (no manual cards in autonomous dev work)

Status: Accepted (Spec, 07.12.2026) · Owner: Spec (technical lead) · Requested by: Jens (voice, 07.12. 18:06, corrections 18:08–18:11)
Scope: jholze/omnigent fork, global for every Omnigent project. Per-project files only override.

## 1. Problem

Autonomous sessions (lead/coder/tester trees, bot-driven projects) stop on
approval cards. All sessions run under Jens' account, so every card waits for Jens.
Example: a bot-driven child session waited on a `claude_native_permission`
pre_tool_use card for a plain `Read` of a worktree file.
Goal: Jens answers no cards. Low-risk actions are decided by policy; the rest goes to the
bots that work in the project; nobody answering means deny-safe, never a card for Jens.

## 2. What already exists (build on it, no parallel registry)

| Piece | Where | Used for |
| --- | --- | --- |
| Policy engine, handlers, `POST /v1/sessions/{id}/policies/evaluate` | `omnigent/policies/*`, `omnigent/runtime/policies/*`, `omnigent/native/native_policy_hook.py` | Hook point: native harness PreToolUse / permission requests already pass through here before a card is made |
| Elicitations + resolve route | `routes_elicitations.py`, `session_elicitations` table | Card storage and answering |
| Manager webhook (fork, off by default) | `manager_webhook_dispatcher.py`, `docs/manager-webhook.md` | Push `session.awaiting_decision` / `session.decision_resolved` |
| Agent accounts (`ogc_` tokens) with `project_ids` and `webhook_url` | `chat_agent_accounts`, ADR-0004, ADR-0011 | Bot identity, project scope, callback URL |
| MCP agent onboarding | `omnigent/server/agent_onboarding.py`, `agent_onboarding` table | Bot becomes an active project member |
| MCP `answer_elicitation`, `pending_elicitations` | `omnigent/server/mcp_extensions.py` | Bots answer cards |

## 3. Decision

### 3.1 Approval policy engine (server side, before a card exists)

Every tool-approval / permission elicitation is evaluated by `approval_policy` BEFORE it is
stored or shown. Input is ONLY structured data: harness tool name, structured tool args
(paths, argv), session workspace / worktree roots, project id. Model text, tool descriptions,
reasons, file contents and chat text are never inputs (prompt-injection guard).

Risk classes and default outcome:

| Class | Examples | Default |
| --- | --- | --- |
| R0 read | Read, Grep, Glob, LS, NotebookRead; shell argv `cat head tail less rg grep find(no -delete/-exec) ls wc git status/log/diff/show/branch --list/rev-parse` with all paths inside workspace roots | auto-approve |
| R1 workspace write | Edit, Write, MultiEdit, NotebookEdit inside roots; tests/linters (`pytest`, `uv run pytest`, `pnpm test`, `ruff`, `mypy`, `pyright`); local `git add/commit/branch/checkout/switch/stash/worktree add` | auto-approve |
| R2 risky | `git push` (non-force, non-default branch), `gh pr create/comment/edit`, network tools (curl, wget, WebFetch), package installs, paths outside roots, unknown tools, unparseable shell | escalate to project bots |
| R3 destructive / prod | `rm -rf` outside roots, force push, push/merge to main/master, `gh pr merge`, deploy scripts, port 6767, prod paths, secret files (`.env`, `*token*`, `~/.omnigent/auth_tokens.json`, keychains), external sends (mail, Slack) | deny |

Shell is parsed with `shlex`; compound commands (`;`, `&&`, `|`, `$( )`, backticks, redirects
outside roots) are classified by their riskiest part; anything not parseable is R2.
Paths are resolved (symlinks, `..`) before the root check. Workspace roots = session
workspace + its git worktrees (+ `.worktrees/*`, `.work/*` under the project workspace).

### 3.2 Policy files

- Global default ships in the package: `omnigent/policies/approval_default.yaml`. Active for
  all projects without any setup.
- Optional override: `<project workspace>/.omnigent/approval-policy.yaml` or
  `~/.omnigent/approval-policies/<project_id>.yaml`. Rules: `allow | escalate | deny`,
  matched by tool + arg patterns, each with a stable `rule_id`. Overrides can tighten
  anything; they can loosen R2→allow but never R3 (R3 deny is not overridable by a project
  file; only the global server config can).
- Settings: `escalation_timeout_seconds` (default 900), `enabled` (default true).

### 3.3 Escalation targets = project member bots (no single lead)

Members of project P = agent accounts that are not revoked, have P in `project_ids`, and
whose onboarding row for P is `active` (or have no onboarding row, same rule as the
onboarding gate today). Any Grok account, any number of bots. Nothing else to configure.

An escalation creates the elicitation in state `pending_bot` (not shown as a human card),
then notifies all members through the existing paths:
1. Pull (always): new MCP tool `approvals_pending` (project-scoped, ogc_ callable) plus the
   existing `pending_elicitations`; bots already poll MCP.
2. Push (when the account has a `webhook_url`): signed POST `approval.requested` to that URL
   with the per-account secret from ADR-0004. Payload: ids, class, rule_id, tool name,
   structured args summary. No model text.
3. Manager webhook (when enabled in server config): existing `session.awaiting_decision`.

First valid answer wins (`answer_elicitation` / resolve route, atomic compare-and-set).
Later answers get 409 `already_resolved`. All members then get `session.decision_resolved`
/ `approval.resolved`.

### 3.4 Who may answer

A project member bot may resolve elicitations of any session in its project (per-project
ACL, not owner-only), within the policy: bots may approve R2; R3 can never be approved by a
bot (409 `policy_denied`). The parent/lead session tool `sys_session_answer_child` is an
additional path for orchestrators answering their own children, same rules.

### 3.5 Timeout and fallback

No answer within `escalation_timeout_seconds` → resolved as `decline` by
`system:approval_policy` with reason `escalation_timeout`, audited. No card for Jens.
Sessions with no project or a project without member bots keep today's behaviour for R2
(normal card to the session owner) — that is interactive work, not an autonomous process.
R0/R1 auto-approve and R3 deny apply to all sessions.

### 3.6 Audit

Every decision (auto, bot, timeout, deny) writes one audit row and a `decision_resolved`
lifecycle event: session, elicitation, class, rule_id, outcome, decided_by
(`policy:<rule_id>` | `agent:<account_id>/<handle>` | `system:timeout`), policy file hash.
Never tokens, secrets or file contents.

### 3.7 Session→bot push (server side, replaces the agent-instruction Rückkanal)

What existed before (verified 07.12.): only an agent-instruction Rückkanal. Leads call a
local notify script (AGENTS.md "Approvals", agents/lead/config.yaml), which POSTs
`{session, ticket, message}` with a Bearer key to a bot routine webhook. The server never
pushes to bots: `chat_agent_outbox` exists since the team-chat migration but nothing writes
or dispatches it; account `webhook_url` is stored but unused.

Decision: one durable, server-side delivery path for every project member bot.
- Outbox: reuse/complete `chat_agent_outbox` (one row per event × account): pending →
  delivered | dead_letter; lease-based claim; `retry` via CLI/MCP.
  Like escalation rows, the dispatcher serves only the default workspace.
- Failures [CHANGED v0.50 2027-01-02: temporary and permanent failures differ]: temporary ones are retried with
  exponential backoff + jitter (default 10 attempts, cap 1 h), then dead-letter. These are
  timeouts, connection and DNS errors, and every non-2xx answer except 401, 403, 404 and 410.
  Those four, and an account or target that cannot receive the event (for example no signing
  secret or callback token of its own), dead-letter after one attempt. While the server lacks
  `OMNIGENT_CHAT_AGENT_SECRET`, rows for agent accounts stay pending and use no attempt;
  server-level targets are still served.
  ~~Retries with exponential backoff + jitter (default 10 attempts, cap 1 h), dead-letter after the last attempt.~~
- Skipped accounts [CHANGED v0.50 2027-01-02: callback must be usable]: an account without a usable callback
  (URL plus signing secret or `callback_auth`) gets no row. The server logs account id and
  reason once per process and reason, not per event.
- Events: `approval.requested`, `approval.resolved` (= decision_resolved), `session.awaiting_decision`,
  `session.completed`, `session.failed`, `session.result_ready` (final assistant message of a
  top-level/orchestrator session contains a `RESULT` block). Recipients: all member bots of the
  session's project (3.3) with a callback configured.
- Target types per account (set through MCP onboarding `callback_url` and `callback_type`):
  - `omnigent_signed` (default): body = envelope as in docs/manager-webhook.md; headers
    `X-Omnigent-Event-Id` (idempotency key, stable per event × account), `X-Omnigent-Timestamp`,
    `X-Omnigent-Signature: v1=HMAC_SHA256(account_secret, timestamp + "." + body)`; receivers
    reject timestamps outside ±300 s (replay window). Account secret = existing ADR-0004 derivation.
  - `grokbot_routine` (Rückkanal-compatible): POST JSON `{session, ticket, message}` plus
    `event_id`, `event_type`, `project_id`, `link`; `Authorization: Bearer <callback_auth>`.
    `ticket` = event kind (e.g. `approval`), `message` = elicitation id or short status, never
    model text. Makes notify-spec.sh optional.
  - A human account owner or admin sets `callback_auth` through REST at
    `PATCH /v1/agent-accounts/{id}/callback-auth`. The server encrypts it at rest
    and omits the value from responses and logs. See
    [callback setup](../../docs/APPROVAL_POLICY.md#callback-setup-onboarding).
    For an account created by `project_provision`, whoever runs the server may instead
    leave URL and value in a `0600` file on its machine. A delegated orchestrator can
    then register only that URL, and never sees the value. See
    [provisioning](../../docs/agent-onboarding.md#callbacks).
- Server-level extra target (optional, off unless env is set): `bot_push.targets` in server
  config with `type: grokbot_routine`, `url_env`, `key_env` (e.g. ROUTINE_WEBHOOK_URL/KEY), and a
  project filter — the old Rückkanal as a supported target without the shell script.
- SSRF guard as FR-065 (HTTPS only, no internal addresses; localhost only with the test flag).
- Delivery log per account: MCP tool `bot_push_deliveries` (own account; owner/admin sees all) and
  REST under `/v1/chat/agent-accounts/{id}/deliveries`: event, status, attempts, last HTTP code,
  next attempt. No payload bodies, no secrets.
- Pull stays the fallback: `approvals_pending`, `pending_elicitations`, `chat_unread`.

## 4. Acceptance criteria

- AC-AAP-001 R0 read inside roots is approved without an elicitation row or card.
- AC-AAP-002 R1 write inside roots is approved without a card.
- AC-AAP-003 Read of a path outside roots (incl. `..` and symlink escape) is not R0.
- AC-AAP-004 Compound/unparseable shell is classified by its riskiest part, unparseable = R2.
- AC-AAP-005 R3 actions are denied and cannot be approved by a bot or a project override.
- AC-AAP-006 Global default applies to a project with no policy file.
- AC-AAP-007 A project override file changes R2 behaviour; invalid file → global default + logged error.
- AC-AAP-008 R2 in a project with members creates `pending_bot`, no human card.
- AC-AAP-009 All member bots are notified (pull tool lists it; push to each `webhook_url`; mock receiver in tests).
- AC-AAP-010 Members = active onboarding (or no row), project in scope, not revoked; bots from different owners/accounts included.
- AC-AAP-011 First valid answer wins; second answer 409; all members get resolved event.
- AC-AAP-012 A bot outside the project cannot see or answer (404/403).
- AC-AAP-013 Timeout → decline by `system:timeout`, audited, no card.
- AC-AAP-014 Every decision is audited with rule_id and decider identity.
- AC-AAP-015 Prompt injection: identical structured args with hostile model text / tool description give the same decision.
- AC-AAP-016 Lead tool `sys_session_answer_child` answers a child elicitation under the same rules.
- AC-AAP-017 Sessions without project bots keep the existing owner card for R2.
- AC-AAP-018 Playwright: in a test instance, a native-claude Read in the workspace produces no card (desktop 1280x800 + phone 390x844).
- AC-AAP-019 Onboarding: optional `callback_url` answer sets the account `webhook_url` (validated like FR-065).

- AC-AAP-020 [CHANGED v0.50 2027-01-02: callback must be usable] Each listed session event creates one outbox row per member bot with a usable callback; none for bots outside the project. A bot skipped because its callback is not usable is logged once per reason, without secrets.
  ~~Each listed session event creates one outbox row per member bot with a callback; none for bots outside the project.~~
- AC-AAP-021 [CHANGED v0.50 2027-01-02: temporary and permanent failures differ] A temporary failure retries with exponential backoff; after max attempts the row is dead_letter. HTTP 401, 403, 404, 410 and a permanent account or target error are dead_letter after one attempt. Without the server secret, account rows stay pending and use no attempt. Retry moves a dead_letter row back to pending.
  ~~Failed delivery retries with exponential backoff; after max attempts the row is dead_letter; retry moves it back to pending.~~
- AC-AAP-022 `omnigent_signed` deliveries carry a valid HMAC-SHA256 v1 signature over timestamp + body; a mock receiver verifies it.
- AC-AAP-023 A replayed delivery outside the ±300 s window is rejected by the reference verifier; docs show receiver code.
- AC-AAP-024 Redelivery of the same event × account keeps the same `X-Omnigent-Event-Id`; the mock receiver dedupes.
- AC-AAP-025 `grokbot_routine` deliveries send `{session, ticket, message, event_id, event_type, project_id, link}` with Bearer auth; no model text.
- AC-AAP-026 [CHANGED v0.47 2026-12-18: PR #248 moved the Bearer token to REST] [CHANGED v0.48 2026-12-28: host-local file for provisioned accounts] MCP onboarding accepts `callback_url` and `callback_type` and rejects invalid URLs (FR-065). A human owner or admin sets `callback_auth` through the REST callback-auth route or, for an account created by `project_provision`, in a `0600` file on the server's machine that also names the only URL it may be sent to. MCP rejects that field. The token is encrypted at rest and omitted from responses and logs.
  ~~Onboarding accepts `callback_url`, `callback_type`, `callback_auth`; invalid URL rejected (FR-065); `callback_auth` encrypted at rest, never returned or logged.~~
- AC-AAP-027 `session.result_ready` fires once when a session's final assistant message contains a RESULT block.
- AC-AAP-028 Server-level `bot_push.targets` (grokbot_routine via env) delivers for matching projects and is inert when the env is unset.
- AC-AAP-029 Delivery log per account via MCP and REST shows status/attempts/last code, scoped to the account; owner/admin sees all.
- AC-AAP-030 With push failing or unconfigured, the escalation is still visible via `approvals_pending` (pull fallback).
- AC-AAP-031 Outbox survives a server restart: pending rows are delivered after restart, no duplicates delivered as new event ids.

- AC-AAP-032 [CHANGED v0.47 2026-12-18: PR #248 moved the Bearer token to REST] [CHANGED v0.48 2026-12-28: host-local file for provisioned accounts] The MCP onboarding request accepts `callback_url` (validated as FR-065) and optional `events` subscriptions. Omission selects all events in section 3.7. For `grokbot_routine`, a human owner or admin also stores the Bearer token as in AC-AAP-026.
  ~~[NEW v0.5 2026-12-07: Jens, onboarding covers webhook integration] The MCP onboarding request accepts `callback_url` (validated as FR-065) and optional `events` subscriptions; omitted `events` means all events of 3.7. No other setup per bot or project is needed.~~
- AC-AAP-033 [NEW v0.5 2026-12-07: Jens, onboarding covers webhook integration] On onboarding the server issues a per-account HMAC signing secret, returns it exactly once in the onboarding response, stores it only hashed/encrypted (or as ADR-0004 derivation input with `secret_version`), never logs or returns it again.
- AC-AAP-034 [NEW v0.5 2026-12-07: Jens, onboarding covers webhook integration] MCP tool `bot_push_rotate_secret` rotates the secret (new value shown once, old one accepted only for a short overlap window); rotation is audited without the value.
- AC-AAP-035 [NEW v0.5 2026-12-07: Jens, onboarding covers webhook integration] Project membership for escalations comes from the onboarding gate (`project_ids` + active onboarding); no separate registry.
- AC-AAP-036 [NEW v0.5 2026-12-07: Jens, onboarding covers webhook integration] Right after onboarding is active, the bot sees escalations of its project via `approvals_pending`, receives pushes, and may answer via `answer_elicitation` within its project rights.
- AC-AAP-037 [NEW v0.5 2026-12-07: Jens, onboarding covers webhook integration] At the end of onboarding the server sends one signed `bot_push.test` ping to the NEW bot's callback only; the result (delivered/failed + HTTP code) is in the onboarding response and in that account's delivery log. No ping to any other account.
- AC-AAP-038 [NEW v0.5 2026-12-07: Jens, onboarding covers webhook integration] The onboarding guide/doc and the onboarding skill text explain callback setup and how to verify signature, timestamp window and event id dedupe (with sample code).
- AC-AAP-039 [NEW v0.5 2026-12-07: Jens, onboarding covers webhook integration] API and Playwright tests run the full onboarding (start → submit with callback → approve → secret shown once → test ping delivered to a mock receiver → escalation pushed → bot answers → resolved) on the test instance (port 6798), desktop 1280x800 and phone 390x844 for the UI parts.
- AC-AAP-040 [NEW v0.44 2026-12-08: Jens, UX gap] A session with a pending_bot escalation shows a non-interactive "Waiting for project bots" indicator with tool and rule id on desktop and phone; it disappears once resolved.

## 5. Known gaps (found 07.12.)

- Bot accounts created before this change can have project scope but an empty
  `webhook_url`. Until a callback URL is set through onboarding, they get escalations by pull
  (MCP) only. No push path to external bot accounts is invented beyond onboarding callbacks.
- Account-level webhook delivery (ADR-0004 R1.1) was never implemented; this change adds it
  only for approval events.

## 6. Changelog

| Version | Date | AC | Change | Reason | Approved by |
| --- | --- | --- | --- | --- | --- |
| 0.1 | 2026-12-07 | all | First version: policy engine, risk classes, lead escalation, [redacted] notifier off | Jens voice 18:06 | Spec |
| 0.2 | 2026-12-07 | 008–011 | Notifier uses existing bot paths, on by default | Jens correction 18:08 | Jens |
| 0.3 | 2026-12-07 | 008–013, 016 | No single lead: all project member bots, first answer wins, timeout deny-safe, lead tool optional | Jens correction 18:09 | Jens |
| 0.4 | 2026-12-07 | 006, 007, 010, 019 | Global default policy; membership from MCP onboarding; callback URL via onboarding | Jens input 18:11 | Jens |
| 0.5 | 2026-12-07 | 020–031 | Server-side session→bot push: durable outbox, retries/backoff/dead-letter, HMAC + replay window, idempotency, omnigent_signed + grokbot_routine targets via onboarding, server-level Rückkanal target, delivery log, pull fallback | Jens 18:36: Rückkanal existed only agent-side; build it properly server-side | Jens |
| 0.5b | 2026-12-07 | 032–039 | Onboarding is the single integration step: callback_url + events, server-issued signing secret shown once + rotation tool, membership from onboarding gate, auto escalation rights, signed test ping to the new bot only, docs, full onboarding tests | Jens 18:39 (t1451u): onboarding must cover all of it | Jens |
| 0.6 | 2026-12-07 | 013 | Timeout decider is `system:timeout` (as in AC-013 and 3.6), not `system:approval_policy` (3.5); audit outcome `timeout`, decline feedback says no project bot answered in time | One decider value for audit and the lifecycle event | Spec |
| 0.7 | 2026-12-07 | 001, 002, 008, 017 | A session without a workspace is not gated and keeps the normal card; the owner card for a project without bots is audited as outcome `escalated_owner` | Roots are needed to classify paths; without them every path is outside | Spec |
| 0.8 | 2026-12-07 | 009, 012, 030 | New route `GET /v1/approvals/pending` backs MCP `approvals_pending`; bots see their member projects, humans see escalations of sessions they can read | MCP tools call REST routes; pull needs one | Spec |
| 0.9 | 2026-12-07 | 016 | `sys_session_answer_child` checks the child's parent, then calls the resolve route with `?via_session=<parent>`; decider is `session:<parent id>` | A lead authenticates as the owner; the parameter lets the route apply the same rules | Spec |
| 0.10 | 2026-12-07 | 022, 023, 034 | `omnigent_signed` signs `timestamp + "." + body` (3.7), not the manager-webhook form with the event id; extra headers `X-Omnigent-Event-Type` and `X-Omnigent-Delivery-Attempt`; during a rotation overlap the signature header carries two `v1=` values | Follow 3.7; receivers accept either secret during the overlap | Spec |
| 0.11 | 2026-12-07 | 033, 034 | Push secret = `HMAC(OMNIGENT_CHAT_AGENT_SECRET, "bot-push:<account>:<push_secret_version>")`, separate from the ADR-0004 token webhook secret; only versions and the rotation time are stored; overlap 600 s | AC-033 allows a derivation with a version; a token rotation must not change the push secret | Spec |
| 0.12 | 2026-12-07 | 020, 026, 029 | Schema in the single revision `ap1a2b3c4d5e`: `chat_agent_outbox` gains `last_http_code`, `delivered_at`; `chat_agent_accounts` gains `callback_type`, `callback_auth` (AES-GCM, key derived from the server secret), `push_events`, `push_secret_version`, `push_secret_previous_version`, `push_secret_rotated_at` | Delivery log needs the HTTP code; callback settings live on the account | Spec |
| 0.13 | 2026-12-07 | 026, 032, 036 | `callback_auth`, `callback_type` and `events` are tool arguments of `onboarding_submit_answers`; `callback_url` and `callback_type` are also accepted as answers | Answers are secret-scanned and stored; a Bearer value there would be rejected or stored in clear | Spec |
| 0.14 | 2026-12-07 | 033, 037, 039 | The signing secret is returned once in the `onboarding_submit_answers` response that first sets an `omnigent_signed` callback; the test ping is sent when `onboarding_approve` makes the bot active, and its result is `push_test` in the approve response | The bot is the receiver that needs the secret; a ping before activation would reach an unapproved bot | Spec |
| 0.15 | 2026-12-07 | 038 | Callback setup text is served as `bot_push` by `onboarding_get_guide` and in docs/APPROVAL_POLICY.md; the bundled guide YAML is unchanged | Editing the guide changes `guide_hash` and would send every active bot to `refresh_required` | Spec |
| 0.16 | 2026-12-07 | 021 | Retry is MCP `bot_push_retry` and REST `POST .../deliveries/{event_id}/retry`; no CLI command | MCP covers bots and owners | Spec |
| 0.17 | 2026-12-07 | 020, 027 | `session.completed` and `session.failed` are pushed for every session of the project including sub-agents; `session.result_ready` only for top-level sessions, once per turn | 3.7 names recipients by project only | Spec |
| 0.18 | 2026-12-07 | 028 | `bot_push` server config adds `enabled`, `max_attempts`, `backoff_base_seconds`, `backoff_cap_seconds`, `timeout_seconds`, `rotation_overlap_seconds`; targets take `name`, `project_ids`, `events`; the localhost test flag is `OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST` | Operators need the knobs; tests need a local receiver | Spec |
| 0.19 | 2026-12-07 | 003, 004 | A shell word with a `$`/backtick expansion, an unresolvable `~user`, or an absolute or `..` glob is at least R2 (`r2.unresolved_expansion`) | Its value is unknown, so an in-workspace path check proves nothing (`cat $HOME/.aws/config` was R0) | Spec |
| 0.20 | 2026-12-07 | 004, 005 | `git push`, `gh pr merge` and recursive `rm` with an unresolved expansion, or inside unparseable shell, are R3 (`r3.unresolved_destructive`); detected by text, so such a mention inside an unparseable command is also denied | The target branch or path cannot be known; R3 is the only class no bot can approve | Spec |
| 0.21 | 2026-12-07 | 002, 004 | `git checkout -- .`/`.`/`-f`, `git restore`, `git reset --hard/--merge/--keep`, `git clean` (not `-n`), `git stash drop/clear`, `git branch -D/-f/-M/-C`, `git switch --discard-changes/-f` are R2 (`r2.git_discard`) | They drop uncommitted work, stashes or branches; R1 is for recoverable local writes | Spec |
| 0.22 | 2026-12-07 | 007 | A rule's `command` regex is matched per segment: `allow` rules must match every segment and never match unparseable commands; `escalate`/`deny` rules match the whole command or any segment | `^git status` must not allow `git status; <R2>` | Spec |
| 0.23 | 2026-12-07 | 012, 016 | Project membership answers escalation rows only; other cards need the caller's own session access (404 otherwise). `via_session` also needs edit access to the named parent, and a `via_session` accept fails closed (`409 policy_denied`) without a parked call it can classify. A bot acting with its owner's session grant (AC-070) keeps the owner's rights | Membership must not reach `AskUserQuestion`/`ExitPlanMode` or unclassifiable cards | Spec |
| 0.24 | 2026-12-07 | 009 | The bot-facing `args_summary.command` redacts credential option values, `KEY=value` assignments, auth/cookie headers, `-u`/`-H`/`-p` of HTTP and DB clients, URL userinfo and secret query parameters; an unsplittable command keeps only its first word | Commands can carry credentials and the summary leaves the server | Spec |
| 0.25 | 2026-12-07 | 022, 026 | Deliveries resolve the callback host once, require every address to be public, and connect to that IP with the original `Host` header and TLS SNI (closes DNS rebinding between check and connect); an unresolvable host fails the attempt as `callback_unresolvable` | FR-065 checked the name, but the transport resolved it again | Spec |
| 0.26 | 2026-12-07 | 013 | No background sweeper: an overdue `pending_bot` row with no waiter (e.g. after a restart) is declined as `system:timeout` when next read or answered | Escalation rows are workspace-scoped; a startup sweep would see only one workspace | Spec |
| 0.27 | 2026-12-07 | 019, 032 | Onboarding stores a callback only after the status and idempotency guards pass | A refused submission must not change the push target | Spec |
| 0.28 | 2026-12-07 | 003, 004 | An unquoted brace expansion (`{a,b}`, `{1..3}`) is an unresolved expansion: R2, or R3 for a push / PR merge / recursive `rm` | `cat {/etc/shadow,x}` and `cat .e{n,n}v` were R0 | Spec |
| 0.29 | 2026-12-07 | 005 | A glob that could expand to a secret file is at least R2 (`r2.glob_secret`): dot-basename globs, and globs overlapping a secret pattern in either direction (so `cat *` escalates) | `cat .e*` read `.env` without a card | Spec |
| 0.30 | 2026-12-07 | 001, 004, 005 | `2>&1`-style redirects no longer split a shell segment (shared splitter); `cd` inside the roots is R0, `cd` alone / `-` / `~` / outside is R2; recursive `rm` of an all-`*` glob in the root is `r3.rm_workspace_root` | Fewer false escalations on common commands; `rm -rf *` equals `rm -rf .` | Spec |
| 0.31 | 2026-12-07 | 004 | Known escalations kept: here-documents, every `$` expansion (`$?`, `$1`), unmodelled wrappers (`xargs`, `find -exec`), and relative paths after `cd` checked against the root; listed in docs/APPROVAL_POLICY.md | The classifier errs towards escalation; precision here needs a full shell parser | Spec |
| 0.32 | 2026-12-07 | 003, 004, 005 | Redirect parsing covers `>&word`/`<&word` (a file unless `word` is digits or `-`), `>|`, `<>`, `&>`, `&>>`, `{fd}>`; quoted brace members and history/zsh `=cmd` expansions are unresolved; unparseable shell is raised to the class of the redirect targets and secret files in its loose words; a table-driven test keeps each form at least as strict as its spaced equivalent | `>&/etc/passwd` and `{"/etc",x}` were R0; review asked for one systematic grammar pass | Spec |
| 0.33 | 2026-12-07 | 002, 005 | The shell tokenizer splits an unquoted `<`/`>` into its own operator word even inside a word (fd prefix only when the word so far is an fd); only operator words are redirects, so quoted `>` is literal. `git add` operands and `REV:path` of read subcommands get path and secret checks | `echo x>/etc/f` and `echo hi>.env` were R0/R1 | Spec |
| 0.34 | 2026-12-07 | 008, 011, 012 | An escalation row stores a call fingerprint (sha256 of the tool name and canonical-JSON input, or the card preview without input). A reused id resumes the row only for the same session and fingerprint; a different call reopens a final row as `pending_bot` (the old decision stays in `approval_audit`) or cancels a pending one as `system:superseded` first; an id owned by another session gets 400. Residual risk: a bot answer sent for the old call while the row is being reopened can land on the new call | Harness ids can repeat for a different call, which reused an earlier accept | Spec |
| 0.35 | 2026-12-07 | — | Sections 1, 3.7 and 5 are reworded without deployment identifiers; in row 0.1 a person's name is redacted as `[redacted]` | The ADR must follow the reference policy | Spec |
| 0.36 | 2026-12-07 | 005 | Supersedes 0.7 for R3: a session without a workspace is still denied (and audited) for an R3 call that does not depend on the roots; everything else keeps the normal card | R3 must not reach a human card only because a session has no workspace | Spec |
| 0.37 | 2026-12-07 | 001, 002 | Known gap: Codex and Antigravity elicitation hooks pass no tool name and are not gated; Cursor and generic agent hooks pass no `tool_input` and always classify R2. The hooks are not extended here | Docs claimed every native hook is gated | Spec |
| 0.38 | 2026-12-07 | 020, 031 | The outbox dispatcher serves only the default workspace, like escalation rows | Same limit as 0.26 | Spec |
| 0.39 | 2026-12-07 | 031 | A push POST times out after at most half the claim lease, and a claim takes only as many rows as finish within 80% of the lease | A slow batch could outlive its lease and be delivered twice | Spec |
| 0.40 | 2026-12-07 | 005, 013 | An unexpected error inside the gate shows the normal card; it never approves | Fail safe | Spec |
| 0.41 | 2026-12-07 | 032 | An idempotent onboarding re-submit that changes the callback writes a `callback_changed` audit row (type only, no URL) | A push target change must be auditable | Spec |
| 0.42 | 2026-12-07 | 011 | A hook still waiting on an id whose row was reopened for another call returns `cancel` and never finalises or claims that row; `claim` also requires the waiter's call fingerprint | Without it, the earlier call took the later call's verdict | Spec |
| 0.43 | 2026-12-07 | 005 | A resolved path under the macOS data volume (`/System/Volumes/Data/…`, where `/home` links) is matched against the protected-write globs as the path it is linked from, so a user-data write is not `/System/**` R3 | With 0.36, a write to `/home/...` in a session without a workspace was denied on macOS instead of reaching the owner card | Spec |
| 0.44 | 2026-12-08 | 008 | Web shows a non-interactive pending_bot indicator ("Waiting for project bots" + count, tool name and rule id per item) from the snapshot's `pending_approvals`; no approve/deny affordance, clears on the next snapshot refresh or reload once a bot answers | Tester UX gap: escalated sessions looked idle | Spec |
| 0.45 | 2026-12-08 | 005 | Protected-write matching keeps the original resolved path and ADDS linked views: data-volume paths gain `/X` plus firmlink root spellings (`…/Data/private/etc/hosts` → `/etc/hosts` and `/private/etc/hosts`); `/System/**` alone is judged on the mapped views only for data-volume paths; `/var/db/**` and `/var/root/**` added to the default protected globs (0.46: not all of `/var`). `…/Data/private/etc/hosts` stays `r3.protected_path` deny under the default policy and a `R2: allow` project override; `…/Data/home/dev/x.txt` stays non-R3 | Review 1 blocker: the 0.43 strip replaced the path, so a firmlink alias downgraded a protected system write to R2 and a project override could auto-approve it | Spec |
| 0.46 | 2026-12-08 | 001, 002, 005 | The default protected globs name `/var/db/**` and `/var/root/**` instead of `/var/**`; writes under the macOS temp dir (`/private/var/folders/…`) keep their 0.42 classes (R1 inside roots, R2 outside) | `/var/**` from 0.45 made every write in a `$TMPDIR` workspace R3 deny (found by Spec in the tester gate) | Spec |
| 0.47 | 2026-12-18 | 026, 032 | Move `callback_auth` from MCP onboarding to a human-only REST route | Reduce exposure of the callback Bearer token | PR #248 |
| 0.48 | 2026-12-28 | 026, 032 | A host-local file is a second way to set `callback_auth` for accounts created by `project_provision` (off by default). MCP still rejects the field, and a human still sets the value and its URL | Issue #260 lets a delegated orchestrator register routine callbacks | Issue #260; Spec review pending |
| 0.50 | 2027-01-02 | 020, 021 | Only HTTP 401, 403, 404, 410 and permanent account or target errors dead-letter after one attempt; other failures are retried. Without `OMNIGENT_CHAT_AGENT_SECRET`, account rows wait and use no attempt. An account without a usable callback is skipped and logged once per reason | Temporary 4xx answers and a missing server secret dropped events; the text described ten tries for every failure | Issue #379; Spec review pending |
