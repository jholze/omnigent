# CI runs in sessions

An agent (or a user in a session shell) wraps a test command in `omnigent ci run`.
The run streams its progress into the calling session: a status chip in the
composer while it runs, a run card with counts and failures, a summary when it
ends, and, with notify on, a wake-up message so an idle agent reads the result.
Outside a session the command just runs the wrapped command.

## Sub-features

- `foreground-run`: `omnigent ci run --name <label> -- <command>` reports live
  progress and passes the wrapped command's exit code through.
- `detached-run`: `--detach` returns at once; the run continues in the
  background and reports to the same session and server.
- `notify`: when the run ends a wake message with the result is posted to the
  session (default on with `--detach`; `--notify` / `--no-notify`).
- `pytest-progress`: any pytest the command starts loads the plugin through
  `OMNIGENT_CI_EVENTS`, so each test outcome is reported live, also with xdist.
- `not-connected`: no reachable server for the detected session prints
  `NOT CONNECTED` first and in the result; the run itself continues.
- `plain-terminal`: no session in the environment, nothing extra is printed.
- `status-chip-and-cards`: composer chip, popover with every run of the
  session, and the inline card for an `omnigent ci run` tool call. States:
  running, passed, failed, error, cancelled, and resumed after a restart.

## How to get to it (user POV)

- CLI in an agent or session shell: `omnigent ci run --name <label> [--detach]
  [--notify|--no-notify] [--log <path>] [--server <url>] -- <command>`.
- Web, session composer: the CI status chip and its popover.
- Web, transcript: the run card inline on an `omnigent ci run` tool call.
- Web, idle agent: the wake message posted when a notified run ends.

## Driving it with the repro environment

Preconditions: an isolated instance from the verify-omnigent skill and a
session whose shell carries `OMNIGENT_TERMINAL_LAUNCH_SESSION_ID` or
`OMNIGENT_RUNNER_PRIMARY_SESSION_ID`.

- Session detection and server choice:
  tests/ci_runs/test_cli_ci.py::test_session_comes_from_the_agent_shell and
  tests/ci_runs/test_cli_ci.py::test_make_reporter_prefers_the_session_server_over_config.
- `foreground-run`:
  tests/ci_runs/test_cli_ci.py::test_foreground_run_reports_and_passes_through_the_exit_code.
- `detached-run`:
  tests/ci_runs/test_cli_ci.py::test_detach_hands_the_checked_server_to_the_background_run.
- `notify` and final state:
  tests/ci_runs/test_reporter.py::test_reports_progress_final_state_and_wakes_the_agent.
- `pytest-progress`:
  tests/ci_runs/test_reporter.py::test_plugin_reports_each_outcome_live.
- `not-connected`:
  tests/ci_runs/test_cli_ci.py::test_unreachable_session_is_announced_first_and_in_the_result.
- `plain-terminal`:
  tests/ci_runs/test_cli_ci.py::test_plain_terminal_run_prints_nothing_extra.
- Server events and snapshot replay:
  tests/server/integration/test_ci_run_events.py::test_ci_run_publishes_live_and_replays_in_snapshot.
- `status-chip-and-cards` in the web UI:
  tests/e2e_ui/chat/test_ci_run_status.py::test_resume_after_restart and
  tests/e2e_ui/chat/test_ci_run_status.py::test_agent_ci_run_reports_through_the_real_cli.

## Gotchas

- A stray `RUNNER_SERVER_URL` in a shell that does not belong to the detected
  session is ignored; the configured server or a local server is used instead.
- A 401 or 403 from the server adds a hint to run `omnigent login <server>`.
  After 3 failed reports the reporter stops sending and counts lost events, but
  the wrapped command keeps running.
- The pytest plugin is a no-op without `OMNIGENT_CI_EVENTS`; it does not change
  test results when loaded outside a run.
- Details and server components: [CI runs](../docs/ci-runs.md).
