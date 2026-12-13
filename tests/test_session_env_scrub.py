"""The suite drops session context it inherits from an Omnigent agent shell."""

from __future__ import annotations

import os

from tests._helpers.session_env import drop_inherited_session_env


def test_drop_inherited_session_env_keeps_suite_settings() -> None:
    """Runner, terminal and logging context goes; suite isolation settings stay."""
    environ = {
        "OMNIGENT": "1",
        "OMNIGENT_RUNNER_ZYGOTE_HARNESS_FD": "5",
        "OMNIGENT_RUNNER_ID": "session-runner",
        "OMNIGENT_RUNNER_DELEGATED_AUTH": "1",
        "OMNIGENT_TERMINAL_LAUNCH_SESSION_ID": "session",
        "OMNIGENT_PROCESS_LOG_FILE": "/sessions/runner.log",
        "OMNIGENT_EXECUTION_SOURCE": "interactive",
        "OMNIGENT_USER_ID": "owner",
        "OMNIGENT_DATA_DIR": "/suite/data",
        "OMNIGENT_HARNESS_TMP_PARENT": "/suite/harness",
        "PATH": "/usr/bin",
    }

    removed = drop_inherited_session_env(environ)

    assert environ == {
        "OMNIGENT_DATA_DIR": "/suite/data",
        "OMNIGENT_HARNESS_TMP_PARENT": "/suite/harness",
        "PATH": "/usr/bin",
    }
    assert "OMNIGENT_RUNNER_ZYGOTE_HARNESS_FD" in removed


def test_suite_process_has_no_session_context() -> None:
    """``tests/conftest.py`` scrubs the pytest process before fixtures spawn children."""
    assert drop_inherited_session_env(dict(os.environ)) == []
