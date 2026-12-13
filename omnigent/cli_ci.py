"""``omnigent ci run`` — run a test suite as a live CI run in the current session."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import click

# The session an agent's shell belongs to, in order of preference.
SESSION_ENV_VARS = ("OMNIGENT_TERMINAL_LAUNCH_SESSION_ID", "OMNIGENT_RUNNER_PRIMARY_SESSION_ID")


def session_from_environment(environ: dict[str, str] | None = None) -> str | None:
    """The calling agent's session id, or ``None`` outside a session."""
    env = os.environ if environ is None else environ
    for name in SESSION_ENV_VARS:
        if value := env.get(name, "").strip():
            return value
    return None


def _make_poster(server: str | None, session_id: str):  # type: ignore[no-untyped-def]
    """A poster for *session_id*'s events, or ``None`` when no server is reachable."""
    import httpx

    from omnigent.chat import _remote_headers
    from omnigent.cli import _load_effective_config, _resolve_attach_server, _trust_env_for

    base_url = _resolve_attach_server(server, _load_effective_config().get("server"))
    if base_url is None:
        click.echo(
            "omnigent ci run: no Omnigent server found; running without reporting.", err=True
        )
        return None
    client = httpx.Client(
        base_url=base_url.rstrip("/"),
        headers=_remote_headers(server_url=base_url, host_id=None),
        timeout=10.0,
        trust_env=_trust_env_for(base_url),
    )
    warned = False

    def post(event_type: str, data: dict[str, object]) -> bool:
        nonlocal warned
        try:
            response = client.post(
                f"/v1/sessions/{session_id}/events", json={"type": event_type, "data": data}
            )
            response.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            if not warned:
                warned = True
                click.echo(f"omnigent ci run: could not report to the session ({exc}).", err=True)
            return False

    return post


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
    @click.option("--server", default=None, help="Omnigent server URL (default: configured).")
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
        if detach:
            extra = [
                *(["--session", session_id] if session_id else []),
                *(["--server", server] if server else []),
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
            wake = "You get a message with the result when it ends; no need to poll the log."
            click.echo(
                f"Started CI run {run_id} ({name}) in the background. Log: {log_path}. "
                + (wake if session_id and notify is not False else "")
            )
            return
        post = _make_poster(server, session_id) if session_id else None
        exit_code, final = run_and_report(
            name=name,
            command=command,
            post=post,
            run_id=run_id,
            log_path=log_path,
            notify_agent=bool(notify),
            echo=None if quiet else sys.stdout,
        )
        click.echo(summary_line(final))
        sys.exit(exit_code)
