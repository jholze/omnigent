# GitHub Actions status

With the `ci_status` feature, sessions and the sidebar show GitHub Actions runs, read through
the session host's `gh`. Nothing is ever changed on GitHub.

## Sub-features

- `strip`: the newest commit's jobs pinned above the chat; one line with an expander on phones.
- `push-card`: the CI of a pushed commit below its `git push` or `gh pr create` row; frozen
  when done, "superseded by" when a newer commit has runs.
- `failure-log`: a failed check's last 30 lines, with credentials removed.
- `overview`: the sidebar's "CI n active" row and the panel with every run, runners and queue.
- `session-badge`: the CI state of a session's open pull request in the session list.
- `freshness`: stale after 60 seconds; host offline, GitHub unreachable, rate limited and not
  signed in are named.

## How to get to it (user POV)

- Server: `OMNIGENT_FEATURES=ci_status`; optional `OMNIGENT_CI_REQUIRED_CHECKS`.
- Web: open a session with a pull request, or press the sidebar's CI row.
- API and MCP: `GET /v1/ci/status`, `GET /v1/sessions/{id}/resources/github/ci`, and
  `session_github_read` with action `ci`.

## Driving it with the repro environment

Preconditions: an isolated instance from the verify-omnigent skill started with
`OMNIGENT_FEATURES=ci_status`, a host with `gh` signed in, and a session whose pull request has
workflow runs. The tests below fake GitHub and need none of this.

- Reading GitHub: `tests/runner/test_github_ci.py`.
- Required checks, states, overview and cache: `tests/server/test_ci_status.py`.
- Flag, access and older hosts: `tests/server/routes/test_ci_status_routes.py`.
- Views: `web/src/components/ci/CiStatusViews.test.tsx`.
- Layout and contrast in a browser: `tests/e2e_ui/github/test_ci_status.py`.

## Gotchas

- This is separate from [`omnigent ci run`](./ci-runs.md), which reports local test suites.
- `git push` of a new branch prints no commit; its card uses the branch's first commit with runs.
- Details: [GitHub Actions status in sessions](../docs/ci-status.md).
