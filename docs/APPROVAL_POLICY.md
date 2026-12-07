# Approval policy and bot push

Fork feature (ADR-0012, `specs/auto-approvals/ADR-0012-auto-approvals.md`).

Before a harness tool-permission card is created, the server decides it with an
approval policy. Reads and workspace writes are approved without a card. Risky
calls go to the bots of the session's project. Dangerous calls are denied. The
human only sees a card when a project has no member bots.

## Where it runs

The gate runs in `_publish_and_wait_for_harness_elicitation`
(`omnigent/server/routes/_sessions/orchestration.py`). Every native harness
permission hook passes through it: Claude Code, Kimi, Devin, Cursor, Codex, Pi,
and the generic agent hook. It decides only cards with `phase: pre_tool_use` and
a `*_native_permission` policy name. `AskUserQuestion` and `ExitPlanMode` are
real questions and always reach the human.

Inputs are only the tool name, the structured tool arguments, the session's
workspace roots, and the project id. Model text and tool descriptions are never
inputs, so a prompt injection cannot change a decision. A session without a
workspace is not gated.

## Risk classes

| Class | Meaning | Default |
| --- | --- | --- |
| R0 | Read inside the workspace roots (`Read`, `Grep`, `git status`, `cat`, tests) | allow |
| R1 | Write inside the workspace roots (`Edit`, `Write`, `mkdir`, local `git commit`) | allow |
| R2 | Network, installs, paths outside the roots, `gh pr create`, unparseable shell | escalate |
| R3 | Push or merge to a protected branch, force push, secrets, deploys, `sudo`, writes to production state or the policy files | deny |

Paths are resolved with `realpath`, so `..` and symlink escapes leave the roots.
A compound shell command (`a && b | c`) takes the riskiest class of its parts;
shell syntax the parser cannot follow is R2.

## Policy files

The global default ships as `omnigent/policies/approval_default.yaml`. A server
can replace it in the server config:

```yaml
approval_policy:
  enabled: true                    # false: every card goes to the session owner
  escalation_timeout_seconds: 900  # overrides the policy file
  policy_file: /srv/omnigent/approval-policy.yaml  # only this file may change R3
```

A project may override `classes` (R0–R2), `rules`, and
`settings.escalation_timeout_seconds`. The first file that exists wins:

1. `<project workspace>/.omnigent/approval-policy.yaml`
2. `<data dir>/approval-policies/<project_id>.yaml`

```yaml
version: 1
settings:
  escalation_timeout_seconds: 300
classes:
  R2: escalate
rules:
  - id: allow-gh-pr-comment
    tool: [Bash]
    match: {command: '^gh pr comment\b'}
    action: allow
```

A project file can never loosen R3: `classes.R3` other than `deny` makes the
file invalid, and a project rule that matches an R3 call is clamped to `deny`.
An invalid project file is logged as an error and the global policy applies.

## Escalation to project bots

Members of project P are agent accounts that are not revoked, have P in
`project_ids`, and whose onboarding row for P is `active` (or that have no
onboarding row). Bots of different owners are included.

An R2 call in a project with members creates an escalation in state
`pending_bot`. No human card is shown. Every member is notified:

1. Pull: MCP `approvals_pending` (`GET /v1/approvals/pending`). MCP
   `get_elicitation` on one id shows `state: pending_bot` and the `approval`
   block.
2. Push: an `approval.requested` delivery to every member with a callback (see
   [Bot push](#bot-push)).
3. Manager webhook, when enabled: `session.awaiting_decision`.

Answer with MCP `answer_elicitation` or
`POST /v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve`. The first
answer wins. A later answer gets `409 already_resolved`. A bot outside the
project gets `404`. No bot can approve an R3 call (`409 policy_denied`).

A lead session can answer its own child with the `sys_session_answer_child`
tool. It calls the resolve route with `?via_session=<parent id>`, under the
same rules.

Without an answer within `escalation_timeout_seconds` the call is declined by
`system:timeout`. A session with no project, or a project without member bots,
keeps the normal owner card for R2.

## Audit

Every decision writes one `approval_audit` row: session, elicitation, project,
tool, class, `rule_id`, outcome, `decided_by`, and the policy hash. `decided_by`
is `policy:<rule_id>`, `agent:<account_id>/<handle>`, `session:<id>`,
`system:timeout`, or the human user. With the manager webhook enabled, a
`session.decision_resolved` event carries the same `approval` block. Audit rows
never hold tokens, secrets, model text, or file contents.

## Bot push

The server pushes session events to every member bot with a callback. Rows go to
the `chat_agent_outbox` table, one per event and bot, and survive a restart. A
dispatcher task delivers them, retries with exponential backoff and jitter (10
attempts, 1 h cap), then sets `dead_letter`.

| Event | When |
| --- | --- |
| `approval.requested` | An R2 call was escalated to the project bots |
| `approval.resolved` | The escalation was answered or timed out |
| `session.awaiting_decision` | A session in the project waits for an answer |
| `session.completed` | A turn finished |
| `session.failed` | A turn failed (error code only) |
| `session.result_ready` | The final assistant message of a top-level session has a `RESULT` block |
| `bot_push.test` | Sent once when onboarding becomes active |

Payloads carry ids, the class, `rule_id`, the tool name, and a structured
argument summary. They never carry model text.

### Callback setup (onboarding)

Pass the callback to `onboarding_submit_answers`:

| Argument | Meaning |
| --- | --- |
| `callback_url` | `https` URL on a public host (FR-065). Also accepted as an answer. |
| `callback_type` | `omnigent_signed` (default) or `grokbot_routine` |
| `callback_auth` | Bearer value for `grokbot_routine`. Encrypted at rest, never returned or logged. |
| `events` | Event subscriptions. Omitted means every event. |

The first `omnigent_signed` callback returns `bot_push.signing_secret` once.
Store it. `bot_push_rotate_secret` issues a new one, also shown once; the old
secret keeps signing for 10 minutes. When the owner approves onboarding, the
server sends one `bot_push.test` to that bot only and returns the result as
`push_test` in the approve response.

`onboarding_get_guide` repeats these steps under `bot_push`.

### `omnigent_signed` deliveries

```text
POST <callback_url>
Content-Type: application/json
X-Omnigent-Event-Id: <stable per event and bot>
X-Omnigent-Event-Type: approval.requested
X-Omnigent-Delivery-Attempt: 1
X-Omnigent-Timestamp: 1765100000
X-Omnigent-Signature: v1=<hex>[, v1=<hex of the previous secret during a rotation>]

{"event_id": "...", "event_type": "approval.requested", "event_version": 1,
 "project_id": "...", "session_id": "...", "occurred_at": 1765100000,
 "data": {"elicitation_id": "...", "risk_class": "R2", "rule_id": "r2.network_command",
          "tool_name": "Bash", "args_summary": {"command": "curl https://example.com"},
          "resolve": {"method": "POST", "path": "/v1/sessions/.../resolve"}}}
```

The signature is `HMAC_SHA256(secret, timestamp + "." + raw_body)`. A receiver
must:

1. Reject a timestamp more than 300 s from its clock.
2. Accept the request when any `v1=` value matches.
3. Drop a repeated `X-Omnigent-Event-Id`. A retry keeps the same id.

```python
import hashlib
import hmac
import time

SEEN: set[str] = set()


def accept(headers: dict[str, str], raw_body: bytes, secret: str) -> bool:
    timestamp = headers["X-Omnigent-Timestamp"]
    if abs(time.time() - int(timestamp)) > 300:
        return False
    message = timestamp.encode() + b"." + raw_body
    expected = "v1=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    offered = [part.strip() for part in headers["X-Omnigent-Signature"].split(",")]
    if not any(hmac.compare_digest(expected, value) for value in offered):
        return False
    event_id = headers["X-Omnigent-Event-Id"]
    if event_id in SEEN:
        return True  # already handled; answer 2xx so it is not retried
    SEEN.add(event_id)
    return True
```

`omnigent.server.bot_push.verify_signature` is the same check on the server
side and is what the tests use.

### `grokbot_routine` deliveries

```text
POST <callback_url>
Authorization: Bearer <callback_auth>
X-Omnigent-Event-Id: <stable per event and bot>

{"session": "...", "ticket": "approval", "message": "<elicitation id>",
 "event_id": "...", "event_type": "approval.requested", "project_id": "...",
 "link": "https://omnigent.example.com/approve/<session>/<elicitation>"}
```

`ticket` is the event kind (`approval`, `approval_resolved`,
`awaiting_decision`, `completed`, `failed`, `result_ready`, `test`). `message` is
an id or a short status, never model text. This replaces calling
`notify-spec.sh` by hand.

### Server-level targets

A server can add `grokbot_routine` targets that are not agent accounts. A target
is inert while either env var is unset.

```yaml
bot_push:
  enabled: true
  max_attempts: 10
  backoff_cap_seconds: 3600
  rotation_overlap_seconds: 600
  targets:
    - name: routine
      type: grokbot_routine
      url_env: ROUTINE_WEBHOOK_URL
      key_env: ROUTINE_WEBHOOK_KEY
      project_ids: [<project id>]   # omit for every project
      events: [approval.requested]  # omit for every event
```

### Delivery log and retry

| Tool | Route |
| --- | --- |
| `bot_push_deliveries` | `GET /v1/chat/agent-accounts/{id}/deliveries` (`self` for the calling bot), `GET .../agent-accounts/deliveries` |
| `bot_push_retry` | `POST /v1/chat/agent-accounts/{id}/deliveries/{event_id}/retry` |
| `bot_push_rotate_secret` | `POST /v1/chat/agent-accounts/{id}/push-secret/rotate` |

The same routes exist under `/v1/agent-accounts`. A bot sees its own account,
an owner the accounts it owns, and an admin every account. Entries show the
event, status, attempts, last HTTP code, and next attempt; never the payload or a
secret.

Callbacks must be `https` on a public host. For local tests only,
`OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST=1` admits `localhost` and `127.0.0.1`.
