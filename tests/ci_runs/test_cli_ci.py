"""``omnigent ci run`` resolves its session and detaches on request."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from omnigent import cli_ci
from omnigent.ci_runs.connection import ResolvedServer, SessionReporter
from omnigent.cli_ci import session_from_environment


def test_session_comes_from_the_agent_shell() -> None:
    assert session_from_environment({}) is None
    assert session_from_environment({"OMNIGENT_RUNNER_PRIMARY_SESSION_ID": "s1"}) == "s1"
    both = {
        "OMNIGENT_TERMINAL_LAUNCH_SESSION_ID": "s2",
        "OMNIGENT_RUNNER_PRIMARY_SESSION_ID": "s1",
    }
    assert session_from_environment(both) == "s2"


def _fake_reporter(
    monkeypatch: pytest.MonkeyPatch, status: int, seen: list[httpx.Request]
) -> None:
    """Route the CLI's reporter to an in-memory server answering *status*."""

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={})

    def make(server: str | None, session_id: str) -> SessionReporter:
        client = httpx.Client(
            base_url="http://session.example", transport=httpx.MockTransport(answer)
        )
        resolved = ResolvedServer("http://session.example", "session")
        return SessionReporter(server=resolved, session_id=session_id, client=client)

    monkeypatch.setattr(cli_ci, "_make_reporter", make)


def _run_cli(tmp_path: Path, *extra: str, code: str = "print('3 passed in 0.01s')") -> Any:
    from omnigent.cli import cli

    return CliRunner().invoke(
        cli,
        [
            "ci",
            "run",
            "--name",
            "unit",
            "--session",
            "s1",
            "--log",
            str(tmp_path / "l.log"),
            *extra,
            "--",
            sys.executable,
            "-c",
            code,
        ],
    )


def test_foreground_run_reports_and_passes_through_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[httpx.Request] = []
    _fake_reporter(monkeypatch, 200, seen)
    result = _run_cli(tmp_path, code="print('3 passed in 0.01s'); raise SystemExit(0)")
    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines()[-1].startswith("CI unit: passed — 3 passed in ")
    assert result.output.splitlines()[0].startswith("Started CI run ci_")
    assert "NOT CONNECTED" not in result.output
    assert seen[0].method == "GET" and seen[0].url.path == "/v1/sessions/s1"
    posts = [request for request in seen if request.method == "POST"]
    assert posts and all(r.url.path == "/v1/sessions/s1/events" for r in posts)


def test_unreachable_session_is_announced_first_and_in_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_reporter(monkeypatch, 401, [])
    result = _run_cli(tmp_path, code="print('3 passed in 0.01s'); raise SystemExit(3)")
    assert result.exit_code == 3, result.output
    lines = result.output.strip().splitlines()
    assert lines[0].startswith("omnigent ci run: NOT CONNECTED — session s1 on ")
    assert "HTTP 401" in lines[0] and "omnigent login" in lines[0]
    assert lines[-1].endswith(
        "· NOT CONNECTED to http://session.example (HTTP 401"
        + " (not signed in: run `omnigent login <server>`), 2 reports lost)"
    )
    assert (tmp_path / "l.log").read_text().startswith("omnigent ci run: NOT CONNECTED")


def test_make_reporter_prefers_the_session_server_over_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.cli as root_cli

    monkeypatch.setenv("OMNIGENT_TERMINAL_LAUNCH_SESSION_ID", "s1")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:7001/")
    monkeypatch.setattr(root_cli, "_load_effective_config", lambda: {"server": "http://cfg"})
    reporter = cli_ci._make_reporter(None, "s1")
    assert reporter is not None
    assert reporter.server == ResolvedServer("http://127.0.0.1:7001", "session")
    # Another session's run (``--session``) does not borrow this shell's server.
    other = cli_ci._make_reporter(None, "other")
    assert other is not None and other.server == ResolvedServer("http://cfg", "config")


@pytest.mark.parametrize(
    ("status", "notify", "promise"),
    [
        (200, True, "no need to poll"),
        (401, True, "A message may not arrive when it ends"),
        (200, False, "Session notification is disabled"),
    ],
)
def test_detach_hands_the_checked_server_to_the_background_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, notify: bool, promise: str
) -> None:
    from omnigent.cli import cli

    _fake_reporter(monkeypatch, status, [])
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cli_ci.subprocess, "Popen", lambda args, **kwargs: started.append({"args": args, **kwargs})
    )
    monkeypatch.setenv("OMNIGENT_TERMINAL_LAUNCH_SESSION_ID", "s9")
    result = CliRunner().invoke(
        cli,
        [
            "ci",
            "run",
            "--detach",
            *([] if notify else ["--no-notify"]),
            "--name",
            "DB",
            "--log",
            str(tmp_path / "db.log"),
            "--",
            "pytest",
            "-x",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Started CI run ci_" in result.output and promise in result.output
    assert ("NOT CONNECTED" in result.output) is (status != 200)
    args = started[0]["args"]
    assert args[-3:] == ["--", "pytest", "-x"]
    assert "--notify" in args and args[args.index("--session") + 1] == "s9"
    assert ("--no-notify" in args) is not notify
    assert args[args.index("--server") + 1] == "http://session.example"
    assert started[0]["start_new_session"] is True


def test_plain_terminal_run_prints_nothing_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.cli import cli

    for name in cli_ci.SESSION_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    result = CliRunner().invoke(
        cli,
        [
            "ci",
            "run",
            "--name",
            "unit",
            "--log",
            str(tmp_path / "l.log"),
            "--",
            sys.executable,
            "-c",
            "print('3 passed in 0.01s')",
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "3 passed in 0.01s"
    assert "NOT CONNECTED" not in result.output and "session" not in result.output
