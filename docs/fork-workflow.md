# Fork workflow (jholze/omnigent)

For the full index of features this fork adds on top of upstream, see
[docs/fork-features.md](fork-features.md).

How changes reach the fork's `main` and the local server on Jens's Mac.
`origin` is the fork. `upstream` (omnigent-ai/omnigent) is fetch-only:
its push URL is set to `DISABLED_no_push_to_upstream`. Nothing is ever pushed
upstream.

## 1. Upstream sync

`scripts/fork/upstream-sync.sh` merges `upstream/main` into a
`sync/upstream-YYYYMMDD` branch cut from `origin/main`, pushes that branch to
`origin` and opens a PR. It never merges and never touches `main`.

| Exit | Meaning |
|---|---|
| 0 | PR opened, or `main` already contains `upstream/main` |
| 2 | Merge conflict. An `ERROR:` block on stderr names the upstream sha, the commit count, the conflicting files and the next step; nothing is pushed |
| 3 | An open `sync/upstream-*` PR exists and is healthy. Finish it first |
| 4 | The open sync PR is blocked: older than 7 days (`UPSTREAM_SYNC_STALE_DAYS`), conflicting, or a required check failed |
| 1 | Any other error. An `ERROR:` line goes to stderr |

`--dry-run` does the merge locally and reports conflicts and alembic heads
without pushing and without notifying.

A stuck sync PR must not block the job silently. Every run writes
`~/.omnigent/upstream-sync-status.json` (`state`: `current`, `pr_opened`,
`open_pr`, `blocked`, `conflict`, `error`; plus the PR number, age,
mergeability and failing required checks) for the crash-report routine to
read. A dry run skips the status file for a conflict and an error. A merge
conflict (exit 2), a blocked PR (exit 4) and any other error (exit 1) also
notify the owner, except under `--dry-run`:

- A macOS notification through `osascript`, which needs no secret.
  `UPSTREAM_SYNC_DESKTOP_NOTIFY` is `auto` (default, macOS only), `1` or `0`.
- When configured, a short POST to the webhook back channel in
  `~/.config/omnigent/upstream-sync.env` (mode 600, never committed):

```sh
UPSTREAM_SYNC_WEBHOOK_URL=<webhook url>
UPSTREAM_SYNC_WEBHOOK_KEY=<bearer key>
```

Without that file there is no webhook notice. The script never prints either
value.

Conflicts are resolved by hand (or by a PM HUB coder) on a
`sync/upstream-*` branch, then the PR is opened. Rules for a resolution:

- Fork feature flags keep their fork defaults (`team_chat` stays off).
- The alembic chain must end in one head. Add a merge migration if upstream
  added its own head.
- `openapi.json` and `pnpm-lock.yaml` are regenerated, not hand-merged
  (`uv run python scripts/dump_openapi.py`, `pnpm install`).

Schedule: weekly is enough while the fork carries its own features. Run it
from a launchd agent on Mondays at 05:00 (template below; keep `Weekday` 1,
without it launchd runs the job daily) or let PM HUB run it on its
daily loop (`mkdir -p ~/.omnigent/logs` first for the launchd log). On a
conflict the script removes its scratch branch; recreate `sync/upstream-*`
by hand to resolve. The sync PR goes through the same review and CI as any PR.
launchd runs the script file from the live checkout (`~/dev/omnigent-src`), so keep that checkout on
current `main` (`git pull --ff-only`) or fixes to the script never reach it.

```xml
<!-- ~/Library/LaunchAgents/ai.omnigent.upstream-sync.plist -->
<plist version="1.0"><dict>
  <key>Label</key><string>ai.omnigent.upstream-sync</string>
  <key>ProgramArguments</key><array>
    <string>/bin/bash</string>
    <string>/Users/jholze/dev/omnigent-src/scripts/fork/upstream-sync.sh</string>
  </array>
  <key>StartCalendarInterval</key><dict>
    <key>Weekday</key><integer>1</integer>
    <key>Hour</key><integer>5</integer><key>Minute</key><integer>0</integer>
  </dict>
  <key>StandardOutPath</key><string>/Users/jholze/.omnigent/logs/upstream-sync.log</string>
  <key>StandardErrorPath</key><string>/Users/jholze/.omnigent/logs/upstream-sync.log</string>
</dict></plist>
```

The old GitHub-hosted `upstream-sync.yml` approach (PR #13) is not used: it
needs `ubuntu-latest` minutes, a PAT secret, and it restarted the Mac server
with `launchctl kickstart -k` while interrupting live sessions.

## 2. PR path

1. Branch from `origin/main`, push to `origin`, open a PR against `main`.
2. Review runs through Omnigent (PM HUB spawns the reviewers): DeepSeek V4
   Pro, then Claude Opus via claude-sdk. Opus has the final word. Review is
   pinned to a commit SHA. A `BLOCK` stops the merge; nits do not. Commits that
   only merge `main` into the branch (plus regenerated `openapi.json`) do not
   need a new review.
3. Fork CI runs on pull requests and pushes. Drafts do not run CI.

   **`fork-ci.yml`** — runs on two self-hosted Apple Silicon Mac runners
   (label `omnigent-ci`). Jobs run concurrently across the two runners.
   Required checks: `Python lint (ruff, pyrefly)`, `Pytest (SQLite)`,
   `Web (lint, typecheck, vitest, build)`. The `E2E UI` Playwright job is
   non-blocking. `uv` and `pnpm` caches live in the runner user's home;
   Playwright browsers are in each runner's tool cache.

   **`fork-ci-linux.yml`** — runs Linux-only pytest groups on GitHub-hosted
   `ubuntu-24.04` for pull requests to `main` and pushes to `main`. Groups
   are read from `.github/scripts/ci/python-matrix.json`; groups requiring
   extras or `markexpr` are excluded. Not required for merge.
4. Merge with a merge commit (`gh pr merge N --merge --match-head-commit SHA`),
   then delete the merged branch.
5. **MCP tool or API change gate:** a PR that adds or changes an MCP tool
   schema or REST API route may be merged, but the change is **not reported
   done** and the linked issue stays open until after a local deploy
   (`scripts/fork/deploy-local.sh`), a live test has been recorded as a PR
   comment: a `tools/list` call confirming the new field is present, plus
   one real call exercising it, against the deployed server
   (e.g. http://127.0.0.1:6767). If the connector shows the old schema
   after a deploy, that is a client-side cache: reconnect or refresh, then
   recheck. Record the result as a comment on the PR.

Merge order:

- Alembic: one head on `main` at all times. A PR with a migration sets
  `down_revision` to the current head. When two PRs add migrations, merge the
  older first and re-chain the other (`tests/db/test_migration_*` check this).
- `openapi.json`: after merging `main` into a branch that touches routes or
  schemas, regenerate it, otherwise `test_openapi_drift` fails.
- Before merging a branch that is behind `main`, either merge `main` into it
  and let CI run again, or run the drift and migration tests on the merged tree
  locally.

## 3. Local deploy

`scripts/fork/deploy-local.sh [SHA]` (default `origin/main`). Check first that
PM HUB and other important sessions are idle: the restart interrupts live
turns.

The script checks `launchctl print system/<label>` and
`launchctl print gui/<uid>/<label>` for each job. It rejects a label loaded
in both domains and stops if a query fails for any reason other than a
missing service or login domain. It copies each active plist from `/Library/LaunchDaemons`
or `~/Library/LaunchAgents` without printing its contents. Deploy and wheel
rollback leave the launch layout unchanged.

**Local mode** requires a loaded GUI host with `--local`, no loaded server
and no GUI server plist. The GUI job `ai.omnigent.host` runs
`python -m omnigent.host.service_entry --local` and that process spawns the
server. Restart is unchanged: `omnigent server stop`, then wait for launchd
(KeepAlive) to start the host again. Do not `launchctl kickstart` right after
the stop: that started a second server. The script kickstarts the host once,
without `-k`, only if no server process came back within 180 s.

**Server mode** requires both jobs to be loaded. Before installation the
script requires the loaded host to target `http://127.0.0.1:6767` using
`--server URL` or `--server=URL`. This also applies to a GUI host paired
with a system server.

| Job | Program |
|---|---|
| `ai.omnigent.server` | `python -P -m omnigent.cli server --host 127.0.0.1 --port 6767 … --no-open` (KeepAlive true) |
| `ai.omnigent.host` | `python -m omnigent.host.service_entry --server http://127.0.0.1:6767` |

For each GUI job the script runs `launchctl kickstart -k gui/<uid>/<label>`
once. For a system job it checks that the launchd PID is the only matching
process and the deploying user can signal it. It sends one SIGTERM without
sudo and waits for launchd to restart the job via KeepAlive. The server
uses `KeepAlive=true`. The host uses `SuccessfulExit=false`.

The server goes first. Within 180 s there must be exactly one new server
process and curl must complete `/health` on port 6767 with exit code 0 and
HTTP 200. Only then does the script restart the host and wait up to 60 s
for one new `service_entry --server` process. Each new system PID must match
launchd. A timeout fails the operation without starting another server.

Steps, in both modes:

1. Builds the three wheels at SHA in `~/dev/omnigent-deploy` (detached) into
   `~/omnigent-backups/wheels-<sha>` with `OMNIGENT_BUILD_WEB_UI=1` (otherwise
   setup.py reuses an old `static/web-ui` bundle). These directories are also
   the build rollback set; keep at least the last two.
2. Backs up launchd plists to `plist-<ts>/` and the DB with `sqlite3 .backup`
   to `db-<ts>/`. Both directories are `chmod 700`. The plists contain
   secrets: copy, never print. Local mode backs up `ai.omnigent.host.plist`.
   Server mode backs up that file and `ai.omnigent.server.plist`. A plist
   backup taken in server mode holds the `--server` host job and is not a
   `--rollback-mode` source.
3. `uv tool install --reinstall --find-links wheels-<sha> 'omnigent[dictation] @ …whl'`.
4. Restarts the active mode as above.
5. Verifies: exactly one `omnigent.cli server --port 6767` process, `/health`
   200, `alembic_version` equals the code head (the server migrates on
   start), session count not lower, `omnigent --version` shows the SHA. Server
   mode also requires `/v1/info` `single_user` false and exactly one
   `service_entry --server`.

Switching into server mode is a plist edit, done by hand from the saved host
plist (copy values, never print them). Do not use `omnigent host enable` for
that switch: it writes the daemon environment from the current shell and
drops variables that exist only in the installed plist (for example the host
OAuth token). After the switch, move `~/.omnigent/local_server.*` aside into
the same backup directory. If those files stay in place,
`ensure_local_omnigent_server` can start a second server on the same
`chat.db`.

Build rollback (either mode): `scripts/fork/deploy-local.sh --rollback <old-sha>`
reinstalls from `wheels-<old-sha>` and restarts the mode that is active now.
If launchd reports a stopped system job with no PID and no matching process
exists, wheel rollback can still reinstall the old wheels. After installation
it checks the job again. A process already running may have loaded the faulty
build, so the script verifies its PID and sends SIGTERM once. If the job is
still stopped, the script waits for KeepAlive without sending a signal.
The same PID and health checks apply in both cases.
Conflicting PID information blocks installation. A normal deploy requires
running system jobs.

**Stopped system host:** the host exits with status 0 after the server was
unreachable for about five minutes. With `SuccessfulExit=false`, launchd does
not restart it then. If the host is still stopped 60 s after a rollback
restored the server, the script ends with `DEPLOY CHECK FAILED` and names the
command to start it. The script never calls sudo itself. Run:

```sh
sudo launchctl kickstart system/ai.omnigent.host
```

Then repeat the rollback so that the final checks run.

A migration that already ran is not undone by that; if the old code cannot
read the new schema, stop the server and restore `db-<ts>/chat.db` first.

Layout rollback from server mode to local mode is GUI-only.
`scripts/fork/deploy-local.sh --rollback-mode <backup-dir>` refuses to make
changes if either job is loaded in the system domain. The directory
must already contain `ai.omnigent.host.plist` from before the switch (the
`--local` host job: `service_entry` and `--local`). `local_server.*` files
are restored if present. Before it changes anything, the script checks that
the backup host plist contains those two markers and does not print the
file. Deploy backups taken in server mode are not suitable: they hold the
`--server` host plist, and restoring one would leave no server running. The
script then copies the current plists into a new `plist-<ts>/` (`chmod 700`),
so the server-mode layout can be put back by hand. It `launchctl bootout`s
both jobs, restores the backup host plist, copies `local_server.*` back to
`~/.omnigent/` if present, moves `ai.omnigent.server.plist` out of
`~/Library/LaunchAgents`, and `launchctl bootstrap`s only the host so the
host spawns the server again.
