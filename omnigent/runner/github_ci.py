"""GitHub Actions runs, jobs and failed-step logs, read-only, through the host's ``gh``.

Three reads serve the CI views: a session's pull request or branch, everything a repository
runs right now, and the end of a failed job's log. Every call is a GET. A failed read raises
:class:`CiReadError` with a reason the views can show; which checks are required and what a
run's overall state is are the server's to decide (:mod:`omnigent.server.ci_status`).
"""

from __future__ import annotations

import contextvars
import json
import re
import socket
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Any, TypeVar

import psutil
from cachetools import LRUCache, TTLCache

from omnigent.runner import github_rate_limit, github_resource
from omnigent.runner.session_prs import PullRequestRef
from omnigent.server.mcp_feedback_scrub import redact_credentials

SESSION_CI_OBJECT = "session.github.ci"
REPOSITORY_CI_OBJECT = "github.ci.repository"
JOB_LOG_OBJECT = "github.ci.job_log"

#: How far back a finished run still counts as recent in the repository view.
RECENT_SECONDS = 2 * 3600
#: Lines of the failed step an excerpt shows.
LOG_EXCERPT_LINES = 30
_LOG_LINE_MAX_CHARS = 500
#: What redaction looks at: enough to see a private key begin above the shown lines.
_LOG_CONTEXT_LINES = 200
_LOG_CONTEXT_CHARS = 4000
#: Commits of one branch a session's view goes back.
_MAX_COMMITS = 6
#: Runs whose jobs one read fetches; the rest keep their run-level result.
_MAX_JOB_READS = 12
#: Pull request heads one read looks up on their own; the next read takes the rest.
_MAX_HEAD_READS = 8
#: GitHub drops a job no runner took within a day; a run queued longer never starts.
_QUEUE_LIMIT_SECONDS = 24 * 3600
_READ_DEADLINE_SECONDS = 18.0
#: Opening a pull request starts its first runs within this time.
_OPENING_SECONDS = 120
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.+$)[A-Za-z0-9_.-]+")
_DEFAULT_BRANCHES = frozenset({"main", "master"})

_Item = TypeVar("_Item")
_Result = TypeVar("_Result")


class CiReadError(Exception):
    """GitHub didn't answer a CI read.

    :ivar reason: ``rate_limited``, ``auth_required``, ``not_found`` or ``github_unreachable``.
    :ivar retry_at: Epoch seconds when GitHub takes reads again, if it said so.
    """

    def __init__(self, reason: str, *, retry_at: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_at = retry_at


@dataclass(frozen=True)
class Repository:
    """A GitHub repository and the checkout ``gh`` runs in."""

    root: str
    host: str
    name: str

    def get(self, endpoint: str, *, text: bool = False) -> Any:
        """GET ``repos/<name>/<endpoint>`` as the account chosen for this repository."""
        argv = ["api", "--hostname", self.host, f"repos/{self.name}/{endpoint}"]
        with github_resource.gh_target_host_scope(self.host):
            code, out, err = github_resource._gh(argv, cwd=self.root, token=self._token())
        if code != 0:
            raise _read_error(code, out, err)
        if text:
            return out
        try:
            return json.loads(out)
        except ValueError as exc:
            raise CiReadError("github_unreachable") from exc

    def _token(self) -> str | None:
        if github_resource._in_sandbox():
            return None
        login = github_resource._config.github_account_preference(f"{self.host}/{self.name}")
        return github_resource._gh_auth_token(self.root, login, self.host) if login else None


def _read_error(code: int | None, out: str, err: str) -> CiReadError:
    if (limit := github_rate_limit.classify(code, out, err)) is not None:
        wait = limit.retry_after_s
        return CiReadError("rate_limited", retry_at=time.time() + wait if wait else None)
    if code == 4 or "HTTP 401" in err or "gh auth login" in err:
        return CiReadError("auth_required")
    if "HTTP 404" in err or "HTTP 403" in err or "HTTP 410" in err:
        return CiReadError("not_found")
    return CiReadError("github_unreachable")


def _repository(root: str, host: str, name: str) -> Repository:
    if not _REPOSITORY.fullmatch(name):
        raise ValueError("Invalid repository")
    if not github_resource._known_github_host(host):
        raise ValueError(github_resource.unknown_github_host_message(host))
    return Repository(root, host, name)


# Finished runs and jobs never change, so their reads are kept; the rest go stale quickly.
_jobs_kept: LRUCache[tuple[Any, ...], list[dict[str, Any]]] = LRUCache(maxsize=512)
# By commit: the listed runs it was read for, and all of its runs. Expires, as runs can be redone.
_heads_kept: TTLCache[tuple[Any, ...], tuple[frozenset[Any], list[dict[str, Any]]]] = TTLCache(
    maxsize=256, ttl=300.0
)
_logs_kept: LRUCache[tuple[Any, ...], dict[str, Any]] = LRUCache(maxsize=32)
_minute_kept: TTLCache[tuple[Any, ...], Any] = TTLCache(maxsize=256, ttl=60.0)
_kept_lock = threading.Lock()


def forget_reads() -> None:
    """Drop every kept read."""
    with _kept_lock:
        for cache in (_jobs_kept, _heads_kept, _logs_kept, _minute_kept):
            cache.clear()


def _kept(
    cache: Any, key: tuple[Any, ...], read: Callable[[], _Result], *, fresh: bool = False
) -> _Result:
    with _kept_lock:
        if key in cache and not fresh:
            return cache[key]
    value = read()
    with _kept_lock:
        cache[key] = value
    return value


def _epoch(value: object) -> float | None:
    if not isinstance(value, str) or value.startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _entries(answer: object, key: str) -> list[dict[str, Any]]:
    listed = answer.get(key) if isinstance(answer, dict) else answer
    return [item for item in listed if isinstance(item, dict)] if isinstance(listed, list) else []


def _shape_run(run: dict[str, Any]) -> dict[str, Any]:
    completed = run.get("status") == "completed"
    path = (_text(run.get("path")) or "").partition("@")[0]
    return {
        "id": run.get("id"),
        "name": _text(run.get("name")) or path.rpartition("/")[2] or "workflow",
        "file": path.rpartition("/")[2] or None,
        "number": run.get("run_number"),
        "attempt": run.get("run_attempt") or 1,
        "event": _text(run.get("event")),
        "status": _text(run.get("status")) or "queued",
        "conclusion": _text(run.get("conclusion")),
        "url": _text(run.get("html_url")),
        "sha": _text(run.get("head_sha")),
        "branch": _text(run.get("head_branch")),
        "title": _text(run.get("display_title")),
        # A re-run resets the start, never this, so it says which run came first.
        "created_at": _epoch(run.get("created_at")),
        "started_at": _epoch(run.get("run_started_at")) or _epoch(run.get("created_at")),
        "completed_at": _epoch(run.get("updated_at")) if completed else None,
        "jobs": None,
    }


def _shape_job(job: dict[str, Any]) -> dict[str, Any]:
    status = _text(job.get("status")) or "queued"
    started = status in ("in_progress", "completed")
    failed_step = next(
        (step for step in _entries(job, "steps") if step.get("conclusion") == "failure"), None
    )
    return {
        "id": job.get("id"),
        "name": _text(job.get("name")) or "job",
        "status": status,
        "conclusion": _text(job.get("conclusion")),
        "runner": _text(job.get("runner_name")),
        "queued_at": _epoch(job.get("created_at")),
        # GitHub fills in a start time for jobs that still wait for a runner.
        "started_at": _epoch(job.get("started_at")) if started else None,
        "completed_at": _epoch(job.get("completed_at")),
        "url": _text(job.get("html_url")),
        "failed_step": _text(failed_step.get("name")) if failed_step else None,
    }


def _skipped(run: dict[str, Any]) -> bool:
    return run["conclusion"] == "skipped"


def _active(run: dict[str, Any]) -> bool:
    return run["status"] != "completed"


def _abandoned(run: dict[str, Any]) -> bool:
    waiting = run["status"] not in ("completed", "in_progress")
    return waiting and (run["started_at"] or 0) < time.time() - _QUEUE_LIMIT_SECONDS


def _newest_first(runs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(runs, key=lambda run: (run["created_at"] or 0, run["id"] or 0), reverse=True)


def _latest_per_workflow(runs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest run of each workflow, trigger and commit, newest first.

    A label change starts the same workflow again on the same commit.
    """
    latest: dict[tuple[Any, ...], dict[str, Any]] = {}
    for run in _newest_first(runs):
        latest.setdefault(
            (run["sha"], run["branch"], run["file"] or run["name"], run["event"]), run
        )
    return list(latest.values())


def _add_typical_durations(runs: Sequence[dict[str, Any]]) -> None:
    """Note how long each unfinished run's workflow usually takes, from the listed runs."""
    durations: dict[str, list[float]] = {}
    for run in runs:
        if run["conclusion"] == "success" and run["started_at"] and run["completed_at"]:
            taken = run["completed_at"] - run["started_at"]
            durations.setdefault(run["file"] or run["name"], []).append(taken)
    for run in runs:
        known = durations.get(run["file"] or run["name"])
        run["typical_seconds"] = round(median(known)) if known and _active(run) else None


def _jobs_key(repository: Repository, run: dict[str, Any]) -> tuple[Any, ...]:
    return (repository.host, repository.name, run["id"], run["attempt"])


def _read_jobs(repository: Repository, run: dict[str, Any]) -> list[dict[str, Any]]:
    def read() -> list[dict[str, Any]]:
        answer = repository.get(f"actions/runs/{int(run['id'])}/jobs?per_page=100")
        return [_shape_job(job) for job in _entries(answer, "jobs")]

    if _active(run):
        return read()
    return _kept(_jobs_kept, _jobs_key(repository, run), read)


def _side_by_side(
    read: Callable[[_Item], _Result], items: Sequence[_Item]
) -> list[_Result | None]:
    """*read* of each item, a few at a time; ``None`` for one GitHub didn't answer.

    :raises CiReadError: When GitHub limits the reads, so the caller pauses them.
    """
    results: list[_Result | None] = []
    if not items:
        return results
    with ThreadPoolExecutor(max_workers=min(4, len(items))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, read, item) for item in items]
        for future in futures:
            try:
                results.append(future.result())
            except CiReadError as exc:
                if exc.reason == "rate_limited":
                    raise
                results.append(None)
    return results


def _add_jobs(repository: Repository, runs: Sequence[dict[str, Any]]) -> None:
    """Fill in each run's jobs, side by side; a run whose jobs can't be read keeps ``None``.

    :raises CiReadError: When GitHub limits the reads, so the caller pauses them.
    """
    chosen = []
    for run in runs:
        with _kept_lock:
            run["jobs"] = _jobs_kept.get(_jobs_key(repository, run))
        if run["jobs"] is None and len(chosen) < _MAX_JOB_READS:
            chosen.append(run)
    for run, jobs in zip(
        chosen, _side_by_side(lambda run: _read_jobs(repository, run), chosen), strict=True
    ):
        run["jobs"] = jobs


def _pull_request(repository: Repository, number: int, *, fresh: bool = False) -> dict[str, Any]:
    def read() -> dict[str, Any]:
        answer = repository.get(f"pulls/{number}")
        head = answer.get("head") if isinstance(answer, dict) else None
        if not isinstance(head, dict) or not _text(head.get("ref")):
            raise CiReadError("not_found")
        merged = answer.get("merged_at") is not None
        state = "MERGED" if merged else "OPEN" if answer.get("state") == "open" else "CLOSED"
        source = head.get("repo")
        return {
            "number": number,
            "title": _text(answer.get("title")),
            "url": _text(answer.get("html_url")),
            "state": state,
            "created_at": _epoch(answer.get("created_at")),
            "branch": head["ref"],
            "head_sha": _text(head.get("sha")),
            "head_repository": source.get("full_name") if isinstance(source, dict) else None,
        }

    key = ("pull", repository.host, repository.name, number)
    return _kept(_minute_kept, key, read, fresh=fresh)


def _opened_sha(runs: Sequence[dict[str, Any]], created_at: float | None) -> str | None:
    """The commit a pull request was opened with: the first one it started a run for."""
    started = [
        run
        for run in runs
        if (run["event"] or "").startswith("pull_request")
        and created_at is not None
        and created_at <= (run["created_at"] or 0) <= created_at + _OPENING_SECONDS
    ]
    return min(started, key=lambda run: run["created_at"])["sha"] if started else None


def _checkout_branch(root: str) -> tuple[str, str, str] | None:
    """The checkout's GitHub host, repository and feature branch, or ``None``."""
    code, out, _ = github_resource._git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
    branch = out.strip()
    # Every session on the default branch would show the same runs, none of them its own.
    if code != 0 or not branch or branch == "HEAD" or branch in _DEFAULT_BRANCHES:
        return None
    remote = github_resource._commit_lookup_remote(root)
    name = github_resource._remote_nwo(root, remote)
    code, url, _ = github_resource._git(["remote", "get-url", remote], cwd=root)
    match = re.search(r"(?:@|://(?:[^@/]*@)?)([^/:@]+)[:/]", url.strip()) if code == 0 else None
    if name is None or match is None:
        return None
    host = match[1].lower()
    return (host, name, branch) if github_resource._known_github_host(host) else None


def session_ci(root: str, reference: PullRequestRef | None) -> dict[str, Any]:
    """The runs of *reference*'s branch, or of the checkout's branch, newest commit first.

    :param root: The session's workspace.
    :param reference: The session's pull request, or ``None`` when it has none.
    :returns: ``pr`` (or ``None``), ``branch`` and ``commits``, each with its ``runs``. The
        runs carry their jobs, once read. ``head_sha`` is the pull
        request's newest commit, which may have no runs yet.
    :raises CiReadError: When GitHub doesn't answer.
    """
    payload: dict[str, Any] = {
        "object": SESSION_CI_OBJECT,
        "host": None,
        "repository": None,
        "branch": None,
        "head_sha": None,
        "pr": None,
        "commits": [],
    }
    with github_resource._gh_deadline_scope(time.monotonic() + _READ_DEADLINE_SECONDS):
        pr = None
        if reference is None:
            checkout = _checkout_branch(root)
            if checkout is None:
                return payload
            host, name, branch = checkout
            repository, source = _repository(root, host, name), name
        elif reference.provider != "github":
            return payload
        else:
            repository = _repository(root, reference.host, reference.repository)
            pr = _pull_request(repository, reference.number)
            branch, source = pr["branch"], pr["head_repository"]
        query = urllib.parse.urlencode({"branch": branch, "per_page": 100})
        listed = _entries(repository.get(f"actions/runs?{query}"), "workflow_runs")
        # A fork may use the same branch name.
        own = [
            _shape_run(run)
            for run in listed
            if source is None or (run.get("head_repository") or {}).get("full_name") == source
        ]
        _add_typical_durations(own)
        commits: dict[str, list[dict[str, Any]]] = {}
        for run in _latest_per_workflow(run for run in own if not _skipped(run)):
            if run["sha"]:
                commits.setdefault(run["sha"], []).append(run)
        if pr is not None:
            if next(iter(commits), None) != pr["head_sha"]:
                # Kept from before the last push, or the newest commit has no runs yet.
                pr = _pull_request(repository, pr["number"], fresh=True)
            payload["pr"] = {
                **{key: pr[key] for key in ("number", "title", "url", "state")},
                # Older runs may be missing from a full page.
                "opened_sha": _opened_sha(own, pr["created_at"]) if len(listed) < 100 else None,
            }
            payload["head_sha"] = pr["head_sha"]
            if pr["head_sha"] in commits:
                commits = {pr["head_sha"]: commits[pr["head_sha"]], **commits}
        shown = list(commits.items())[:_MAX_COMMITS]
        _add_jobs(repository, [run for _, runs in shown for run in runs])
    return {
        **payload,
        "host": repository.host,
        "repository": repository.name,
        "branch": branch,
        "commits": [{"sha": sha, "runs": runs} for sha, runs in shown],
    }


def _recent_pull_requests(repository: Repository, *, fresh: bool = False) -> list[dict[str, Any]]:
    """The repository's last updated pull requests; a merged one's runs still belong to it."""

    def read() -> list[dict[str, Any]]:
        answer = repository.get("pulls?state=all&sort=updated&direction=desc&per_page=100")
        return [
            {
                "number": pr.get("number"),
                "title": _text(pr.get("title")),
                "url": _text(pr.get("html_url")),
                "open": pr.get("state") == "open",
                "branch": (pr.get("head") or {}).get("ref"),
                "head_sha": (pr.get("head") or {}).get("sha"),
                "head_repository": ((pr.get("head") or {}).get("repo") or {}).get("full_name"),
            }
            for pr in _entries(answer, "")
        ]

    return _kept(_minute_kept, ("pulls", repository.host, repository.name), read, fresh=fresh)


def _head_runs(
    latest: Sequence[dict[str, Any]],
    listed: dict[Any, dict[str, Any]],
    pull_requests: Sequence[dict[str, Any]],
) -> dict[int, tuple[list[dict[str, Any]], dict[str, Any]]]:
    """Give each run its pull request's number, and find each open one's newest commit's runs.

    :returns: By pull request, its head's runs (none started yet: empty) and its newest run.
    """
    # A branch can have had several: its open one counts, else the last updated.
    by_branch: dict[tuple[Any, Any], int] = {}
    for pr in sorted(pull_requests, key=lambda pr: not pr["open"]):
        by_branch.setdefault((pr["head_repository"], pr["branch"]), pr["number"])
    open_heads = {pr["number"]: pr["head_sha"] for pr in pull_requests if pr["open"]}
    heads: dict[int, tuple[list[dict[str, Any]], dict[str, Any]]] = {}
    for run in latest:
        source = (listed[run["id"]].get("head_repository") or {}).get("full_name")
        number = run["pr_number"] = by_branch.get((source, run["branch"]))
        if number in open_heads:
            head, _ = heads.setdefault(number, ([], run))
            if run["sha"] == open_heads[number]:
                head.append(run)
    return heads


def _complete_heads(
    repository: Repository, heads: Sequence[list[dict[str, Any]]]
) -> list[list[dict[str, Any]]]:
    """Each head's runs with those off the repository's page; a head not read yet is left out."""

    def kept(head: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        with _kept_lock:
            ids, runs = _heads_kept.get(_head_key(repository, head), (None, None))
        # A run that started, ended or was redone since changes which ones are listed.
        return runs if ids == frozenset(run["id"] for run in head) else None

    def read(head: list[dict[str, Any]]) -> None:
        query = urllib.parse.urlencode({"head_sha": head[0]["sha"], "per_page": 100})
        answer = repository.get(f"actions/runs?{query}")
        runs = [_shape_run(run) for run in _entries(answer, "workflow_runs")]
        with _kept_lock:
            ids = frozenset(run["id"] for run in head)
            _heads_kept[_head_key(repository, head)] = (ids, runs)

    _side_by_side(read, [head for head in heads if kept(head) is None][:_MAX_HEAD_READS])
    complete = []
    for head in heads:
        runs = kept(head)
        if runs is None:
            continue
        ids = {run["id"] for run in head}
        others = [
            {**run, "pr_number": head[0]["pr_number"]}
            for run in runs
            if run["id"] not in ids
            and run["branch"] == head[0]["branch"]
            and not (_active(run) or _skipped(run))
        ]
        complete.append(_latest_per_workflow([*head, *others]))
    return complete


def _head_key(repository: Repository, head: Sequence[dict[str, Any]]) -> tuple[Any, ...]:
    return repository.host, repository.name, head[0]["branch"], head[0]["sha"]


def _older_unfinished(repository: Repository) -> list[dict[str, Any]]:
    """Runs that still wait or run although newer ones fill the first page."""

    def read() -> list[dict[str, Any]]:
        return [
            run
            for status in ("queued", "in_progress")
            for run in _entries(
                repository.get(f"actions/runs?status={status}&per_page=50"), "workflow_runs"
            )
        ]

    return _kept(_minute_kept, ("unfinished", repository.host, repository.name), read)


def _runners(repository: Repository) -> list[dict[str, Any]] | None:
    """The repository's self-hosted runners, or ``None`` when the account may not list them."""

    def read() -> list[dict[str, Any]] | None:
        try:
            answer = repository.get("actions/runners?per_page=100")
        except CiReadError as exc:
            if exc.reason in ("rate_limited", "github_unreachable"):
                raise
            return None
        return [
            {
                "name": _text(runner.get("name")) or "runner",
                "online": runner.get("status") == "online",
                "busy": runner.get("busy") is True,
            }
            for runner in _entries(answer, "runners")
        ]

    return _kept(_minute_kept, ("runners", repository.host, repository.name), read)


def _runs_actions_here() -> bool:
    """Whether a GitHub Actions runner process lives on this machine."""

    def scan() -> bool:
        return any(
            (process.info.get("name") or "").startswith("Runner.Listener")
            for process in psutil.process_iter(["name"])
        )

    return _kept(_minute_kept, ("runner-process",), scan)


def _host_load() -> dict[str, Any] | None:
    """This machine's load when it runs the Actions runners; another machine's isn't known."""
    try:
        if not _runs_actions_here():
            return None
        return {
            "hostname": socket.gethostname(),
            "cpu_percent": round(psutil.cpu_percent(interval=0.1)),
            "memory_percent": round(psutil.virtual_memory().percent),
            "measured_at": time.time(),
        }
    except (psutil.Error, OSError):
        return None


def repository_ci(root: str, host: str, name: str) -> dict[str, Any]:
    """Everything the repository runs now, and what finished in the last two hours.

    :returns: ``runs`` (each with its pull request's number, or ``None``), the ``head_runs``
        of each open pull request's newest commit whatever their age, the recent
        ``pull_requests``, the ``runners`` and the ``host_load``, when they can be read.
    :raises CiReadError: When GitHub doesn't answer.
    """
    repository = _repository(root, host, name)
    with github_resource._gh_deadline_scope(time.monotonic() + _READ_DEADLINE_SECONDS):
        page = _entries(repository.get("actions/runs?per_page=100"), "workflow_runs")
        older = _older_unfinished(repository) if len(page) == 100 else []
        listed = {run.get("id"): run for run in [*older, *page]}
        raw = {run_id: _shape_run(run) for run_id, run in listed.items()}
        _add_typical_durations(list(raw.values()))
        since = time.time() - RECENT_SECONDS
        latest = _latest_per_workflow(
            run for run in raw.values() if not _skipped(run) and not _abandoned(run)
        )
        runs = [run for run in latest if _active(run) or (run["completed_at"] or 0) >= since]
        pull_requests = _recent_pull_requests(repository)
        heads = _head_runs(latest, listed, pull_requests)
        if any(head and head[0] is not newest for head, newest in heads.values()):
            # Kept from before the last push, or the branch went back to an older commit.
            pull_requests = _recent_pull_requests(repository, fresh=True)
            heads = _head_runs(latest, listed, pull_requests)
        known = [head for head, _ in heads.values() if head]
        if len(page) == 100:
            # A partly listed commit could look green although its failed run is off the page.
            known = _complete_heads(repository, known)
        head_runs = [run for head in known for run in head]
        # Unfinished runs first: their jobs name the busy runners and the queue.
        _add_jobs(
            repository,
            [run for run in runs if _active(run)]
            + sorted(
                [run for run in head_runs if not _active(run)]
                + [run for run in runs if not _active(run)],
                key=lambda run: run["conclusion"] == "success",
            ),
        )
        runners = _runners(repository)
    return {
        "object": REPOSITORY_CI_OBJECT,
        "repository": repository.name,
        "runs": runs,
        "head_runs": head_runs,
        "pull_requests": [
            {key: pr[key] for key in ("number", "title", "url", "branch")} for pr in pull_requests
        ],
        "runners": runners,
        "host_load": _host_load(),
    }


_LOG_STAMP = re.compile(r"^\ufeff?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_LOG_COMMAND = re.compile(r"^##\[(?:group|endgroup|command|debug)\]|^\[command\]")
# Names the shared redactor misses because the secret word isn't their last one.
_SECRET_NAME = re.compile(
    r"(?i)(?<![\w.-])([\w.-]*(?:secret|token|passw(?:or)?d|credential|(?:api|access|private)_?key)"
    r"[\w.-]*[\"']?\s*(?:=|:(?!:))\s*)(?!\[REDACTED\])(\"[^\"\n]*\"|'[^'\n]*'|\S+)"
)
_USER_PASSWORD = re.compile(r"(?<!\S)((?:-u|--user)(?:[ =][\"']?|[\"']?)[^\s:\"']+:)[^\s\"']+")


def redact_log_excerpt(text: str) -> str:
    """*text* without private keys and credential-shaped values."""
    text = _USER_PASSWORD.sub(r"\1[REDACTED]", redact_credentials(text))
    return _SECRET_NAME.sub(r"\1[REDACTED]", text)


def log_excerpt(
    log: str, *, started_at: float | None = None, completed_at: float | None = None
) -> list[str]:
    """The last lines the failed step wrote, redacted.

    A job log doesn't name its steps, so the step's times find its lines; the last error
    in that window ends it, since the next step may start in the same second.
    """
    window: list[str] = []
    last_error = None
    stamp: float | None = None
    for raw in log.splitlines():
        if (match := _LOG_STAMP.match(raw)) is not None:
            stamp = _epoch(f"{match[1]}Z")
            raw = raw[match.end() :]
        if stamp is not None and (
            (started_at is not None and stamp < started_at)
            or (completed_at is not None and stamp > completed_at + 1)
        ):
            continue
        line = _ANSI.sub("", raw).rstrip()
        window.append(_LOG_COMMAND.sub("", line))
        if line.startswith("##[error]"):
            last_error = len(window)
    tail = [line[:_LOG_CONTEXT_CHARS] for line in window[:last_error][-_LOG_CONTEXT_LINES:]]
    lines = redact_log_excerpt("\n".join(tail)).split("\n") if tail else []
    return [line[:_LOG_LINE_MAX_CHARS] for line in lines[-LOG_EXCERPT_LINES:]]


def job_log(root: str, host: str, name: str, job_id: int) -> dict[str, Any]:
    """The end of a failed job's log, redacted.

    :raises ValueError: The job didn't fail, so there is no failed step to show.
    :raises CiReadError: When GitHub doesn't answer or no longer keeps the log.
    """
    repository = _repository(root, host, name)

    def read() -> dict[str, Any]:
        with github_resource._gh_deadline_scope(time.monotonic() + _READ_DEADLINE_SECONDS):
            job = repository.get(f"actions/jobs/{int(job_id)}")
            if not isinstance(job, dict) or job.get("conclusion") not in ("failure", "timed_out"):
                raise ValueError("Only a failed job has a log excerpt")
            log = repository.get(f"actions/jobs/{int(job_id)}/logs", text=True)
        step = next(
            (step for step in _entries(job, "steps") if step.get("conclusion") == "failure"), {}
        )
        return {
            "object": JOB_LOG_OBJECT,
            "job_id": int(job_id),
            "step": _text(step.get("name")),
            "url": _text(job.get("html_url")),
            "lines": log_excerpt(
                log,
                started_at=_epoch(step.get("started_at")),
                completed_at=_epoch(step.get("completed_at")),
            ),
        }

    return _kept(_logs_kept, (host, name, int(job_id)), read)


def answer(read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """*read*'s payload with the time it began, or why GitHub didn't answer."""
    started = time.time()
    try:
        return {**read(), "fetched_at": started}
    except CiReadError as exc:
        return {"error": {"reason": exc.reason, "retry_at": exc.retry_at}}
