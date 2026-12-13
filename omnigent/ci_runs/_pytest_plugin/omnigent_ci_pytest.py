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
_state: dict[str, object] = {"active": False, "reported": set()}


def _write(event: dict[str, object]) -> None:
    path = os.environ.get(_EVENTS_ENV)
    if not path or not _state["active"]:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")
    except OSError:
        pass


def _outcome(report: pytest.TestReport) -> str | None:
    if report.when == "call":
        if report.passed:
            return "passed"
        return "failed" if report.failed else "skipped"
    if report.failed:
        return "errors"
    if report.when == "setup" and report.skipped:
        return "skipped"
    return None


def pytest_configure(config: pytest.Config) -> None:
    # xdist workers forward their reports to the controller, which writes them.
    _state["active"] = not hasattr(config, "workerinput")
    _state["reported"] = set()


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    # Under xdist the controller collects nothing; the workers' count follows.
    if session.items:
        _write({"event": "collected", "total": len(session.items)})


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(ids: list[str]) -> None:
    _write({"event": "collected", "total": len(ids)})


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    outcome = _outcome(report)
    reported = _state["reported"]
    if outcome is None or not isinstance(reported, set) or report.nodeid in reported:
        # A test that failed in call and errored in teardown counts once.
        return
    reported.add(report.nodeid)
    _write({"event": "report", "outcome": outcome, "nodeid": report.nodeid})
