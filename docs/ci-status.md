# GitHub Actions status in sessions

With the `ci_status` feature on, a session shows the GitHub Actions runs of its pull request,
and the sidebar shows what the repositories of your sessions run right now. Everything is
read-only: Omnigent only sends GET requests, through the session host's own `gh` login.

This is the CI on GitHub. For test suites an agent runs on the host itself, see
[Live CI runs in sessions](ci-runs.md).

## Turn it on

```bash
OMNIGENT_FEATURES=ci_status
```

The feature is off by default. While it is off, the routes answer 404 before any other work
and the web app sends no request. Nothing polls in the background: GitHub is read only while
a browser with a visible tab, or an API or MCP client, asks.

The host needs `gh` signed in. Runner names need a login that may list the repository's
self-hosted runners; without it they show as "not available".

## What you see

- **Strip above the chat:** the newest commit's workflows, each job with its state in words,
  required checks passed, elapsed and usual duration, and links to the runs. It takes its own
  room, so messages never run under it. On a phone it is one line that expands. When the
  newest commit has no run yet, the strip shows the one before it and says so.
- **Card below a push:** under a `git push` or `gh pr create` command, the CI of the commit it
  pushed. A finished commit keeps its result and total duration; an older one says which
  commit superseded it. The session goes back six commits; older pushes link to GitHub, and
  so does a `git push` to a pull request other than the session's first.
- **Failed checks:** the last 30 lines of the failed step, with credentials removed, and a
  link to the full log. Reading a log needs edit access or shared session files.
- **Sidebar:** "CI 3 active" with busy runners and queued jobs. It opens every run, grouped as
  running, queued and done in the last two hours, including runs without a pull request.
- **Session list:** a CI badge for each session whose open pull request has recent runs.

Times are in Europe/Berlin. An answer older than 60 seconds is marked stale, with the time of
the last good one, and its animations stop.

## Required checks

A commit's overall state is the first of these that applies:

| State | When |
|---|---|
| Red | A required check failed |
| Running, Queued | Checks still run or wait |
| Required check missing | A required check never started |
| Cancelled | A required check was cancelled |
| Red · non-blocking | Only non-blocking checks failed |
| Green | Everything else |

Name the required checks in the server's environment, as a JSON list because check names can
contain commas:

```bash
OMNIGENT_CI_REQUIRED_CHECKS='["Python lint", "Pytest (SQLite, Linux)"]'
```

Without it, every check counts as required except those whose name says "non-blocking",
"warn-only" or "allowed to fail".

Until a run's jobs are read, usually within one refresh, its own result stands in for them: a
failed run counts as required, and no required check is called missing.

## API and MCP

| Request | Returns |
|---|---|
| `GET /v1/sessions/{id}/resources/github/ci?pr_url=` | The session's commits, runs and checks |
| `GET /v1/sessions/{id}/resources/github/ci/jobs/{job_id}/log?pr_url=` | A failed check's last lines |
| `GET /v1/ci/status` | Runs, runners and queue of your sessions' repositories |

The MCP tool `session_github_read` with action `ci` returns the first of these unchanged.
Answers carry `updated_at`, `stale` and `error`, whose `reason` is `rate_limited` (with
`retry_at`), `auth_required`, `not_found`, `github_unreachable`, `host_offline`,
`workspace_missing` or
`unsupported` for a host that needs an update.

## Load and limits

- Open views ask every 20 seconds while a session's checks run, else every 30. The sidebar asks
  every 30 seconds. Hidden tabs and closed pull requests stop asking, and a
  refused view asks every five minutes.
- The server reads the same thing at most once every 8 seconds, however many people watch.
- Jobs and logs of finished runs are read once. One read fetches the jobs of at most 12 runs.
- After a rate limit, the status reads of all sessions on that host pause until the reset, when
  GitHub names one, else for 60 seconds doubling to 15 minutes. The overview counts for the host
  of its first session, and opening a log still asks. An unreachable GitHub is tried again after 15
  seconds, doubling to a minute.
- The overview covers the first three repositories linked by your 100 most recent sessions and
  the newest 100 runs of each. Runs queued for over a day are left out: GitHub drops them.
- CPU and memory show only when a self-hosted runner works on the session's own host.
