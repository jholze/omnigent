"""``omnigent ci run`` — run a test suite as a live CI run in the current session."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import click

from omnigent.ci_runs.connection import (
    NOT_CONNECTED,
    REQUEST_TIMEOUT,
    SessionReporter,
    result_suffix,
)

# The session an agent's shell belongs to, in order of preference.
SESSION_ENV_VARS = ("OMNIGENT_TERMINAL_LAUNCH_SESSION_ID", "OMNIGENT_RUNNER_PRIMARY_SESSION_ID")


def session_from_environment(environ: dict[str, str] | None = None) -> str | None:
    """The calling agent's session id, or ``None`` outside a session."""
    env = os.environ if environ is None else environ
    for name in SESSION_ENV_VARS:
        if value := env.get(name, "").strip():
            return value
    return None


def _make_reporter(server: str | None, session_id: str) -> SessionReporter | None:
    """A reporter for *session_id* on its own server, or ``None`` when none is found."""
    import httpx

    from omnigent.chat import _remote_headers
    from omnigent.ci_runs.connection import SessionReporter, resolve_server
    from omnigent.cli import _load_effective_config, _trust_env_for
    from omnigent.host.local_server import local_server_url_if_healthy

    resolved = resolve_server(
        explicit=server,
        environ=os.environ,
        in_session=session_from_environment() == session_id,
        configured=lambda: _load_effective_config().get("server"),
        local=local_server_url_if_healthy,
    )
    if resolved is None:
        return None
    client = httpx.Client(
        base_url=resolved.url,
        headers=_remote_headers(server_url=resolved.url, host_id=None),
        timeout=REQUEST_TIMEOUT,
        trust_env=_trust_env_for(resolved.url),
    )
    return SessionReporter(server=resolved, session_id=session_id, client=client)


def _connect(server: str | None, session_id: str | None) -> SessionReporter | None:
    """Resolve and check the session's server, printing a loud warning on failure."""
    if session_id is None:
        return None  # a plain terminal run: nothing to report to
    reporter = _make_reporter(server, session_id)
    if reporter is None:
        click.echo(
            f"omnigent ci run: {NOT_CONNECTED} — no Omnigent server found for session "
            f"{session_id}; the run is not shown."
        )
        return None
    if not reporter.check():
        message = reporter.warning()
        click.echo(message)
        click.echo(message, err=True)
    return reporter


def register_ci_commands(cli: click.Group) -> None:
    """Attach the ``ci`` group to the root CLI."""

    @cli.group("ci")
    def ci() -> None:
        """Show test runs live in the current session."""

    @ci.command(
        "run",
        context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
    )
    @click.option("--name", required=True, help='Label shown in the session, e.g. "unit".')
    @click.option(
        "--detach",
        is_flag=True,
        help="Return at once; the session gets a message with the result when the run ends.",
    )
    @click.option(
        "--notify/--no-notify",
        default=None,
        help="Wake the session with the result when the run ends (default: on with --detach).",
    )
    @click.option("--log", "log_path", type=click.Path(path_type=Path), default=None)
    @click.option("--session", "session_id", default=None, help="Session id (default: current).")
    @click.option(
        "--server",
        default=None,
        help="Omnigent server URL (default: the session's own server, else configured).",
    )
    @click.option("--run-id", default=None, hidden=True)
    @click.option("--quiet", is_flag=True, hidden=True, help="Do not echo the command's output.")
    @click.argument("command", nargs=-1, type=click.UNPROCESSED, required=True)
    def run(
        name: str,
        detach: bool,
        notify: bool | None,
        log_path: Path | None,
        session_id: str | None,
        server: str | None,
        run_id: str | None,
        quiet: bool,
        command: tuple[str, ...],
    ) -> None:
        """Run COMMAND and show its progress as a CI run in the session.

        \b
        Examples:
          omnigent ci run --name unit -- uv run pytest -n 8 tests/unit
          omnigent ci run --detach --name "Fork-CI · DB" -- just test-db

        Parses pytest progress (any output mode, xdist included). Ends with a
        one-line summary and the command's exit code.
        """
        from omnigent.ci_runs.model import summary_line
        from omnigent.ci_runs.reporter import (
            default_log_path,
            detached_command,
            new_run_id,
            run_and_report,
        )

        run_id = run_id or new_run_id()
        log_path = (log_path or default_log_path(run_id)).expanduser().resolve()
        session_id = session_id or session_from_environment()
        reporter = _connect(server, session_id)
        if reporter is not None:
            click.get_current_context().call_on_close(reporter.client.close)
        if detach:
            extra = [
                *(["--session", session_id] if session_id else []),
                # The background run reports where this check went.
                *(["--server", reporter.server.url] if reporter else []),
            ]
            if notify is False:
                extra.append("--no-notify")
            log_path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(
                detached_command(
                    name=name, command=command, run_id=run_id, log_path=log_path, extra=extra
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            if notify is False:
                after = "Session notification is disabled."
            elif reporter is not None and reporter.connected:
                after = "You get a message with the result when it ends; no need to poll the log."
            else:
                after = f"A message may not arrive when it ends; check the log. {NOT_CONNECTED}."
            click.echo(
                f"Started CI run {run_id} ({name}) in the background. Log: {log_path}. {after}"
            )
            return
        if session_id is not None and not quiet:
            click.echo(f"Started CI run {run_id} ({name}).")
        exit_code, final = run_and_report(
            name=name,
            command=command,
            post=reporter,
            banner=None if reporter is None or reporter.connected else reporter.warning(),
            run_id=run_id,
            log_path=log_path,
            notify_agent=bool(notify),
            echo=None if quiet else sys.stdout,
        )
        click.echo(summary_line(final) + result_suffix(reporter, session_id))
        sys.exit(exit_code)
