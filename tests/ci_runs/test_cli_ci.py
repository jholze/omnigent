"""``omnigent ci run`` resolves its session and detaches on request."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from omnigent import cli_ci
from omnigent.cli_ci import session_from_environment


def test_session_comes_from_the_agent_shell() -> None:
    assert session_from_environment({}) is None
    assert session_from_environment({"OMNIGENT_RUNNER_PRIMARY_SESSION_ID": "s1"}) == "s1"
    both = {
        "OMNIGENT_TERMINAL_LAUNCH_SESSION_ID": "s2",
        "OMNIGENT_RUNNER_PRIMARY_SESSION_ID": "s1",
    }
    assert session_from_environment(both) == "s2"


def test_foreground_run_passes_through_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.cli import cli

    posted: list[str] = []
    monkeypatch.setattr(
        cli_ci, "_make_poster", lambda server, session: lambda kind, data: posted.append(kind)
    )
    result = CliRunner().invoke(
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
            "--",
            sys.executable,
            "-c",
            "print('3 passed in 0.01s'); raise SystemExit(0)",
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines()[-1].startswith("CI unit: passed — 3 passed in ")
    assert posted and set(posted) == {"ci_run"}


def test_detach_starts_a_notifying_background_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.cli import cli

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
    assert "Started CI run ci_" in result.output and "no need to poll" in result.output
    args = started[0]["args"]
    assert args[-3:] == ["--", "pytest", "-x"]
    assert "--notify" in args and args[args.index("--session") + 1] == "s9"
    assert started[0]["start_new_session"] is True
