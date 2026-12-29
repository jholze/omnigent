"""Run a test command, follow its progress and report it to the session."""

from __future__ import annotations

import os
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from pathlib import Path
from types import FrameType
from typing import IO, Protocol

from omnigent.ci_runs.model import CI_RUN_EVENT_TYPE, CiRun, summary_line
from omnigent.ci_runs.pytest_progress import PytestProgress
from omnigent.cli_diagnostics import redact_secrets
from omnigent.process_logging import redact_log_text

PLUGIN_DIR = Path(__file__).resolve().parent / "_pytest_plugin"
PLUGIN_MODULE = "omnigent_ci_pytest"
EVENTS_ENV = "OMNIGENT_CI_EVENTS"
REPORT_INTERVAL_SECONDS = 2.0
HEARTBEAT_SECONDS = 12.0
_POLL_SECONDS = 0.25
_MAX_LINES_PER_POLL = 512
# Exit codes of a run stopped by a signal: shells report 128+N, Popen -N.
_CANCEL_EXIT_CODES = frozenset({129, 130, 143, -1, -2, -15})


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
    if progress.failed or progress.errors:
        return "failed"
    if exit_code in _CANCEL_EXIT_CODES:
        return "cancelled"
    if exit_code == 0:
        return "passed" if progress.done else "no_tests"
    return "error"


class CiRunTracker:
    """Builds :class:`CiRun` snapshots and decides when one is worth posting."""

    def __init__(
        self,
        *,
        run_id: str,
        name: str,
        log_path: Path,
        command: Sequence[str] = (),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.run_id = run_id
        self.name = name
        self.log_path = log_path
        self.command = (
            redact_secrets(
                redact_log_text(shlex.join(command), include_whitespace_credentials=True)
            )[:500]
            or None
        )
        self.clock = clock
        self.progress = PytestProgress()
        self.started_at = clock()
        self._last_posted: tuple[object, ...] | None = None
        self._last_posted_at = 0.0

    def snapshot(self, *, status: str = "running", exit_code: int | None = None) -> CiRun:
        """The run as it stands now."""
        now = self.clock()
        progress = self.progress
        percent = progress.percent
        if status == "running" and percent is not None:
            percent = min(percent, 99)
        elif status == "no_tests":
            percent = None
        eta: int | None = None
        if status == "running" and progress.percent and 0 < progress.percent < 100:
            elapsed = max(0, now - self.started_at)
            eta = round(elapsed * (100 - progress.percent) / progress.percent)
        return CiRun.model_validate(
            {
                "run_id": self.run_id,
                "name": self.name,
                "status": status,
                "percent": 100 if status == "passed" else percent,
                "command": self.command,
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
        if (
            key == self._last_posted
            and not force
            and (run.is_final or run.updated_at - self._last_posted_at < HEARTBEAT_SECONDS)
        ):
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
    try:
        for line in stream:
            lines.put(line)
    finally:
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
        run_id=run_id, name=name, log_path=log_path, command=command, clock=clock
    )

    def report(run: CiRun, *, force: bool = False) -> None:
        if post is not None and tracker.due(run, force=force):
            post(CI_RUN_EVENT_TYPE, run.model_dump(mode="json"))

    interrupted = 0

    def stop(signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = signum

    def terminate(process: subprocess.Popen[str]) -> None:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def follow(process: subprocess.Popen[str], log: IO[str], events: IO[str]) -> int:
        lines: queue.Queue[str | None] = queue.Queue()
        assert process.stdout is not None
        reader = threading.Thread(target=_pump, args=(process.stdout, lines), daemon=True)
        reader.start()
        pending_event = ""
        finished = False
        while not interrupted:
            # Always check plugin events and heartbeats, even under continuous output.
            for index in range(_MAX_LINES_PER_POLL):
                if interrupted:
                    break
                try:
                    line = lines.get(timeout=_POLL_SECONDS if index == 0 else 0)
                except queue.Empty:
                    break
                if line is None:
                    finished = True
                    break
                log.write(line)
                if echo is not None:
                    echo.write(line)
                tracker.progress.feed_line(line)
            exited = finished and process.poll() is not None
            pending_event += events.read()
            *complete, pending_event = pending_event.split("\n")
            for raw in complete:
                tracker.progress.feed_plugin_event(raw)
            log.flush()
            report(tracker.snapshot())
            if exited:
                break
        return 128 + interrupted if interrupted else process.wait()

    exit_code = 1
    with ExitStack() as handlers:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
                # Under ``nohup`` SIGHUP is already ignored; keep it that way.
                if sig is not None and signal.getsignal(sig) is not signal.SIG_IGN:
                    previous = signal.signal(sig, stop)
                    handlers.callback(signal.signal, sig, previous)
        try:
            report(tracker.snapshot())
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
                    exit_code = 127
                else:
                    try:
                        exit_code = follow(process, log, events)
                    finally:
                        terminate(process)
        except KeyboardInterrupt:
            interrupted = signal.SIGINT
        finally:
            if interrupted:
                exit_code = 128 + interrupted
            run = tracker.snapshot(
                status="cancelled" if interrupted else final_status(exit_code, tracker.progress),
                exit_code=exit_code,
            )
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
