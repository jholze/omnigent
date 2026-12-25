"""Pytest output and plugin events become run counts."""

from __future__ import annotations

import json

import pytest

from omnigent.ci_runs.pytest_progress import PytestProgress


def _feed(lines: list[str]) -> PytestProgress:
    progress = PytestProgress()
    for line in lines:
        progress.feed_line(line + "\n")
    return progress


def test_default_mode_counts_outcome_characters_and_percent() -> None:
    progress = _feed(
        [
            "collected 9 items",
            "tests/test_a.py ..F.s                                    [ 55%]",
            "tests/test_b.py .Ex.                                     [100%]",
        ]
    )
    assert (progress.passed, progress.failed, progress.skipped, progress.errors) == (5, 1, 2, 1)
    assert (progress.total, progress.percent) == (9, 100)
    assert progress.first_failure is None


@pytest.mark.parametrize(
    "line",
    [
        "tests/a.py::test_b[x-1] FAILED                            [ 12%]",
        "[gw3] [ 12%] FAILED tests/a.py::test_b[x-1] ",
    ],
)
def test_verbose_lines_name_the_first_failure(line: str) -> None:
    progress = _feed(["8 workers [40 items]", "tests/a.py::test_a PASSED [  2%]", line])
    assert (progress.passed, progress.failed, progress.total) == (1, 1, 40)
    assert progress.first_failure == "tests/a.py::test_b[x-1]"
    assert progress.percent == 12


def test_final_summary_is_authoritative_and_short_summary_names_failure() -> None:
    progress = _feed(
        [
            "..F.                                                     [100%]",
            "FAILED tests/a.py::test_b - AssertionError: boom",
            "===== 1 failed, 1201 passed, 12 skipped, 2 xfailed, 3 errors in 41.20s =====",
            "..",  # nothing after the summary counts
        ]
    )
    assert (progress.passed, progress.failed, progress.skipped, progress.errors) == (
        1201,
        1,
        14,
        3,
    )
    assert progress.first_failure == "tests/a.py::test_b"
    assert progress.final and progress.percent == 100


def test_quiet_summary_without_rules() -> None:
    progress = _feed(["3 passed, 1 warning in 0.12s"])
    assert progress.final and progress.passed == 3


def test_plugin_events_replace_text_counts() -> None:
    progress = _feed(["..                                                       [ 50%]"])
    assert progress.passed == 2
    events = [
        {"event": "collected", "total": 4},
        {"event": "report", "outcome": "passed", "nodeid": "t.py::a"},
        {"event": "report", "outcome": "errors", "nodeid": "t.py::b"},
        {"event": "report", "outcome": "bogus"},
        {"event": "report", "outcome": []},
    ]
    for event in events:
        progress.feed_plugin_event(json.dumps(event))
    assert not progress.feed_plugin_event("not json")
    # Text progress lines no longer count once the plugin reports.
    progress.feed_line("..                                                       [100%]\n")
    assert (progress.passed, progress.errors, progress.total) == (1, 1, 4)
    assert progress.first_failure == "t.py::b"
    assert progress.percent == 50


def test_out_of_range_text_progress_stays_valid() -> None:
    assert _feed([". [101%]"]).percent == 100


def test_final_counts_ignore_delayed_plugin_reports() -> None:
    progress = _feed(["1 failed, 1 error in 0.2s"])
    assert not progress.feed_plugin_event('{"event":"report","outcome":"passed"}')
    assert (progress.done, progress.failed, progress.errors) == (2, 1, 1)
