"""What CI runs mean to a session: required checks, overall state, overview and freshness."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import ci_status
from omnigent.stores.session_pull_request_store import (
    Relationship,
    SessionPullRequests,
    StoredPullRequest,
)

REPOSITORY = "example-org/example-repo"


def _job(name: str, status: str = "completed", conclusion: str | None = "success") -> dict:
    return {
        "id": 900,
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "runner": "runner-1" if status == "in_progress" else None,
        "started_at": 100.0,
        "completed_at": 160.0,
    }


def _run(jobs: list[dict] | None, **fields: Any) -> dict[str, Any]:
    finished = jobs is None or all(job["status"] == "completed" for job in jobs)
    return {
        "id": 1,
        "name": "CI",
        "sha": "a" * 40,
        "branch": "feature",
        "status": "completed" if finished else "in_progress",
        "conclusion": "success" if finished else None,
        "started_at": 100.0,
        "completed_at": 200.0 if finished else None,
        "typical_seconds": None if finished else 300,
        "jobs": jobs,
        **fields,
    }


FAILED = ("completed", "failure")
RUNNING = ("in_progress", None)
QUEUED = ("queued", None)
PASSED = ("completed", "success")
CANCELLED = ("completed", "cancelled")


@pytest.mark.parametrize(
    ("jobs", "state"),
    [
        ({"Lint": PASSED, "Tests": PASSED}, "passed"),
        # A required failure is final news even while other checks still run.
        ({"Lint": FAILED, "Tests": RUNNING}, "failed"),
        ({"Lint": RUNNING, "Tests": QUEUED}, "running"),
        ({"Lint": PASSED, "Tests": QUEUED}, "queued"),
        ({"Lint": PASSED, "Tests": CANCELLED}, "cancelled"),
        ({"Lint": PASSED, "E2E (non-blocking)": FAILED}, "failed_non_blocking"),
        ({"Lint": RUNNING, "E2E (non-blocking)": FAILED}, "running"),
        ({"Lint": PASSED, "Deploy": ("completed", "action_required")}, "queued"),
    ],
)
def test_a_commit_has_one_overall_state(
    jobs: dict[str, tuple[str, str | None]], state: str
) -> None:
    run = _run([_job(name, *outcome) for name, outcome in jobs.items()])

    assert ci_status.summarize_runs([run], ())["state"] == state


def test_configured_required_checks_decide_and_a_missing_one_is_not_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ci_status.REQUIRED_CHECKS_ENV, '["Lint", "Pytest (SQLite, Linux)"]')
    run = _run([_job("Lint"), _job("Web", *FAILED)])

    summary = ci_status.summarize_runs([run])

    assert summary["state"] == "missing_required"
    assert summary["missing_required"] == ["Pytest (SQLite, Linux)"]
    assert summary["required"] == {"passed": 1, "total": 2}
    assert [check["required"] for check in summary["runs"][0]["checks"]] == [True, False]


@pytest.mark.parametrize("value", ["", "Lint, Web", '{"Lint": true}', "[1]"])
def test_an_unreadable_required_list_falls_back_to_names(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(ci_status.REQUIRED_CHECKS_ENV, value)

    assert ci_status.required_checks() == ()


def test_a_run_without_known_jobs_counts_as_one_check() -> None:
    run = _run(None, conclusion="failure")

    summary = ci_status.summarize_runs([run], ())

    assert (summary["state"], summary["failing"]) == ("failed", ["CI"])
    assert summary["runs"][0]["jobs_known"] is False
    assert summary["completed_at"] == 200.0


def test_an_unfinished_commit_says_when_it_should_be_done() -> None:
    summary = ci_status.summarize_runs([_run([_job("Tests", *RUNNING)])], ())

    assert (summary["active"], summary["completed_at"]) == (True, None)
    assert summary["expected_at"] == 400.0


def test_an_older_commit_is_superseded_by_the_newest() -> None:
    view = ci_status.session_view(
        {
            "commits": [
                {"sha": sha, "runs": [_run([_job("Lint")])]} for sha in ("new", "mid", "old")
            ]
        }
    )

    assert [commit["superseded_by"] for commit in view["commits"]] == [None, "new", "new"]


def _link(number: int, relationship: Relationship = "created") -> StoredPullRequest:
    return StoredPullRequest(
        url=f"https://github.com/{REPOSITORY}/pull/{number}",
        provider="github",
        host="github.com",
        repository=REPOSITORY,
        number=number,
        relationship=relationship,
        first_seen_at=1.0,
        last_seen_at=1.0,
    )


def test_a_pull_request_belongs_to_the_session_that_created_it() -> None:
    stored = {
        "reviewer": SessionPullRequests([_link(7, "worked_on")], synced=True),
        "author": SessionPullRequests([_link(7), _link(8)], synced=True),
    }

    links, readers = ci_status.linked_sessions(
        [("reviewer", "Review"), ("author", "Build"), ("plain", None)], stored
    )

    assert {url[-1]: link.session_id for url, link in links.items()} == {
        "7": "author",
        "8": "author",
    }
    assert readers == {("github.com", REPOSITORY): ["reviewer", "author"]}


def test_the_overview_groups_runs_and_counts_runners_and_queue() -> None:
    head = [
        _run([_job("Tests", *RUNNING), _job("Web", *QUEUED)], id=1, pr_number=7, sha="new"),
        _run([_job("Lint")], id=2, pr_number=7, sha="new", name="Lint"),
    ]
    pr = {"number": 7, "title": "Add", "url": _link(7).url, "branch": "feature"}
    payload = {
        "repository": REPOSITORY,
        "pull_requests": [pr],
        "runners": [{"name": "runner-1", "online": True, "busy": True}],
        "host_load": None,
        "head_runs": head,
        "runs": [
            *head,
            _run([_job("Tests", *FAILED)], id=3, pr_number=7, sha="old"),
            _run([_job("Sync", *QUEUED)], id=4, pr_number=None, branch="main", status="queued"),
        ],
    }
    links = {_link(7).url: ci_status.LinkedSession("author", "Build", "created")}

    view = ci_status.repository_view(payload, links)

    assert [
        (e["group"], e["state"], e["session_id"], e["superseded_by"], len(e["runs"]))
        for e in view["entries"]
    ] == [
        ("running", "running", "author", None, 2),
        ("done", "failed", "author", "new", 1),
        ("queued", "queued", None, None, 1),
    ]
    assert (view["active_runs"], view["busy_runners"], view["queued_jobs"]) == (2, 1, 2)
    assert view["pull_requests"] == [{"url": _link(7).url, "sha": "new", "state": "running"}]


def test_totals_stay_unloaded_until_every_repository_answered() -> None:
    empty = ci_status.repository_view({}, {})
    fresh = {"updated_at": 5.0, "stale": False, "error": None}
    waiting = {
        "updated_at": None,
        "stale": False,
        "error": {"reason": "host_offline", "retry_at": 1},
    }

    assert ci_status.overview_totals([{**empty, **fresh}])["loaded"] is True
    totals = ci_status.overview_totals([{**empty, **fresh}, {**empty, **waiting}])
    assert (totals["loaded"], totals["updated_at"]) == (False, None)
    assert totals["error"]["reason"] == "host_offline"


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class _Reader:
    """Answers each read with the next outcome, and the last one from then on."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def __call__(self) -> dict[str, Any]:
        self.calls += 1
        await asyncio.sleep(0)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def test_clients_asking_together_share_one_read() -> None:
    clock = _Clock()
    snapshots = ci_status.CiSnapshots(now=clock)
    read = _Reader({"commits": []})

    await asyncio.gather(
        *(snapshots.get(("session", "s"), read, account="host") for _ in range(5))
    )
    assert read.calls == 1
    clock.now += ci_status.FRESH_S
    await snapshots.get(("session", "s"), read, account="host")
    assert read.calls == 2


async def test_a_failed_read_keeps_the_last_answer_until_it_is_stale() -> None:
    clock = _Clock()
    snapshots = ci_status.CiSnapshots(now=clock)
    read = _Reader({"commits": ["kept"]}, HTTPException(status_code=502, detail="down"))

    await snapshots.get(("k",), read, account="host")
    clock.now += 30
    payload, freshness = await snapshots.get(("k",), read, account="host")
    assert payload == {"commits": ["kept"]}
    assert (freshness["updated_at"], freshness["stale"]) == (1_000.0, False)
    assert freshness["error"]["reason"] == "github_unreachable"

    clock.now += 31
    _, freshness = await snapshots.get(("k",), read, account="host")
    assert freshness["stale"] is True


async def test_a_rate_limit_pauses_reads_until_githubs_reset() -> None:
    clock = _Clock()
    snapshots = ci_status.CiSnapshots(now=clock)
    limited = {"error": {"reason": "rate_limited", "retry_at": 1_500.0}}
    read = _Reader(limited, {"commits": []})

    _, freshness = await snapshots.get(("k",), read, account="host")
    assert freshness["error"] == {"reason": "rate_limited", "retry_at": 1_500.0}
    clock.now = 1_499.0
    await snapshots.get(("k",), read, account="host")
    assert read.calls == 1
    clock.now = 1_500.0
    _, freshness = await snapshots.get(("k",), read, account="host")
    assert (read.calls, freshness["error"]) == (2, None)


async def test_a_rate_limit_without_a_reset_waits_longer_each_time() -> None:
    clock = _Clock()
    snapshots = ci_status.CiSnapshots(now=clock)
    read = _Reader({"error": {"reason": "rate_limited", "retry_at": None}})
    waits = []
    for _ in range(6):
        _, freshness = await snapshots.get(("k",), read, account="host")
        waits.append(freshness["error"]["retry_at"] - clock.now)
        clock.now = freshness["error"]["retry_at"]

    assert waits == [60, 120, 240, 480, 900, 900]


async def test_a_rate_limit_pauses_every_read_of_the_same_account() -> None:
    clock = _Clock()
    snapshots = ci_status.CiSnapshots(now=clock)
    limited = _Reader({"error": {"reason": "rate_limited", "retry_at": 1_500.0}})
    other = _Reader({"commits": []})

    await snapshots.get(("session", "a"), limited, account="host")
    _, paused = await snapshots.get(("session", "b"), other, account="host")
    _, free = await snapshots.get(("session", "c"), other, account="another")

    assert paused["error"] == {"reason": "rate_limited", "retry_at": 1_500.0}
    assert (free["error"], other.calls) == (None, 1)
    clock.now = 1_500.0
    _, resumed = await snapshots.get(("session", "b"), other, account="host")
    assert (resumed["error"], other.calls) == (None, 2)


async def test_an_unreachable_github_is_tried_less_and_less_up_to_a_minute() -> None:
    clock = _Clock()
    snapshots = ci_status.CiSnapshots(now=clock)
    read = _Reader(HTTPException(status_code=502, detail="down"))
    waits = []
    for _ in range(4):
        _, freshness = await snapshots.get(("k",), read, account="host")
        waits.append(freshness["error"]["retry_at"] - clock.now)
        clock.now = freshness["error"]["retry_at"]

    assert waits == [15, 30, 60, 60]


def test_a_commit_without_runs_supersedes_the_ones_before_it() -> None:
    commit = {"sha": "old", "runs": [_run([_job("Tests")])]}

    view = ci_status.session_view({"head_sha": "new", "commits": [commit]})
    assert view["commits"][0]["superseded_by"] == "new"
    view = ci_status.session_view({"head_sha": "old", "commits": [commit]})
    assert view["commits"][0]["superseded_by"] is None


def test_a_green_pull_request_is_green_whatever_is_read_or_recent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ci_status.REQUIRED_CHECKS_ENV, '["Tests", "Lint"]')
    pr = {"number": 7, "title": "Add", "url": _link(7).url, "branch": "feature"}
    unread = {**_run([], id=1, pr_number=7, sha="new"), "jobs": None}
    lint = _run([_job("Lint")], id=2, pr_number=7, sha="new")

    def states(*head: dict[str, Any]) -> tuple[str, str]:
        # Only the last run finished lately; the others are on the same commit.
        payload = {"pull_requests": [pr], "head_runs": list(head), "runs": [head[-1]]}
        view = ci_status.repository_view(payload, {})
        return view["entries"][0]["state"], view["pull_requests"][0]["state"]

    # Jobs that aren't read yet are unknown, not missing, and a failure may be required.
    assert states(unread, lint) == ("passed", "passed")
    assert states({**unread, "conclusion": "failure"}, lint) == ("failed", "failed")
    tests = _run([_job("Tests")], id=1, pr_number=7, sha="new")
    assert states(tests, lint) == ("passed", "passed")
    failed = _run([_job("Tests", *FAILED)], id=1, pr_number=7, sha="new")
    assert states(failed, lint) == ("failed", "failed")
    assert states(lint) == ("missing_required", "missing_required")


def test_a_rerun_of_an_old_commit_stays_superseded_in_the_overview() -> None:
    pr = {"number": 7, "title": "Add", "url": _link(7).url, "branch": "feature"}
    payload = {
        "pull_requests": [pr],
        "head_runs": [_run([_job("Tests", *FAILED)], id=9, pr_number=7, sha="new")],
        "runs": [_run([_job("Tests")], id=3, pr_number=7, sha="old")],
    }

    entry = ci_status.repository_view(payload, {})["entries"][0]
    assert (entry["sha"], entry["superseded_by"]) == ("old", "new")


@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        (OmnigentError("offline", code=ErrorCode.RUNNER_UNAVAILABLE), "host_offline"),
        # A host or runner from before CI status doesn't know the read.
        (OmnigentError("Resource not found", code=ErrorCode.NOT_FOUND), "unsupported"),
        (OmnigentError("unknown fs op: x", code=ErrorCode.NOT_FOUND), "unsupported"),
        (OmnigentError("Workspace is gone", code=ErrorCode.NOT_FOUND), "workspace_missing"),
        (OmnigentError("not bound", code=ErrorCode.CONFLICT), "host_offline"),
        (HTTPException(status_code=400, detail="unknown host"), "unsupported"),
    ],
)
async def test_a_host_that_cannot_answer_is_an_error_state_not_a_failure(
    raised: Exception, reason: str
) -> None:
    payload, freshness = await ci_status.CiSnapshots(now=_Clock()).get(
        ("k",), _Reader(raised), account="host"
    )

    assert payload is None
    assert freshness["error"]["reason"] == reason and freshness["updated_at"] is None


async def test_a_refusal_is_not_turned_into_a_state() -> None:
    refused = OmnigentError("no", code=ErrorCode.FORBIDDEN)

    with pytest.raises(OmnigentError):
        await ci_status.CiSnapshots().get(("k",), _Reader(refused), account="host")
