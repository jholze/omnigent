"""The ``ci_run`` session event: one test run's progress, as the UI shows it."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

CI_RUN_EVENT_TYPE = "ci_run"
CiRunStatus = Literal["running", "passed", "failed", "error", "cancelled", "no_tests", "stalled"]
FINAL_STATUSES: frozenset[str] = frozenset(
    {"passed", "failed", "error", "cancelled", "no_tests", "stalled"}
)
_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class CiRun(BaseModel):
    """
    Latest known state of one test run in a session.

    :param run_id: Stable id the reporter picks, e.g. ``"ci_1a2b3c"``.
    :param name: Label the agent gave the run, e.g. ``"Fork-CI · unit"``.
    :param status: ``running`` until the command exits, then its outcome.
    :param percent: Progress 0-100 from the runner's own counter, when known.
    :param total: Tests collected, when known.
    :param first_failure: Id of the first failing test, e.g. ``"tests/a.py::test_b"``.
    :param log_path: Absolute path of the full log on the session's host.
    :param eta_seconds: Estimated seconds left, from progress and elapsed time.
    """

    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    run_id: str
    name: str = Field(min_length=1, max_length=120)
    status: CiRunStatus
    percent: int | None = Field(default=None, ge=0, le=100)
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)
    total: int | None = Field(default=None, ge=0)
    started_at: float = Field(ge=0)
    updated_at: float = Field(ge=0)
    finished_at: float | None = Field(default=None, ge=0)
    eta_seconds: int | None = Field(default=None, ge=0)
    exit_code: int | None = None
    first_failure: str | None = Field(default=None, max_length=500)
    log_path: str | None = Field(default=None, max_length=1024)
    command: str | None = Field(default=None, max_length=500)

    @field_validator("run_id")
    @classmethod
    def _check_run_id(cls, value: str) -> str:
        if not _RUN_ID_PATTERN.fullmatch(value):
            raise ValueError("run_id must be 1-64 letters, digits, '_' or '-'")
        return value

    @property
    def is_final(self) -> bool:
        """Whether the run has ended."""
        return self.status in FINAL_STATUSES


def format_duration(seconds: float) -> str:
    """Render a duration compactly, e.g. ``41m12s`` or ``8s``."""
    total = max(0, round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def summary_line(run: CiRun) -> str:
    """One line an agent can act on without reading the log.

    e.g. ``CI Fork-CI · unit: failed — 3 failed, 1201 passed in 41m12s · first
    failure tests/x.py::test_y · log /tmp/ci.log``
    """
    counts = [
        f"{value} {label}"
        for value, label in (
            (run.failed, "failed"),
            (run.errors, "errors"),
            (run.passed, "passed"),
            (run.skipped, "skipped"),
        )
        if value
    ]
    end = run.finished_at if run.finished_at is not None else run.updated_at
    parts = [f"CI {run.name}: {run.status}"]
    detail = ", ".join(counts) if counts else "no tests reported"
    parts[0] += f" — {detail} in {format_duration(end - run.started_at)}"
    if run.exit_code not in (None, 0) and run.status != "failed":
        parts.append(f"exit code {run.exit_code}")
    if run.first_failure:
        parts.append(f"first failure {run.first_failure}")
    if run.log_path:
        parts.append(f"log {run.log_path}")
    return " · ".join(parts)
