"""Pytest plugin ``omnigent ci run`` loads: one JSON line per test outcome.

Standalone and stdlib-only, because it loads into the test project's own
interpreter. Writes to the file named by ``OMNIGENT_CI_EVENTS``; under xdist
only the controller writes.
"""

from __future__ import annotations

import json
import os

import pytest

_EVENTS_ENV = "OMNIGENT_CI_EVENTS"
_active = False
_pending: dict[tuple[str | None, str], str] = {}


def _write(event: dict[str, object]) -> None:
    path = os.environ.get(_EVENTS_ENV)
    if not path or not _active:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")
    except OSError:
        pass


def _outcome(report: pytest.TestReport) -> str | None:
    if report.when == "call" and report.passed:
        return "passed"
    if report.when == "call" and report.failed:
        return "failed"
    if report.failed:
        return "errors"
    if report.skipped:
        return "skipped"
    return None


def pytest_configure(config: pytest.Config) -> None:
    # xdist workers forward their reports to the controller, which writes them.
    global _active
    _active = not hasattr(config, "workerinput")
    _pending.clear()


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    # Under xdist the controller collects nothing; the workers' count follows.
    if session.items:
        _write({"event": "collected", "total": len(session.items)})


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(ids: list[str]) -> None:
    _write({"event": "collected", "total": len(ids)})


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if not _active:
        return
    key = (getattr(report, "worker_id", None), report.nodeid)
    if report.outcome == "rerun":
        _pending.pop(key, None)
        return
    outcome = _outcome(report)
    if report.when in ("setup", "call"):
        if outcome is not None:
            _pending[key] = outcome
        return
    previous = _pending.pop(key, None)
    # Teardown can fail after a passing call. Count the test once with its failure.
    if previous == "failed" or outcome is None:
        outcome = previous
    if outcome is not None:
        _write({"event": "report", "outcome": outcome, "nodeid": report.nodeid})
