# Live CI runs in sessions

A shell command run with `omnigent ci run` reports its progress back to the
calling agent's session in real time. The session shows a status chip while
the suite runs, posts a summary when it ends, and wakes the agent so it can
read the result.

For GitHub Actions runs, see [GitHub Actions status in sessions](ci-status.md).

## Command-line options

```bash
omnigent ci run --name <label> [options] -- <command> [args...]
```

| Option | Required | Meaning |
|---|---|---|
| `--name <label>` | yes | Label shown in the session chip |
| `--detach` | no | Return immediately; the wrapped command runs in the background |
| `--notify` / `--no-notify` | no | Wake the session when the run ends (default: on with `--detach`) |
| `--log <path>` | no | Write the command's output here (default: a temp file) |
| `--server <url>` | no | Omnigent server URL (auto-detected when omitted) |

```bash
omnigent ci run --name "spec tests" -- uv run pytest tests/spec
omnigent ci run --detach --name "skill discovery" -- uv run pytest tests/spec/test_skill_sources.py
```

## Session auto-detection

`omnigent ci run` finds the calling session from the environment. It checks
`OMNIGENT_TERMINAL_LAUNCH_SESSION_ID` first, then
`OMNIGENT_RUNNER_PRIMARY_SESSION_ID`. Outside a session both are unset and no
event is sent; the command runs the wrapped command normally.

## Server resolution

The server is resolved in this order (`omnigent/ci_runs/connection.py`):

1. `--server` if given.
2. `RUNNER_SERVER_URL` from the environment — but only when the shell belongs
   to the detected session. A stray variable in an unrelated shell is ignored.
3. The configured server (`omnigent` config file `server` key).
4. A healthy local server on `127.0.0.1:6767`.

When none resolves and a session id is known, the CLI prints:

```
omnigent ci run: NOT CONNECTED — no Omnigent server found for session
<id>; the run is not shown.
```

A HTTP 401 or 403 error adds: `(not signed in: run 'omnigent login <server>')`.
After 3 consecutive failed reports the reporter gives up and counts lost
events; the run continues uninterrupted.

## Pytest plugin and `OMNIGENT_CI_EVENTS`

`omnigent ci run` injects the pytest plugin automatically for any pytest the
wrapped command starts. It does this by:

- Setting `OMNIGENT_CI_EVENTS` to a temporary events file path.
- Adding the plugin directory to `PYTHONPATH`.
- Adding `-p omnigent_ci_pytest` to `PYTEST_ADDOPTS`.

`OMNIGENT_CI_EVENTS` is the path to a JSONL file the plugin writes one
structured event per test outcome to (collected count, pass/fail/skip/error
per test). The reporter reads that file continuously and sends the parsed
progress to the session. The plugin is a no-op when `OMNIGENT_CI_EVENTS` is
not set, so it is safe if loaded outside `omnigent ci run`.

## What is shown

The composer chip counts failed tests separately from failing GitHub checks.
Open **Test runs** for the check revision and individual run cards. Hover a
run name to inspect its command. The reporter redacts common credential
patterns and limits the command to 500 characters. Keep secrets out of command
arguments because the session can be shared.

A running suite stays below 100% until the command exits. A zero exit code
with failed tests or errors shows **Failed**. With no outcomes it shows
**No tests reported**, also for a successful command that is not pytest. Model
routing counts such a run as passed. The CLI still returns the command's exit code.

Quiet runs send a heartbeat every 12 seconds. After two minutes without an
update the card shows **Stalled** and freezes the elapsed time at the last
report. A newer report can resume the run. The session keeps 16 runs and
removes the oldest completed runs first, retaining all active runs.

With `--notify`
(the default for `--detach`) a wake message with the result is posted to the
session when the run ends, so an idle agent sees it.

## Server-side components

| Path | Role |
|---|---|
| `omnigent/cli_ci.py` | CLI entry point (`omnigent ci run`) |
| `omnigent/ci_runs/connection.py` | Server resolution, `SessionReporter` |
| `omnigent/ci_runs/reporter.py` | `run_and_report`, `CiRunTracker`, plugin injection |
| `omnigent/ci_runs/model.py` | `CiRun` model |
| `omnigent/ci_runs/pytest_progress.py` | Progress parser |
| `omnigent/ci_runs/_pytest_plugin/` | Pytest plugin (`omnigent_ci_pytest`) |
| `omnigent/server/ci_runs.py` | Server-side run store and event fan-out |
| `web/src/components/ci/` | UI: `CiRunCard`, `CiStatusChip`, `CiMotion`, `CiToolRun` |
| `web/src/store/ciRunsStore.ts` | Frontend run state |
