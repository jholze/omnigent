"""Run a test command, follow its progress and report it to the session."""

from __future__ import annotations

import os
import queue
import shlex
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, Protocol

from omnigent.ci_runs.model import CI_RUN_EVENT_TYPE, CiRun, summary_line
from omnigent.ci_runs.pytest_progress import PytestProgress

PLUGIN_DIR = Path(__file__).resolve().parent / "_pytest_plugin"
PLUGIN_MODULE = "omnigent_ci_pytest"
EVENTS_ENV = "OMNIGENT_CI_EVENTS"
REPORT_INTERVAL_SECONDS = 2.0
_POLL_SECONDS = 0.25
# Exit codes of a run stopped by a signal: shells report 128+N, Popen -N.
_CANCEL_EXIT_CODES = frozenset({130, 143, -2, -15})


class EventPoster(Protocol):
    """Posts one session event; the wrapper never fails a run on a lost report."""

    def __call__(self, event_type: str, data: dict[str, object]) -> bool: ...


def new_run_id() -> str:
    """A fresh run id, e.g. ``"ci_1a2b3c4d5e6f"``."""
    return f"ci_{uuid.uuid4().hex[:12]}"


def default_log_path(run_id: str) -> Path:
    """Where a run's log goes when the caller names none."""
    import tempfile

    return Path(tempfile.gettempdir()) / "omnigent-ci" / f"{run_id}.log"


def plugin_environment(base: dict[str, str], events_path: Path) -> dict[str, str]:
    """Environment that loads the progress plugin into any pytest the command starts."""
    env = dict(base)
    env[EVENTS_ENV] = str(events_path)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(PLUGIN_DIR), base.get("PYTHONPATH", "")) if part
    )
    env["PYTEST_ADDOPTS"] = " ".join(
        part for part in (base.get("PYTEST_ADDOPTS", ""), f"-p {PLUGIN_MODULE}") if part
    )
    return env


def final_status(exit_code: int, progress: PytestProgress) -> str:
    """The run's outcome from the command's exit code and what it reported."""
    if exit_code == 0:
        return "passed"
    if exit_code in _CANCEL_EXIT_CODES:
        return "cancelled"
    if progress.failed or progress.errors:
        return "failed"
    return "error"


class CiRunTracker:
    """Builds :class:`CiRun` snapshots and decides when one is worth posting."""

    def __init__(
        self,
        *,
        run_id: str,
        name: str,
        command: Sequence[str],
        log_path: Path,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.run_id = run_id
        self.name = name
        self.command = shlex.join(command)[:500]
        self.log_path = log_path
        self.clock = clock
        self.progress = PytestProgress()
        self.started_at = clock()
        self._last_posted: tuple[object, ...] | None = None
        self._last_posted_at = 0.0

    def snapshot(self, *, status: str = "running", exit_code: int | None = None) -> CiRun:
        """The run as it stands now."""
        now = self.clock()
        progress = self.progress
        eta: int | None = None
        if status == "running" and progress.percent and 0 < progress.percent < 100:
            elapsed = now - self.started_at
            eta = round(elapsed * (100 - progress.percent) / progress.percent)
        return CiRun.model_validate(
            {
                "run_id": self.run_id,
                "name": self.name,
                "status": status,
                "percent": 100 if status == "passed" else progress.percent,
                "passed": progress.passed,
                "failed": progress.failed,
                "skipped": progress.skipped,
                "errors": progress.errors,
                "total": progress.total,
                "started_at": self.started_at,
                "updated_at": now,
                "finished_at": None if status == "running" else now,
                "eta_seconds": eta,
                "exit_code": exit_code,
                "first_failure": progress.first_failure,
                "log_path": str(self.log_path),
                "command": self.command,
            }
        )

    def due(self, run: CiRun, *, force: bool = False) -> bool:
        """Post on a status or first-failure change at once, other changes at most every 2 s."""
        key = (
            run.status,
            run.first_failure,
            run.percent,
            run.passed,
            run.failed,
            run.skipped,
            run.errors,
            run.total,
        )
        if key == self._last_posted and not force:
            return False
        urgent = self._last_posted is None or key[:2] != self._last_posted[:2]
        if (
            not (urgent or force)
            and run.updated_at - self._last_posted_at < REPORT_INTERVAL_SECONDS
        ):
            return False
        self._last_posted, self._last_posted_at = key, run.updated_at
        return True


def _pump(stream: IO[str], lines: queue.Queue[str | None]) -> None:
    for line in stream:
        lines.put(line)
    lines.put(None)


def wake_message(run: CiRun) -> dict[str, object]:
    """Hidden message that wakes the session with the run's result."""
    text = f"[System: CI run {run.run_id} finished]\n{summary_line(run)}"
    return {"role": "user", "is_meta": True, "content": [{"type": "input_text", "text": text}]}


def run_and_report(
    *,
    name: str,
    command: Sequence[str],
    post: EventPoster | None,
    run_id: str | None = None,
    log_path: Path | None = None,
    notify_agent: bool = False,
    echo: IO[str] | None = None,
    banner: str | None = None,
    clock: Callable[[], float] = time.time,
) -> tuple[int, CiRun]:
    """Run *command*, tee it to the log, report progress; returns its exit code and last state.

    :param post: Sends a session event; ``None`` runs without reporting.
    :param notify_agent: Post a wake message with the result when the run ends.
    :param echo: Where to copy the command's output, e.g. ``sys.stdout``.
    :param banner: A line written at the top of the log, e.g. a connection warning.
    """
    run_id = run_id or new_run_id()
    log_path = log_path or default_log_path(run_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    events_path = log_path.with_name(f"{log_path.name}.events.jsonl")
    events_path.write_text("", encoding="utf-8")
    tracker = CiRunTracker(
        run_id=run_id, name=name, command=command, log_path=log_path, clock=clock
    )

    def report(run: CiRun, *, force: bool = False) -> None:
        if post is not None and tracker.due(run, force=force):
            post(CI_RUN_EVENT_TYPE, run.model_dump(mode="json"))

    report(tracker.snapshot())
    lines: queue.Queue[str | None] = queue.Queue()
    with (
        log_path.open("w", encoding="utf-8") as log,
        events_path.open("r", encoding="utf-8") as events,
    ):
        if banner:
            log.write(banner + "\n")
        try:
            process = subprocess.Popen(
                list(command),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                errors="replace",
                bufsize=1,
                env=plugin_environment(dict(os.environ), events_path),
            )
        except OSError as exc:
            log.write(f"omnigent ci run: cannot start {command[0]!r}: {exc}\n")
            run = tracker.snapshot(status="error", exit_code=127)
            report(run, force=True)
            return 127, run
        assert process.stdout is not None
        reader = threading.Thread(target=_pump, args=(process.stdout, lines), daemon=True)
        reader.start()
        pending_event = ""
        finished = False
        try:
            while not finished:
                try:
                    line = lines.get(timeout=_POLL_SECONDS)
                except queue.Empty:
                    line = ""
                while line is not None:
                    if line:
                        log.write(line)
                        if echo is not None:
                            echo.write(line)
                        tracker.progress.feed_line(line)
                    try:
                        line = lines.get_nowait()
                    except queue.Empty:
                        break
                else:
                    finished = True
                pending_event += events.read()
                *complete, pending_event = pending_event.split("\n")
                for raw in complete:
                    tracker.progress.feed_plugin_event(raw)
                log.flush()
                report(tracker.snapshot())
            exit_code = process.wait()
        except KeyboardInterrupt:
            process.terminate()
            try:
                exit_code = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                exit_code = process.wait()
            exit_code = 130
    run = tracker.snapshot(status=final_status(exit_code, tracker.progress), exit_code=exit_code)
    report(run, force=True)
    if notify_agent and post is not None:
        post("message", wake_message(run))
    return exit_code, run


def detached_command(
    *, name: str, command: Sequence[str], run_id: str, log_path: Path, extra: Sequence[str]
) -> list[str]:
    """The ``omnigent ci run`` invocation a detached run re-executes in the background."""
    return [
        sys.executable,
        "-P",
        "-m",
        "omnigent",
        "ci",
        "run",
        "--name",
        name,
        "--run-id",
        run_id,
        "--log",
        str(log_path),
        "--notify",
        "--quiet",
        *extra,
        "--",
        *command,
    ]
