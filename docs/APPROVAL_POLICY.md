# Approval policy and bot push

Fork feature (ADR-0012, `specs/auto-approvals/ADR-0012-auto-approvals.md`).

Before a harness tool-permission card is created, the server decides it with an
approval policy. Reads and workspace writes are approved without a card. Risky
calls go to the bots of the session's project. Dangerous calls are denied. The
human only sees a card when a project has no member bots.

## Where it runs

The gate runs in `_publish_and_wait_for_harness_elicitation`
(`omnigent/server/routes/_sessions/orchestration.py`). It decides hooks that pass
a tool name: Claude Code and the other `pre_tool_use` native hooks, Cursor, Pi
and the generic agent hook. Cursor and generic hooks send no `tool_input`, so
they always classify R2. Codex and Antigravity elicitation hooks pass no tool
name and are not gated; their cards reach the human. It decides only cards with
`phase: pre_tool_use` and a `*_native_permission` policy name. `AskUserQuestion` and `ExitPlanMode` are
real questions and always reach the human. The Codex question "Implement this
plan?" and Qwen's `exit_plan_mode` are plan reviews like `ExitPlanMode`. Cursor's
`AskQuestion` and Qwen's `ask_user_question` are questions like `AskUserQuestion`.

Inputs are only the tool name, the structured tool arguments, the session's
workspace roots, and the project id. Model text and tool descriptions are never
inputs, so a prompt injection cannot change a decision. A session without a
workspace is gated only for R3: a call that is R3 without roots (for example
`git push --force`) is denied and audited; everything else shows the card.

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

A word whose value is only known after shell expansion cannot be checked against
the roots: `$VAR`, `${VAR}`, `$(...)`, backticks, an unquoted brace expansion
(`{a,b}`, `{1..3}`), a `~user` that does not resolve, and a glob that is
absolute or uses `..`. Such a command is at least
R2 (`r2.unresolved_expansion`), so `cat "$HOME/.ssh/x"` or `echo x > $DIR/f`
escalates. A push, `gh pr merge` or recursive `rm` with such a word, or inside
unparseable syntax, is R3 (`r3.unresolved_destructive`), for example
`git push origin $BR` or `rm -rf $HOME`. A `$` in single quotes, an escaped `\$`
and a workspace-relative glob such as `src/*.py` stay literal.

A glob that could expand to a secret file is at least R2 (`r2.glob_secret`): a
glob basename starting with `.` (`.e*`), or one that overlaps a secret pattern
(`*.pem`, `id_rsa*`, and also `*` or `*.json`). `rm -rf *` and `rm -rf ./*` in
the workspace root are R3 like `rm -rf .`. `cd` inside the roots is R0; `cd`
alone, `cd -`, `cd ~` and `cd` out of the roots are R2. A descriptor
duplication such as `2>&1` is part of the redirect, not a `&` separator.

Every bash redirect form names its file the same way: `>`, `>>`, `>|`, `<>`,
`&>`, `&>>`, `n>`, `{fd}>`, and `>&word`/`<&word` when `word` is not a
descriptor number or `-`. An unquoted `<` or `>` is an operator even inside a
word, so `echo x>/etc/f` is checked like `echo x > /etc/f`; a quoted or escaped
`>` (`"a>b"`, `a\>b`) is literal. `git add <path>` and `git show REV:path` get
the same path and secret-file checks as `cat`. A brace expansion counts even with quoted members
(`{"/etc",x}`). History (`!!`) and zsh `=cmd` expansions are unresolved. Shell
the parser cannot follow (here-documents, `$'..'`, line continuations,
substitutions) is R2, raised to the class of any redirect target or secret file
its words reveal, so it is never weaker than the same command written plainly.

Local git commands that throw work away are R2 (`r2.git_discard`):
`git checkout -- .`, `git checkout -f`, `git restore`, `git reset --hard`,
`git clean` (not `-n`), `git stash drop`/`clear`, `git branch -D`.

Commit messages, search patterns and the arguments of read, git and gh commands
are data, so they may name a protected port or a deploy. The port, deploy and send
rules still apply to what is run or contacted: assignments and wrappers before the
command, options that take a program (`rg --pre`, `find -exec`, `git rebase -x`,
`git -c`), remote hosts, and text that is piped into a shell or another program.

Assignments that can start a program or load other config are R2
(`r2.command_environment`): `GIT_*` except author, committer and similar plain
settings, `LESS*`, `PATH`, `LD_PRELOAD`, and pagers or editors other than `cat` and
`true`. Git pointed at another repository (`--git-dir`, `--bare`, `-C` into a bare
repository) is R2 (`r2.git_repository_override`).

`.git/hooks`, `.git/modules`, the git config files and `.git` itself are protected
(R3), also as the target directory of `cp`, `mv`, `ln` or `rm`. Protected and secret
names are compared without regard to case.

`.omnigent` itself is protected in the same way, because copying into it or
replacing it can replace the policy file. `cd` into `.git` or `.omnigent` is R2.

`HOME`, `XDG_*`, `BROWSER`, `PS4` and shell startup files (`bash --rcfile`) are R2
too, unless the command loads no settings or runs the workspace's tests. A script
with arguments (`bash x.sh -c ls`) is judged as a script. Files that git reads into
a commit or its output (`git commit -F`, `git blame --contents`) are checked like
`cat`, and `> /dev/tcp/host/port` is checked like a network target.

A known command named by a path outside the usual program directories (`./cat`,
`sub/git`) is R2 (`r2.other_program`), as is `env -P`. `time -o FILE` is checked as a
write to `FILE`.

### Known limitations

The classifier errs towards escalation. These cases escalate (R2) although they
are often harmless:

- Here-documents and here-strings, e.g. a commit message passed with
  `git commit -F - <<EOF`, are unparseable shell.
- Any `$` expansion, including `$?`, `$$`, `$1` and `$PWD`, even in an argument
  that is not a path.
- Commands run through wrappers the parser does not model, such as `xargs`,
  `parallel` or `find -exec`, and any command outside the built-in lists.
- After `cd dir`, later relative paths are still checked against the workspace
  root, so `cd src && cat ../x` escalates.

The R3 check for a push, PR merge or recursive `rm` inside unparseable shell
looks at the text, so a command that only mentions `git push` inside a
substitution or here-document is denied.

## Policy files

The global default ships as `omnigent/policies/approval_default.yaml`. A server
can replace it in the server config:

```yaml
approval_policy:
  enabled: true                    # false: only the human answers permission cards
  escalation_timeout_seconds: 900  # overrides the policy file
  policy_file: /srv/omnigent/approval-policy.yaml  # only this file may change R3
```

Setting `settings.enabled` to `false` in the global policy file also routes every
card to the session owner. Project overrides cannot disable the gate.

With the gate off, only the human answers permission cards: native tool
permissions, Codex command approvals and `Bash`. A bot gets `404`. Questions and
plan reviews stay answerable with the caller's own session access.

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

A rule's `command` regex is matched per shell segment. An `allow` rule must
match every segment and never matches a command with substitutions, so
`^git status` does not allow `git status; curl ...`. `escalate` and `deny`
rules match the whole command or any segment.

A project file can never loosen R3: `classes.R3` other than `deny` makes the
file invalid, and a project rule that matches an R3 call is clamped to `deny`.
An invalid project file is logged as an error and the global policy applies.

## Escalation to project bots

Members of project P are agent accounts that are not revoked, have P in
`project_ids`, and whose onboarding row for P is `active` (or that have no
onboarding row). Bots of different owners are included.

With the feature flag `agent_approval_membership` on (default off), a member also
needs `approval_member: true`, the default for every account. The account's human
owner sets it on create or with `PATCH /v1/agent-accounts/{id}`. With `false` the
bot keeps its pushes but cannot list or answer escalations. While the flag is
off, creating an account with `false` and any `PATCH` of the field get `409`. Turn
it on only after the database migration and once every server runs this version;
older servers cannot enforce the opt-out.

An unscoped account (`project_ids` is null) is not a member: it does not make
the gate escalate and cannot answer an escalation. It still receives
[bot pushes](#bot-push) for the projects its owner owns, once its callback is
usable: a URL plus a signing secret (`omnigent_signed`, also when no type is
set) or a stored `callback_auth` (`grokbot_routine`).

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
Membership answers escalations only: other cards of the session, such as
`AskUserQuestion` or `ExitPlanMode`, need the caller's own session access
(otherwise `404`). The server recognizes them by fields the harness or hook route
sets, never by the preview or tool input. A Claude SDK runner that predates the
plan-review field sends `ExitPlanMode` as an ordinary permission card, so only
the human can answer it until the runner is updated.

| Card | Field that marks the question |
| --- | --- |
| Claude, Kimi native | `tool_name` from the CLI's permission hook |
| Cursor native `AskQuestion` | `operation_type: question` with structured questions |
| Qwen native and SDK | the CLI's own tool name (MCP tools carry an `mcp__` prefix) |
| Claude SDK | the executor's callback for the built-in tool |
| Kimi SDK | Kimi's plan and question option ids, for the matching built-in tool |
| Codex | the request method, and the request id of "Implement this plan?" |

Qwen question cards only pass on approve or reject, not a selected answer.

Only the human answers a question that has no such field:

- Generic ACP agents (`acp` harness): the card carries only a title that the
  agent writes freely.
- Kiro, Goose and Hermes native: the mirror sends only the prompt text.
- Cursor, Goose and Copilot SDK, and Devin permission prompts: every card asks
  to run a tool. Devin's own questions use a separate question card.
- Kimi SDK cards with missing or repeated option labels, and Kimi or Qwen SDK
  runners that predate the marker.

The `command` in the bot-facing `args_summary` is redacted: values of
`--token`/`--password`/`--api-key`-style options, `KEY=value` assignments,
`Authorization`/`Cookie` headers, `-u`/`-H`/`-p` values of HTTP and database
clients, URL userinfo and secret query parameters become `[redacted]`.

A lead session can answer its own child with the `sys_session_answer_child`
tool. It calls the resolve route with `?via_session=<parent id>`, under the
same rules. The caller needs edit access to the parent as well as the child.
An accept through `via_session` fails closed (`409 policy_denied`) when the
server holds no parked tool call it can classify.

Without an answer within `escalation_timeout_seconds` the call is declined by
`system:timeout`. A session with no project, or a project without member bots,
keeps the normal owner card for R2.

There is no background sweeper. The waiting hook declines at the deadline; if
the server restarted meanwhile, the overdue row is declined as `system:timeout`
the next time it is read (`approvals_pending`, `get_elicitation`) or answered
(`409 already_resolved`). Until then the row stays `pending_bot` in the
database.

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
dispatcher task delivers them. Like escalation rows, the dispatcher
serves only the default workspace. Each POST times out below half the claim lease,
and a claim takes only as many rows as fit in that lease.

What happens after a failed attempt depends on the failure:

| Failure | Result |
| --- | --- |
| Timeout, connection or DNS error, or any HTTP answer that is neither 2xx nor in the next row (for example 400, 408, 409, 422, 423, 425, 429, 5xx) | Retried with exponential backoff and jitter (10 attempts, 1 h cap), then `dead_letter` |
| HTTP 401, 403, 404, or 410 | `dead_letter` after one attempt |
| The account or target cannot receive the event: `no_signing_secret`, `callback_auth_missing`, `account_revoked`, `no_callback`, `out_of_scope`, `callback_rejected`, `bad_payload`, `target_unconfigured` | `dead_letter` after one attempt |
| The server has no `OMNIGENT_CHAT_AGENT_SECRET` | Rows for agent accounts stay `pending` and use no attempt. They are delivered once the secret is set again. Server-level targets do not need the secret and are still served. The server logs one warning at start if an account has a callback. |

`bot_push.test` is sent once and never retried. `bot_push_retry` moves a
`dead_letter` row back to `pending`.

An account without a usable callback is skipped: no row is written, so nothing
appears in its delivery log. The server log has one line per account and reason,
`bot_push skips account=<id> reason=<reason>`, and not one per event. It repeats after
a server restart, or when the callback worked in between. The reason is
`no_callback` (no URL, pull only), `no_signing_secret`, or `callback_auth_missing`.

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

With [MCP Events](mcp.md#mcp-events) turned on, a callback can also ask for
`provider.failover`, `chat.mention`, `ci.pr_checks_settled`, `onboarding.approved`,
and `onboarding.rework`. It gets them only if `events` names them. A mention goes
only to the mentioned bot, never to a server-level target.

### Callback setup (onboarding)

Pass the callback to `onboarding_submit_answers`:

| Argument | Meaning |
| --- | --- |
| `callback_url` | `https` URL on a public host (FR-065). Also accepted as an answer. |
| `callback_type` | `omnigent_signed` (default) or `grokbot_routine` |
| `events` | Event subscriptions. Omitted means every event in the table above. |

For `grokbot_routine`, a human account owner or admin sets the Bearer token
with `PATCH /v1/agent-accounts/{id}/callback-auth`. Send a JSON object with
one string field, `callback_auth`. Set it before approving onboarding so the
`bot_push.test` delivery can authenticate. The server encrypts the token and
returns only the account ID and storage status. Until it is set, session events
skip the account and the `bot_push.test` delivery reports `callback_auth_missing`. MCP rejects `callback_auth` on
`onboarding_submit_answers` with `invalid_arguments`.

The first `omnigent_signed` callback returns `bot_push.signing_secret` once.
Store it. `bot_push_rotate_secret` issues a new one, also shown once; the old
secret keeps signing for 10 minutes. When the owner approves onboarding, the
server sends one `bot_push.test` to that bot only and returns the result as
`push_test` in the approve response.

`onboarding_get_guide` repeats these steps under `bot_push`.

For an account that `project_provision` created, the owner or a delegated
orchestrator can set the callback with `onboarding_register_callback`, and
approval needs a delivered `bot_push.test`. See
[Provision a project and its bots](agent-onboarding.md#provision-a-project-and-its-bots).

The URL is checked (FR-065) when it is stored and again before each delivery. At
delivery the host name is resolved once, every address must be public, and the
request connects to that address while the `Host` header and TLS server name
(SNI) keep the name, so certificates are still checked against it. A name that
rebinds to an internal address between the check and the connect is refused
(`callback_rejected`).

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
