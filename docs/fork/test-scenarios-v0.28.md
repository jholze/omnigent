# Test scenarios for the prod release 0.28.0.dev0 (main `70aeea6b46`)

Release under test: `jholze/omnigent` main `70aeea6b46774f907e8530e9b90bce4ea670937b`, deployed to prod 6767 on 2026-12-30 at 09:59 (Europe/Berlin).
Previous prod: `4e4444d4ba` (deployed 2026-12-26 05:37). Everything merged in between is in scope: the fork PRs #286, #288, #290, #291, #293, #294, #296, #298–#306, #308, #310, #311, #320, #223, #239, #103, #297 (upstream sync v0.27.0+), #131, #321, #208, #328 and #129, plus the MCP modernization epic #268.
Run date: 2026-12-30, 18:20–18:45 (Europe/Berlin).

## Test setup

- **Prod 6767** (MacBook, system LaunchDaemons `system/ai.omnigent.server` pid 16878 and `system/ai.omnigent.host` pid 12530): read-only and smoke checks only. One throwaway project `TESTDATEN-obas178-prod-smoke` and one session `eb9109c7a8604fa9b35ee485c2e26f48` were created; the session was archived, not deleted. No restart, no config change, no webhook touched. Ports 6791, 6792 and 6794 were not touched. The bot account `klara` was left alone.
- **Test instance 6799**: the installed prod package (`omnigent 0.28.0.dev0 (70aeea6b)`, including the local Qwen secrets patch) on port 6799, which was free before the start. Own data dir `/Users/jholze/.local/share/omnigent-obas178-6799`, own accounts DB, own host `obas178-test-host` (`8a33ec5387df47ff8cd0ec1c0425397e`) with its own host id. Features on: `factory,spaces,agent_onboarding,session_worktree_default,team_chat,mcp_feedback,ci_status`, plus `provisioning.enabled: true` and `mcp_events.enabled: true` in its config. Model for test sessions: local Ollama `qwen3.5:9b` (no cost).
- **Unit and integration suites** on the deploy checkout at `70aeea6b46`: `uv run --group test --with asgiref python -m pytest`.
- MCP calls used the owner's CLI login token on prod and the test admin login on 6799. No token was printed.

## Result matrix

| ID | Scenario | Where | Result | Evidence |
|---|---|---|---|---|
| S01 | Prod health and version | Prod | PASS | `/health` 200; `omnigent --version` = `0.28.0.dev0 (70aeea6b, built 2026-12-30T08:58:05Z)`; `/v1/info` `server_version` 0.28.0.dev0 |
| S02 | Unauthenticated and bad-token access is refused | Prod | PASS | `/mcp` without token 401, with invalid token 401, `GET`/`POST /v1/projects` without token 401 |
| S03 | MCP tool list | Prod | PASS | 60 tools; the flagged tools (feedback, provisioning, chat) are absent because their flags are off |
| S04 | MCP protocol 2026-07-28 and unknown tool | Prod | PASS | `tools/list` works with header `MCP-Protocol-Version: 2026-07-28`; unknown tool returns `-32602 Unknown tool: no_such_tool_obas178` |
| S05 | Structured tool results and error hints (#290) | Prod | PASS | With 2025-06-18, 28 tools carry `outputSchema` and results carry `structuredContent`; `get_session` on a bad id returns `retryable` hint "Check session_id against list_sessions…" |
| S06 | Untrusted-content fence (#262) | Prod | PASS | Read tools return text inside `<untrusted_content>`; chat tools use `<untrusted_chat_content>` |
| S07 | Throwaway project and session, archive | Prod | PASS | Project `dda86e8e…` created; session `eb9109c7…` created idle in worktree `worktree-547b82f9`, then `archived: true` |
| S08 | Session worktree default | Prod + 6799 | PASS | Both new sessions got their own worktree on a generated `worktree-xxxxxxxx` branch |
| S09 | `idempotency_key` replay and conflict (#291) | 6799 | PASS | Repeated `create_session` with key `obas178-create-2` returned the same session id and `idempotent_replay: true`; same key with other arguments gave `idempotency_conflict`, `retryable: false` |
| S10 | `send_message` replay and implicit 60 s dedupe | 6799 | PASS | Same key returned `idempotent_replay: true`, `dedupe_mode: idempotency_key`, reply PONG, session items unchanged; identical unkeyed repeat returned `dedupe_mode: payload_hash` |
| S11 | Policy-denied message is checked again (#293, known as OBAS-161) | 6799 + suite | PASS | Denied repeats (with key, without key, `wait: true`) never carried `idempotent_replay`; the policy error was logged again on each attempt (12 → 18 log lines). `test_a_message_the_policy_refused_is_checked_again` passed. The known bug is fixed on this release |
| S12 | Progress notifications while `send_message` waits (#294) | 6799 | PASS | SSE response with 5 `notifications/progress` ("waiting…", "turn running" at 0/15/30 s, "turn finished (33s … 1 item)"), final result reply "PONG" |
| S13 | MCP Events (#296, #302) | 6799 (on), Prod (off) | PASS on 6799 / deployed but disabled on Prod | 6799: `events/list` lists 12 events; after a turn, `events/poll` for `session.completed` returned the event for session `53349d8f…`. Without the extension declaration: `-32601`. Prod: `events/list` → `-32601 Method not found` |
| S14 | Agent feedback `send_feedback`, `feedback_digest` (#310) | 6799 (on), Prod (off) | PASS on 6799 / deployed but disabled on Prod | `send_feedback` → `recorded: true`; digest lists the report, a provoked `not_found` and an `idempotency_conflict` with fix hints; `GET /v1/mcp-feedback/digest` 200. Prod tool list has neither tool |
| S15 | `project_provision` (#308) | 6799 (on), Prod (off) | PASS on 6799 / deployed but disabled on Prod | Dry run returned a plan; confirmed card created project `2458cba5…` and two bot accounts (`created`, onboarding `invited`); repeat returned `existing` for both; credential files are `-rw-------` (0600) |
| S16 | `onboarding_delegate`, `onboarding_register_callback` (#308) | 6799 | PASS | Delegate grant: both bots show orchestrator `testdaten-obas178-lead`; `onboarding_status` returns a `verification` list; admin-preset lead sees `onboarding_register_callback` (dry run ok), lead-preset coder does not; human-only tools hidden from bot tokens. Callback registration was only dry-run (no webhook touched) |
| S17 | Team chat (#team_chat) | 6799 (on), Prod (off) | PASS on 6799 / disabled on Prod | `chat_post` to `general` stored and `chat_read` returned it; DM to the provisioned lead opened. Prod `features.team_chat` false |
| S18 | Bot push, read-only | Prod | PASS (read-only) | `bot_push_deliveries` 200: 100 rows, 99 `dead_letter`, 1 `delivered`. No retry, no send. The dead-letter share is an observation, not judged here |
| S19 | `omnigent ci run` | 6799 | PASS | `ci_7fcaf4aa4149` "TESTDATEN obas178 unit": passed, shown in the session's `ci_runs` |
| S20 | `omnigent ci run` with `--name` > 120 chars (#329) | 6799 | FAIL (known, #329) | Pydantic `ValidationError: CiRun.name … at most 120 characters` with traceback. Issue #329 is open; no duplicate filed |
| S21 | Chrome DevTools MCP by default (#239) | 6799 | PASS | Runner log: "MCP server 'chrome-devtools': discovered 37 tool(s)" for the test session |
| S22 | Reasoning effort via MCP (#284, #286) | 6799 | PASS | `manage_session_write` set `reasoning_effort: low`, `reasoning_effort_source: caller`; `default` cleared it |
| S23 | Approval watcher (#131) | suite | PASS | `tests/scripts/test_approval_watcher.py` passed (in the run with 513 passed, 3 skipped). Not enabled on prod, as the PR requires |
| S24 | `github_policy` `unparseable_action` and UX git guards (#129) | suite | PASS | `tests/policies/builtins/test_github.py` passed; suite total 537 passed |
| S25 | CI status contrast (#321) and CI status view (#320) | Prod | SKIPPED | `ci_status` is off on prod; visual contrast check needs a browser session. Covered by the PR's browser test only |
| S26 | Local review mode ADR (#208) | – | SKIPPED | Design document only, no code |
| S27 | UI preview builds only upstream (#328) | repo | PASS | Both jobs in `.github/workflows/ui-preview-build.yml` have `if: github.repository == 'omnigent-ai/omnigent'` |
| S28 | `deploy-local.sh` with system LaunchDaemons (PR #331) | repo, read-only | FAIL (known, fix in open PR #331) | main's `scripts/fork/deploy-local.sh` only addresses `gui/<uid>/ai.omnigent.*`; prod runs `system/ai.omnigent.*`. The deploy on 30.12. used the fixed script from PR #331 (`72d4683b89`), which detects `system/<label>`. PR #331 is not merged |
| S29 | Orphan reaper detects system daemons | Mac, dry run | PASS | `orphan-reaper.py` dry run: `host_pid=12530` (the system host daemon), `kills=0`; the 29.12. change adds `launchctl print system/<label>` |
| S30 | Qwen secrets fallback (local patch, not in main) | Prod install | PASS | Installed `omnigent/onboarding/secrets.py` sha256 prefix `6d2efc5f76a8ead8` equals `secrets.py.patched-20261230`; main's file equals the unpatched copy (`326dad40353cb96d`). Diff adds the keychain-miss fallback to the 0600 file backend |
| S31 | Model routing / reviewer model (Grok never as reviewer) | Prod config | PASS (config only) | Reviewer agents `omnigent-reviewer` and `reviewer` use `claude-opus-5-5`; fallback chains list DeepSeek and Qwen only. No code gate found that forbids Grok as reviewer; the rule is enforced by configuration and process |
| S32 | Account cleanup fixes (#298, #299, #303, #304, #306) | – | SKIPPED | Deleting users or OIDC moves are destructive; not run on prod or the test instance |
| U01 | Upstream: permission hierarchy, COMMENT < EDIT (#297 reconciliation, comment-only level) | suite | PASS | `tests/stores/test_permission_store.py` and `test_permission_comment_level.py`: 513 passed, 3 skipped, 0 failed |
| U02 | Upstream: label-only projects removed, projects always have an id | Prod | PASS | `/v1/projects` and `/v1/sessions/projects` each return 13 projects, all with `id` |
| U03 | Upstream: side chat from here (#16887) | Prod | SKIPPED | Present in the built web UI bundle, but flag `side_chat_anchors` is off on prod; UI flow not exercised |
| U04 | Upstream: Interrupt and send | Prod | SKIPPED | Present in the built web UI bundle; needs an interactive UI session, not exercised |
| U05 | Upstream: CLI `--project` for `omnigent claude`/`codex`, `--host-type managed`, `--mcp-service` | CLI | PASS (flags present) | `--help` lists the flags; no session started through them |
| U06 | Upstream: session search | Prod | PASS | `list_sessions` search "#323" returns the matching review and fix sessions |
| U07 | Upstream: Mac Chrome browser tab | Prod | SKIPPED | `chrome_browser` flag off on prod; desktop-app feature |
| U08 | Suite run of MCP features | suite | PASS | 907 passed (idempotency, progress, structured output, protocol versions, untrusted fence, feedback, MCP events, provisioning, orphan reaper, CI runs, reasoning effort, chat structured) |

## Features deployed but disabled on prod

| Feature | Prod state | Config key to enable | Restart needed |
|---|---|---|---|
| MCP Events | `events/list` → method not found | `mcp_events.enabled: true` in `~/.omnigent/config.yaml` | No, read on every use |
| Project provisioning (`project_provision`, `onboarding_delegate`, `onboarding_register_callback`) | tools not listed | `provisioning.enabled: true` (optional `provisioning.credentials_dir`) in `~/.omnigent/config.yaml`; needs `agent_onboarding` (already in `OMNIGENT_FEATURES`) and `OMNIGENT_CHAT_AGENT_SECRET` (already set) | No, read on every call |
| Agent feedback (`send_feedback`, `feedback_digest`) | tools not listed | add `mcp_feedback` to `OMNIGENT_FEATURES` in `/Library/LaunchDaemons/ai.omnigent.server.plist` | Yes, `OMNIGENT_FEATURES` is read once at startup |
| Team chat | `features.team_chat` false | add `team_chat` to `OMNIGENT_FEATURES` | Yes |
| CI status view | `features.ci_status` false | add `ci_status` to `OMNIGENT_FEATURES` | Yes |

Enabling any of these on prod is a decision for Jens; nothing was changed.

## Known issues seen

- #329 `omnigent ci run` crashes when `--name` is longer than 120 characters (S20).
- PR #331 deploy-local.sh for system LaunchDaemons is not merged (S28).
- Fork CI on `70aeea6b46` (scheduled run 52704876297): Pytest (SQLite) 2 failed in `tests/server/routes/test_failed_status_attribution.py` with `PlaneWriteError … project plane holds this store read-only`; E2E UI failed (non-blocking). Fork ticket quality fails because `TICKET_MODEL_KEY` is missing.

## Cleanup

The test instance 6799, its host and the two tmux terminal servers of its test sessions were stopped after the run. Its data dir `/Users/jholze/.local/share/omnigent-obas178-6799` stays in place. Nothing was deleted. The prod smoke project `TESTDATEN-obas178-prod-smoke` stays, because projects have no archive; its session is archived.
