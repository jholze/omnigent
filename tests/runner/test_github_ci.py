"""Reading GitHub Actions runs, jobs and failed-step logs through ``gh``.

Only the ``gh`` and ``git`` processes are faked, so host checks, account choice and the
shaping of GitHub's answers run as they really do.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.host.connect import HostProcess
from omnigent.runner import create_runner_app, github_ci, pr_resource
from omnigent.runner import github_resource as github
from omnigent.runner.session_prs import PullRequestRef
from omnigent.workspace_fs import WorkspaceReader
from tests.runner.helpers import NullServerClient

REPOSITORY = "example-org/example-repo"
PR_URL = f"https://github.com/{REPOSITORY}/pull/7"
OLD_SHA = "a" * 40
NEW_SHA = "b" * 40


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(run_id: int, **fields: Any) -> dict[str, Any]:
    started = fields.pop("started", time.time() - 300)
    return {
        "id": run_id,
        "name": "CI",
        "path": ".github/workflows/ci.yml",
        "run_attempt": 1,
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "html_url": f"https://github.com/{REPOSITORY}/actions/runs/{run_id}",
        "head_sha": NEW_SHA,
        "head_branch": "feature",
        "head_repository": {"full_name": REPOSITORY},
        "run_started_at": _iso(started),
        "created_at": _iso(started),
        "updated_at": _iso(started + 100),
        **fields,
    }


def _job(name: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": 900,
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "runner_name": "runner-1",
        "created_at": "2026-12-01T10:00:00Z",
        "started_at": "2026-12-01T10:00:05Z",
        "completed_at": "2026-12-01T10:01:00Z",
        "html_url": f"https://github.com/{REPOSITORY}/actions/runs/1/job/900",
        "steps": [],
        **fields,
    }


class FakeGitHub:
    """Answers ``gh api`` GETs by endpoint, recording each one."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.answers: dict[str, Any] = {}
        self.failure: tuple[int, str] | None = None

    def run(
        self, argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
    ) -> tuple[int | None, str, str]:
        del cwd, timeout, env
        if argv[0] == "git":
            return 1, "", "not a repository"
        assert argv[:4] == ["gh", "api", "--hostname", "github.com"] and len(argv) == 5, argv
        endpoint = argv[4].removeprefix(f"repos/{REPOSITORY}/")
        self.calls.append(endpoint)
        if self.failure is not None:
            return self.failure[0], "", self.failure[1]
        # The longest matching prefix wins, so a query string needs no spelling out.
        for prefix in sorted(self.answers, key=len, reverse=True):
            if endpoint.startswith(prefix):
                answer = self.answers[prefix]
                return 0, answer if isinstance(answer, str) else json.dumps(answer), ""
        return 1, "", "gh: Not Found (HTTP 404)"


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeGitHub]:
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: None)
    monkeypatch.setattr(github_ci, "_host_load", lambda: None)
    fake = FakeGitHub()
    fake.answers["pulls/7"] = {
        "title": "Add a feature",
        "html_url": PR_URL,
        "state": "open",
        "merged_at": None,
        "created_at": _iso(time.time() - 1000),
        "head": {"ref": "feature", "sha": NEW_SHA, "repo": {"full_name": REPOSITORY}},
    }
    monkeypatch.setattr(github, "_run", fake.run)
    github_ci.forget_reads()
    yield fake
    github_ci.forget_reads()


def _session_ci(tmp_path: Path) -> dict[str, Any]:
    return github_ci.session_ci(str(tmp_path), PullRequestRef.from_url(PR_URL))


def test_session_ci_groups_a_branchs_runs_by_commit(gh: FakeGitHub, tmp_path: Path) -> None:
    now = time.time()
    gh.answers["actions/runs?"] = {
        "workflow_runs": [
            _run(3, status="in_progress", conclusion=None, started=now - 60),
            # The same workflow and commit, started again by a label change.
            _run(2, conclusion="failure", started=now - 90),
            _run(4, conclusion="skipped", path=".github/workflows/labels.yml", started=now - 10),
            _run(5, head_repository={"full_name": "someone/fork"}, started=now - 5),
            _run(1, head_sha=OLD_SHA, started=now - 900),
        ]
    }
    gh.answers["actions/runs/3/jobs"] = {
        "jobs": [
            _job("Lint"),
            _job("Tests", status="queued", conclusion=None, runner_name=None, completed_at=None),
        ]
    }
    gh.answers["actions/runs/1/jobs"] = {"jobs": [_job("Lint")]}

    payload = _session_ci(tmp_path)

    assert payload["pr"] == {
        "number": 7,
        "title": "Add a feature",
        "url": PR_URL,
        "state": "OPEN",
        "opened_sha": OLD_SHA,
    }
    assert (payload["host"], payload["repository"], payload["branch"]) == (
        "github.com",
        REPOSITORY,
        "feature",
    )
    assert [(c["sha"], [run["id"] for run in c["runs"]]) for c in payload["commits"]] == [
        (NEW_SHA, [3]),
        (OLD_SHA, [1]),
    ]
    newest = payload["commits"][0]["runs"][0]
    assert newest["typical_seconds"] == 100
    assert [(job["name"], job["runner"]) for job in newest["jobs"]] == [
        ("Lint", "runner-1"),
        ("Tests", None),
    ]
    # GitHub stamps a start on a job that still waits.
    assert newest["jobs"][1]["started_at"] is None
    # An older commit keeps its checks after the next push.
    assert [job["name"] for job in payload["commits"][1]["runs"][0]["jobs"]] == ["Lint"]


def _rerun(run_id: int, sha: str, *, created: float) -> dict[str, Any]:
    """An older commit's run, started again just now."""
    now = time.time()
    return _run(run_id, head_sha=sha, started=now - 200, created_at=_iso(created))


def test_a_rerun_does_not_make_an_old_commit_the_newest(gh: FakeGitHub, tmp_path: Path) -> None:
    now = time.time()
    gh.answers["actions/runs?"] = {
        "workflow_runs": [
            _rerun(1, OLD_SHA, created=now - 5000),
            _run(2, conclusion="failure", started=now - 900),
        ]
    }
    gh.answers["pulls?"] = [{**gh.answers["pulls/7"], "number": 7}]

    session = _session_ci(tmp_path)
    overview = github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)

    assert [commit["sha"] for commit in session["commits"]] == [NEW_SHA, OLD_SHA]
    assert session["head_sha"] == NEW_SHA
    assert [run["sha"] for run in overview["head_runs"]] == [NEW_SHA]


def test_a_push_without_runs_yet_is_still_the_newest_commit(
    gh: FakeGitHub, tmp_path: Path
) -> None:
    gh.answers["actions/runs?"] = {"workflow_runs": [_run(1, head_sha=OLD_SHA)]}
    gh.answers["pulls?"] = [{**gh.answers["pulls/7"], "number": 7}]

    session = _session_ci(tmp_path)
    overview = github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)

    assert (session["head_sha"], [c["sha"] for c in session["commits"]]) == (NEW_SHA, [OLD_SHA])
    # The old commit's result would pass for the pull request's.
    assert overview["head_runs"] == []


def test_a_branch_reset_to_an_older_commit_shows_that_one(gh: FakeGitHub, tmp_path: Path) -> None:
    now = time.time()
    gh.answers["actions/runs?"] = {
        "workflow_runs": [
            _run(2, head_sha=OLD_SHA, started=now - 300),
            _run(1, conclusion="failure", started=now - 900),
        ]
    }
    gh.answers["pulls?"] = [{**gh.answers["pulls/7"], "number": 7}]

    overview = github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)

    assert [run["id"] for run in overview["head_runs"]] == [1]
    # The kept list may only be older than the last push, so it is read again first.
    assert sum(call.startswith("pulls?") for call in gh.calls) == 2


def test_a_failure_off_the_repositorys_page_still_counts(gh: FakeGitHub, tmp_path: Path) -> None:
    now = time.time()
    triage = _run(500, path=".github/workflows/triage.yml", started=now - 60)
    others = [
        _run(number, head_branch="main", event="push", started=now - 100)
        for number in range(1, 100)
    ]
    gh.answers["actions/runs?per_page"] = {"workflow_runs": [triage, *others]}
    gh.answers["actions/runs?status"] = {"workflow_runs": []}
    gh.answers["actions/runs?head_sha"] = {
        "workflow_runs": [triage, _run(400, conclusion="failure", started=now - 20_000)]
    }
    gh.answers["pulls?"] = [{**gh.answers["pulls/7"], "number": 7}]

    for _ in range(2):
        overview = github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)
        assert [(run["id"], run["pr_number"]) for run in overview["head_runs"]] == [
            (500, 7),
            (400, 7),
        ]
    assert sum(call.startswith("actions/runs?head_sha") for call in gh.calls) == 1

    # The failed run is redone: listed while it runs, off the page again when it passed.
    # Unfinished runs are kept for a minute, so each step is a minute later.
    github_ci._minute_kept.clear()
    redone = _run(400, status="in_progress", started=now - 20_000)
    gh.answers["actions/runs?status=in_progress"] = {"workflow_runs": [redone]}
    github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)
    github_ci._minute_kept.clear()
    gh.answers["actions/runs?status=in_progress"] = {"workflow_runs": []}
    gh.answers["actions/runs?head_sha"] = {
        "workflow_runs": [triage, _run(400, started=now - 20_000)]
    }
    overview = github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)
    assert [run["conclusion"] for run in overview["head_runs"]] == ["success", "success"]


def test_more_open_pull_requests_than_one_read_looks_up_all_follow(
    gh: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_ci, "_MAX_HEAD_READS", 2)
    pull = gh.answers["pulls/7"]
    gh.answers["actions/runs?per_page"] = {
        "workflow_runs": [
            _run(number, head_branch=f"b{min(number, 3)}", head_sha=f"{min(number, 3)}" * 40)
            for number in range(1, 101)
        ]
    }
    gh.answers["actions/runs?status"] = {"workflow_runs": []}
    gh.answers["actions/runs?head_sha"] = {"workflow_runs": []}
    gh.answers["pulls?"] = [
        {**pull, "number": n, "head": {**pull["head"], "ref": f"b{n}", "sha": f"{n}" * 40}}
        for n in (1, 2, 3)
    ]

    known = [
        {
            run["pr_number"]
            for run in github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)[
                "head_runs"
            ]
        }
        for _ in range(2)
    ]
    assert len(known[0]) == 2 and known[1] == {1, 2, 3}


def test_a_skipped_run_does_not_hide_the_failure_before_it(gh: FakeGitHub, tmp_path: Path) -> None:
    now = time.time()
    gh.answers["actions/runs?"] = {
        "workflow_runs": [
            _run(2, conclusion="skipped", started=now - 60),
            _run(1, conclusion="failure", started=now - 300),
        ]
    }
    gh.answers["pulls?"] = [{**gh.answers["pulls/7"], "number": 7}]

    overview = github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)

    assert [run["id"] for run in overview["runs"]] == [1]
    assert [run["id"] for run in overview["head_runs"]] == [1]


def test_a_finished_runs_jobs_are_read_once(gh: FakeGitHub, tmp_path: Path) -> None:
    gh.answers["actions/runs?"] = {"workflow_runs": [_run(1)]}
    gh.answers["actions/runs/1/jobs"] = {"jobs": [_job("Lint")]}

    first, second = _session_ci(tmp_path), _session_ci(tmp_path)

    assert first == second
    assert gh.calls.count("actions/runs/1/jobs?per_page=100") == 1


def test_a_workspace_without_a_pull_request_or_branch_has_no_ci(
    gh: FakeGitHub, tmp_path: Path
) -> None:
    payload = github_ci.session_ci(str(tmp_path), None)

    assert payload["commits"] == [] and payload["pr"] is None
    assert gh.calls == []


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        ("gh: API rate limit exceeded for user (HTTP 403)", "rate_limited"),
        ("gh: Bad credentials (HTTP 401)", "auth_required"),
        ("gh: Not Found (HTTP 404)", "not_found"),
        ("error connecting to api.github.com", "github_unreachable"),
    ],
)
def test_a_failed_read_names_its_reason_and_nothing_else(
    gh: FakeGitHub, tmp_path: Path, stderr: str, reason: str
) -> None:
    gh.failure = (1, stderr)

    # The server knows the pull request before this host's own registry does.
    with pr_resource.server_tracking(True, PR_URL):
        answered = pr_resource.pr_ci(str(tmp_path), session_id="session")

    assert answered == {"error": {"reason": reason, "retry_at": None}}


def test_repository_ci_lists_what_runs_now_and_finished_lately(
    gh: FakeGitHub, tmp_path: Path
) -> None:
    now = time.time()
    gh.answers["actions/runs?"] = {
        "workflow_runs": [
            _run(1, status="in_progress", conclusion=None),
            _run(2, head_branch="main", event="push", started=now - 600),
            _run(3, head_branch="old", started=now - 3 * 3600),
            # No runner took it for days, so it will never start.
            _run(4, head_branch="stuck", status="queued", conclusion=None, started=now - 200_000),
            _run(5, head_branch="waiting", status="queued", conclusion=None),
        ]
    }
    gh.answers["actions/runs/1/jobs"] = {"jobs": [_job("Tests", status="in_progress")]}
    gh.answers["actions/runs/5/jobs"] = {"jobs": []}
    gh.answers["pulls?"] = [
        {
            "number": number,
            "title": "Add a feature",
            "html_url": PR_URL.replace("/7", f"/{number}"),
            "state": state,
            "head": {"ref": branch, "sha": NEW_SHA, "repo": {"full_name": REPOSITORY}},
        }
        # The branch's closed pull request was updated last, but the open one owns its runs.
        for number, state, branch in (
            (6, "closed", "feature"),
            (7, "open", "feature"),
            (5, "closed", "waiting"),
        )
    ]
    gh.answers["actions/runners"] = {
        "runners": [{"name": "runner-1", "status": "online", "busy": True}]
    }

    payload = pr_resource.repository_ci(str(tmp_path), host="github.com", repository=REPOSITORY)

    assert {run["id"]: run["pr_number"] for run in payload["runs"]} == {1: 7, 2: None, 5: 5}
    # The newest commit's result stays known after its run left the recent list.
    assert [run["id"] for run in payload["head_runs"]] == [1]
    assert payload["runners"] == [{"name": "runner-1", "online": True, "busy": True}]
    assert {pr["number"]: pr["url"] for pr in payload["pull_requests"]}[7] == PR_URL


def test_job_reads_are_capped_and_catch_up_later(gh: FakeGitHub, tmp_path: Path) -> None:
    shown = github_ci._MAX_JOB_READS + 3
    gh.answers["actions/runs?"] = {
        "workflow_runs": [
            _run(number, conclusion="failure", path=f".github/workflows/{number}.yml")
            for number in range(1, shown + 1)
        ]
    }
    for number in range(1, shown + 1):
        gh.answers[f"actions/runs/{number}/jobs"] = {"jobs": [_job("Tests")]}

    def known() -> int:
        return sum(run["jobs"] is not None for run in _session_ci(tmp_path)["commits"][0]["runs"])

    assert [known(), known()] == [github_ci._MAX_JOB_READS, shown]


def test_runners_the_account_may_not_list_are_unknown(gh: FakeGitHub, tmp_path: Path) -> None:
    gh.answers["actions/runs?"] = {"workflow_runs": []}
    gh.answers["pulls?"] = []

    payload = github_ci.repository_ci(str(tmp_path), "github.com", REPOSITORY)

    assert payload["runners"] is None and payload["runs"] == []


@pytest.mark.parametrize(
    ("host", "repository"),
    [
        ("github.com", "example-org/../user"),
        ("github.com", "example-org/repo?x=1"),
        ("github.com", "example-org/.."),
        ("unknown.example.com", REPOSITORY),
    ],
)
def test_only_a_repository_on_a_known_host_is_read(
    gh: FakeGitHub, tmp_path: Path, host: str, repository: str
) -> None:
    with pytest.raises(ValueError):
        pr_resource.repository_ci(str(tmp_path), host=host, repository=repository)
    with pytest.raises(ValueError):
        pr_resource.ci_job_log(str(tmp_path), host=host, repository=repository, job_id=1)
    assert gh.calls == []


def test_a_job_log_shows_the_end_of_the_failed_step(gh: FakeGitHub, tmp_path: Path) -> None:
    gh.answers["actions/jobs/900"] = _job(
        "Tests",
        conclusion="failure",
        steps=[
            {"name": "Set up", "conclusion": "success"},
            {
                "name": "Run pytest",
                "conclusion": "failure",
                "started_at": "2026-12-01T10:00:10Z",
                "completed_at": "2026-12-01T10:00:40Z",
            },
        ],
    )
    lines = ["2026-12-01T10:00:08.1Z set up"]
    lines += [f"2026-12-01T10:00:20.1Z line {number}" for number in range(40)]
    lines += [
        "2026-12-01T10:00:39.1Z \x1b[31mFAILED\x1b[0m test_a",
        "2026-12-01T10:00:40.1Z ##[error]Process completed with exit code 1.",
        "2026-12-01T10:00:40.2Z ##[group]Post checkout",
    ]
    gh.answers["actions/jobs/900/logs"] = "\n".join(lines)

    def read() -> dict[str, Any]:
        return pr_resource.ci_job_log(
            str(tmp_path), host="github.com", repository=REPOSITORY, job_id=900
        )

    payload = read()

    assert payload["step"] == "Run pytest"
    assert len(payload["lines"]) == github_ci.LOG_EXCERPT_LINES
    assert payload["lines"][-2:] == [
        "FAILED test_a",
        "##[error]Process completed with exit code 1.",
    ]
    read()
    assert gh.calls.count("actions/jobs/900/logs") == 1


def test_a_job_that_did_not_fail_has_no_log_excerpt(gh: FakeGitHub, tmp_path: Path) -> None:
    gh.answers["actions/jobs/900"] = _job("Tests")

    with pytest.raises(ValueError, match="failed job"):
        github_ci.job_log(str(tmp_path), "github.com", REPOSITORY, 900)
    assert gh.calls == ["actions/jobs/900"]


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("Authorization: Bearer abcdef0123456789abcdef", "abcdef0123456789abcdef"),
        ("token ghp_" + "a1" * 18, "ghp_" + "a1" * 18),
        ("DB_PASSWORD_PROD=hunter2hunter2", "hunter2hunter2"),
        ("> Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
        ("Authorization: token 0123456789abcdef", "0123456789abcdef"),
        ("found npm_" + "a1" * 18, "a1a1"),
        ("using glpat-" + "a1" * 10, "a1a1"),
        ("key AKIA" + "ABCDEFGH23456789", "ABCDEFGH23456789"),
        ("curl -u deploy:hunter2 https://example.com", "hunter2"),
        ('"client_secret_value": "s3cr3t-value"', "s3cr3t-value"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "MIIabc"),
    ],
)
def test_a_log_excerpt_hides_credentials(text: str, secret: str) -> None:
    shown = "\n".join(github_ci.log_excerpt(f"before\n{text}\nafter"))

    assert secret not in shown
    assert "before" in shown and "after" in shown


def test_a_log_excerpt_keeps_test_names() -> None:
    name = "tests/test_token.py::test_refresh FAILED"

    assert github_ci.log_excerpt(name) == [name]


async def test_runner_and_host_answer_the_same_reads(
    gh: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh.answers["actions/runs?"] = {"workflow_runs": [_run(1, conclusion="failure")]}
    gh.answers["actions/runs/1/jobs"] = {"jobs": [_job("Tests", conclusion="failure")]}
    gh.answers["pulls?"] = []
    gh.answers["actions/jobs/900"] = _job("Tests", conclusion="failure")
    gh.answers["actions/jobs/900/logs"] = "2026-12-01T10:00:20.1Z ##[error]boom"
    monkeypatch.setattr(github_ci.time, "time", lambda now=time.time(): now)
    repository = {"host": "github.com", "repository": REPOSITORY}
    tracked = {"server_tracked": True, "default_pr_url": PR_URL}
    reads: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = [
        ("github_ci", "", {}, tracked),
        ("github_ci_repository", "/repository", repository, repository),
        ("github_ci_job_log", "/jobs/900/log", {**repository, "job_id": 900}, repository),
    ]
    app = create_runner_app(
        runner_workspace=tmp_path,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        for op, path, op_params, query in reads:
            answered = await client.get(
                f"/v1/sessions/session/resources/github/ci{path}", params=query
            )
            with pr_resource.server_tracking(True, PR_URL):
                served = HostProcess._dispatch_fs_op(
                    WorkspaceReader(tmp_path), op, "session", op_params
                )
            assert answered.status_code == 200, answered.text
            assert "error" not in served
            assert answered.json() == served


def test_a_huge_log_is_cut_before_it_is_searched() -> None:
    started = time.monotonic()
    log = "\n".join(["token" * 200_000] * 3 + [f"line {number}" for number in range(400)])

    assert github_ci.log_excerpt(log)[-1] == "line 399"
    assert max(map(len, github_ci.log_excerpt("token" * 200_000))) <= 500
    assert time.monotonic() - started < 5
