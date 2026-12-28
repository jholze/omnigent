"""``run_and_report`` runs a command, follows its progress and reports it."""

from __future__ import annotations

import shlex
import signal
import sys
import textwrap
from pathlib import Path

import pytest

from omnigent.ci_runs.model import CiRun, summary_line
from omnigent.ci_runs.pytest_progress import PytestProgress
from omnigent.ci_runs.reporter import (
    PLUGIN_MODULE,
    CiRunTracker,
    final_status,
    plugin_environment,
    run_and_report,
)

Posted = list[tuple[str, dict[str, object]]]


def _poster(posted: Posted):  # type: ignore[no-untyped-def]
    def post(event_type: str, data: dict[str, object]) -> bool:
        posted.append((event_type, data))
        return True

    return post


def _script(tmp_path: Path, body: str) -> list[str]:
    script = tmp_path / "fake_suite.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(script)]


def test_reports_progress_final_state_and_wakes_the_agent(tmp_path: Path) -> None:
    command = _script(
        tmp_path,
        """
        import sys
        print("collected 4 items")
        print("tests/a.py ..F.                     [100%]")
        print("FAILED tests/a.py::test_c - assert 1 == 2")
        print("===== 1 failed, 3 passed in 0.10s =====")
        sys.exit(1)
        """,
    )
    posted: Posted = []
    log = tmp_path / "logs" / "run.log"
    exit_code, run = run_and_report(
        name="unit",
        command=command,
        post=_poster(posted),
        run_id="ci_test1",
        log_path=log,
        notify_agent=True,
    )
    assert exit_code == 1
    assert (run.status, run.passed, run.failed, run.total) == ("failed", 3, 1, 4)
    assert run.first_failure == "tests/a.py::test_c"
    assert "collected 4 items" in log.read_text(encoding="utf-8")

    runs = [CiRun.model_validate(data) for kind, data in posted if kind == "ci_run"]
    assert runs[0].status == "running" and runs[-1].status == "failed"
    assert all(item.run_id == "ci_test1" and item.command == shlex.join(command) for item in runs)
    kind, wake = posted[-1]
    assert kind == "message" and wake["is_meta"] is True
    text = wake["content"][0]["text"]  # type: ignore[index]
    assert text.startswith("[System: CI run ci_test1 finished]")
    assert "first failure tests/a.py::test_c" in text


def test_missing_program_reports_and_wakes_the_agent(tmp_path: Path) -> None:
    posted: Posted = []
    exit_code, run = run_and_report(
        name="x",
        command=["/nonexistent/program"],
        post=_poster(posted),
        log_path=tmp_path / "x.log",
        notify_agent=True,
    )
    assert exit_code == 127 and run.status == "error"
    assert [kind for kind, _ in posted] == ["ci_run", "ci_run", "message"]
    assert posted[1][1]["status"] == "error"


@pytest.mark.parametrize("workers", [None, "2"])
def test_plugin_reports_each_outcome_live(tmp_path: Path, workers: str | None) -> None:
    tests = tmp_path / "suite"
    tests.mkdir()
    (tests / "test_sample.py").write_text(
        textwrap.dedent(
            """
            import pytest
            def test_ok(): pass
            def test_bad(): assert False
            @pytest.mark.skip
            def test_skipped(): pass
            @pytest.fixture
            def broken(): raise RuntimeError
            def test_error(broken): pass
            """
        ),
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tests)]
    if workers:
        command[3:3] = ["-n", workers]
    _, run = run_and_report(name="real", command=command, post=None, log_path=tmp_path / "r.log")
    events = (tmp_path / "r.log.events.jsonl").read_text(encoding="utf-8")
    assert '"outcome": "failed"' in events
    assert (run.passed, run.failed, run.skipped, run.errors, run.total) == (1, 1, 1, 1, 4)
    # Under xdist either broken test can finish first.
    assert run.first_failure is not None
    assert run.first_failure.endswith(("test_sample.py::test_bad", "test_sample.py::test_error"))
    assert run.status == "failed"


@pytest.mark.parametrize("workers", [None, "2"])
def test_plugin_counts_teardown_failure_without_terminal_summary(
    tmp_path: Path, workers: str | None
) -> None:
    suite = tmp_path / "test_teardown.py"
    suite.write_text(
        textwrap.dedent(
            """
            import pytest

            @pytest.fixture
            def resource():
                yield
                raise RuntimeError("could not release")

            def test_teardown(resource):
                pass
            """
        ),
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", "-p", "no:terminal", str(suite)]
    if workers:
        command[3:3] = ["-n", workers]
    _, run = run_and_report(
        name="teardown", command=command, post=None, log_path=tmp_path / "r.log"
    )
    assert (run.status, run.passed, run.errors, run.total) == ("failed", 0, 1, 1)
    assert run.first_failure and run.first_failure.endswith("test_teardown.py::test_teardown")


def test_plugin_environment_appends_to_existing_settings(tmp_path: Path) -> None:
    env = plugin_environment(
        {"PYTHONPATH": "/existing", "PYTEST_ADDOPTS": "-x"}, tmp_path / "events"
    )
    assert env["PYTHONPATH"].endswith("/existing")
    assert env["PYTEST_ADDOPTS"] == f"-x -p {PLUGIN_MODULE}"
    assert env["OMNIGENT_CI_EVENTS"] == str(tmp_path / "events")


@pytest.mark.parametrize(
    ("exit_code", "failed", "expected"),
    [
        (0, 0, "no_tests"),
        (0, 2, "failed"),
        (1, 2, "failed"),
        (130, 0, "cancelled"),
        (5, 0, "error"),
        (2, 0, "error"),
    ],
)
def test_final_status(exit_code: int, failed: int, expected: str) -> None:
    assert final_status(exit_code, PytestProgress(failed=failed)) == expected


def test_summary_line_is_compact() -> None:
    run = CiRun(
        run_id="ci_1",
        name="DB",
        status="error",
        passed=0,
        started_at=0,
        updated_at=8,
        finished_at=2472,
        exit_code=5,
        log_path="/tmp/l.log",
    )
    assert (
        summary_line(run)
        == "CI DB: error — no tests reported in 41m12s · exit code 5 · log /tmp/l.log"
    )


@pytest.mark.parametrize(
    ("output", "status"),
    [
        ("1 failed in 0.1s", "failed"),
        ("1 error in 0.1s", "failed"),
        ("collected 0 items", "no_tests"),
        ("1 skipped in 0.1s", "passed"),
    ],
)
def test_successful_shell_reports_actual_outcome(tmp_path: Path, output: str, status: str) -> None:
    posted: Posted = []
    code, run = run_and_report(
        name="suite",
        command=_script(tmp_path, f"print({output!r})"),
        post=_poster(posted),
        log_path=tmp_path / "run.log",
    )
    assert code == 0 and run.status == status
    assert posted[-1][1]["status"] == status and run.finished_at is not None
    if status == "no_tests":
        assert run.percent is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_signal_closes_run(tmp_path: Path, name: str) -> None:
    signum = getattr(signal, name)
    original = signal.getsignal(signum)
    posted: Posted = []
    command = _script(
        tmp_path, f"import os, time; os.kill(os.getppid(), {int(signum)}); time.sleep(3)"
    )
    code, run = run_and_report(
        name=name, command=command, post=_poster(posted), log_path=tmp_path / "run.log"
    )
    assert code == 128 + signum and run.status == "cancelled"
    assert run.finished_at is not None
    assert [data for _, data in posted if data["status"] != "running"] == [run.model_dump()]
    assert signal.getsignal(signum) == original


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_an_ignored_hangup_stays_ignored(tmp_path: Path) -> None:
    """``nohup`` ignores SIGHUP, so closing the terminal must not cancel the run."""
    original = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        command = _script(
            tmp_path,
            """
            import os, signal
            os.kill(os.getppid(), signal.SIGHUP)
            print("1 passed in 0.10s", flush=True)
            """,
        )
        code, run = run_and_report(
            name="nohup", command=command, post=None, log_path=tmp_path / "run.log"
        )
        assert (code, run.status) == (0, "passed")
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, original)


def test_heartbeat_and_finished_progress(tmp_path: Path) -> None:
    now = 100.0
    tracker = CiRunTracker(
        run_id="ci_test",
        name="suite",
        log_path=tmp_path / "run.log",
        clock=lambda: now,
        command=["pytest", "a" * 600],
    )
    tracker.progress.feed_line("1 passed in 0.1s")
    running = tracker.snapshot()
    assert running.percent == 99 and running.eta_seconds is None
    assert running.command and len(running.command) == 500
    assert tracker.due(running)
    now += 11
    assert not tracker.due(tracker.snapshot())
    now += 1
    assert tracker.due(tracker.snapshot())
    assert tracker.due(tracker.snapshot(status="passed"))
    now += 20
    assert not tracker.due(tracker.snapshot(status="passed"))


def test_command_scrubbed_before_truncation(tmp_path: Path) -> None:
    tracker = CiRunTracker(
        run_id="ci_test",
        name="suite",
        log_path=tmp_path / "run.log",
        command=["pytest", "--password", "example value", "test file.py"],
    )
    command = tracker.snapshot().command
    assert command and "example value" not in command and "'test file.py'" in command


def test_heartbeat_during_continuous_output(tmp_path: Path) -> None:
    from io import StringIO

    output = StringIO()
    posted: Posted = []
    command = _script(tmp_path, 'print("log\\n" * 2048 + "1 failed in 0.1s")')
    _, run = run_and_report(
        name="verbose",
        command=command,
        post=_poster(posted),
        log_path=tmp_path / "run.log",
        echo=output,
        clock=lambda: output.tell() / 100,
    )
    assert any(data["status"] == "running" and data["failed"] == 0 for _, data in posted[1:])
    assert run.status == "failed" and output.getvalue().count("log\n") == 2048
