# Live CI runs in sessions

A shell command run with `omnigent ci run` reports its progress back to the
calling agent's session in real time. The session shows a status chip while
the suite runs, posts a summary when it ends, and wakes the agent so it can
read the result — no polling or log grepping needed.

## How to use it

Inside an agent session, run your test suite through the CLI wrapper:

```bash
omnigent ci run --name "unit tests" -- uv run pytest -n 8 tests/unit
omnigent ci run --name "Fork-CI · DB" --detach -- just test-db
```

| Option | Meaning |
|---|---|
| `--name <name>` | Label shown in the UI chip. Required. |
| `--detach` | Return immediately; the run reports back when it ends |
| `--server <url>` | Override the Omnigent server URL (auto-detected when unset) |
| `--session <id>` | Override the session id (auto-detected when unset) |

The command wraps the given command and streams its output to stdout/stderr
exactly as without the wrapper. If the server is unreachable, a warning is
printed and the command runs unmonitored — it never fails because of a
reporting problem.

## Auto-detection

`omnigent ci run` finds the calling session from the environment. It checks
`OMNIGENT_TERMINAL_LAUNCH_SESSION_ID` first, then
`OMNIGENT_RUNNER_PRIMARY_SESSION_ID`. Outside a session both are unset and
no event is sent; the command runs the wrapped command normally and exits.

The server URL resolves in this order: `--server`, `OMNIGENT_CI_EVENTS`
(deprecated env alias), the session's configured server, and the local
server on `127.0.0.1:6767` (when healthy). When none resolves and a session
id is known, a warning names the gap and the run proceeds without reporting.

## What is shown

A chip in the composer and a popover in the session header:

- **Running** — a spinner with the run name.
- **Passed** / **Failed** — the outcome, test counts, and elapsed time.
- **Summary** — a one-line outcome posted as a session event when the run
  ends, so agents see it in the transcript.

The agent is woken from idle when a run ends, so it can act on the result
without being interrupted mid-turn.

## Pytest plugin

The package ships a pytest plugin (`omnigent_ci_pytest`) that feeds
structured progress (test counts, durations) into the chip. It is registered
automatically when `omnigent` is installed; no `conftest.py` entry is needed.

Activate it on the command line:

```bash
omnigent ci run --name "tests" -- uv run pytest -p omnigent_ci_pytest tests/
```

The plugin is a no-op when `omnigent ci run` is not the launcher.

## Server-side components

| Path | Role |
|---|---|
| `omnigent/cli_ci.py` | CLI entry point (`omnigent ci run`) |
| `omnigent/ci_runs/` | Connection, model, progress and reporter modules |
| `omnigent/ci_runs/_pytest_plugin/` | Pytest plugin |
| `omnigent/server/ci_runs.py` | Server-side run store and event fan-out |
| `web/src/components/ci/` | UI: `CiRunCard`, `CiStatusChip`, `CiMotion`, `CiToolRun` |
| `web/src/store/ciRunsStore.ts` | Frontend run state |

## Reporting to the right server (#224)

Before #224 the run always tried the local server. Now the reporter resolves
the session's own server first, so a run inside a remote session reaches the
right process. When resolution fails, the CLI prints a clear message and
the run is not shown rather than silently dropping events:

```
omnigent ci run: NOT CONNECTED — no Omnigent server found for session
<id>; the run is not shown.
```

If you see this in an agent session, check that `omnigent login` has run
for the session's server.
