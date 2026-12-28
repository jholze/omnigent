"""What a session's and a repository's CI runs mean: required checks, state and freshness.

The runner or host reads GitHub (:mod:`omnigent.runner.github_ci`). Here each job is marked
required or not, each commit gets one overall state, and the last good answer is kept so a
view can say how old it is while GitHub or the host doesn't answer. Nothing polls: reads
happen only when a client asks, with the ``ci_status`` feature on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from weakref import WeakValueDictionary

from cachetools import LRUCache
from fastapi import HTTPException

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.feature_flags import Feature, FeatureFlags, deployment_gate_enabled
from omnigent.stores.session_pull_request_store import SessionPullRequests, StoredPullRequest

_logger = logging.getLogger(__name__)

#: JSON list of the check names that block a merge, e.g. ``["Lint", "Pytest (SQLite)"]``.
REQUIRED_CHECKS_ENV = "OMNIGENT_CI_REQUIRED_CHECKS"
#: Clients asking within this window share one read.
FRESH_S = 8.0
#: An answer older than this is shown as stale.
STALE_S = 60.0
_UNREACHABLE_RETRY_S = 15.0
_UNREACHABLE_RETRY_MAX_S = 60.0
_RATE_LIMIT_RETRY_S = 60.0
_RATE_LIMIT_RETRY_MAX_S = 900.0
#: Repositories one overview covers, and sessions tried to read each through.
MAX_REPOSITORIES = 3
MAX_READERS = 3
#: The caller's most recent sessions an overview looks for pull requests in.
MAX_SESSIONS = 100

#: A session whose runner, host or workspace is gone; another one may still answer.
UNREADABLE_CODES = frozenset(
    {
        ErrorCode.RUNNER_UNAVAILABLE,
        ErrorCode.CONFLICT,
        ErrorCode.NOT_FOUND,
        ErrorCode.SESSION_AGENT_MISSING,
    }
)

# Job names that say a failure doesn't block, for repositories without a configured list.
_NON_BLOCKING_NAME = re.compile(r"\b(?:non-?blocking|warn-?only|allowed to fail)\b", re.I)
_PASSED = frozenset({"success", "neutral"})
_RELATIONSHIP_RANK = {"created": 3, "attached": 2, "worked_on": 1, "inferred": 0}

Annotated = dict[str, Any]


def enabled(app_state: Any) -> bool:
    """Whether the ``ci_status`` feature is on for this request; a failing gate is off."""
    flags = getattr(app_state, "feature_flags", None) or FeatureFlags()
    return deployment_gate_enabled(lambda: flags.enabled(Feature.CI_STATUS), "ci_status")


def require_enabled(app_state: Any) -> None:
    """Refuse a CI request while the feature is off, before any read.

    :raises HTTPException: 404, as for a route that doesn't exist.
    """
    if not enabled(app_state):
        raise HTTPException(status_code=404, detail="CI status is not enabled on this server")


def required_checks() -> tuple[str, ...]:
    """The configured required check names, or ``()`` when none are configured."""
    raw = os.environ.get(REQUIRED_CHECKS_ENV, "").strip()
    if not raw:
        return ()
    try:
        names = json.loads(raw)
    except ValueError:
        names = None
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        _logger.warning("%s is not a JSON list of check names; ignoring it", REQUIRED_CHECKS_ENV)
        return ()
    return tuple(name for name in names if name)


def _is_required(name: str, configured: Sequence[str]) -> bool:
    return name in configured if configured else _NON_BLOCKING_NAME.search(name) is None


def check_state(status: object, conclusion: object) -> str:
    """One of ``queued``, ``running``, ``passed``, ``failed``, ``skipped`` or ``cancelled``."""
    if status != "completed":
        return "running" if status == "in_progress" else "queued"
    if conclusion in _PASSED:
        return "passed"
    if conclusion == "skipped":
        return "skipped"
    if conclusion in ("cancelled", "stale"):
        return "cancelled"
    # It waits for a person, so nothing has failed yet.
    return "queued" if conclusion == "action_required" else "failed"


def _overall(checks: Sequence[Annotated], missing: Sequence[str]) -> str:
    def has(state: str, *, required: bool | None = None) -> bool:
        return any(
            check["state"] == state and required in (None, check["required"]) for check in checks
        )

    if has("failed", required=True):
        return "failed"
    if has("running"):
        return "running"
    if has("queued"):
        return "queued"
    if missing:
        return "missing_required"
    if has("cancelled", required=True):
        return "cancelled"
    if has("failed"):
        return "failed_non_blocking"
    return "passed"


def _run_checks(run: Mapping[str, Any], configured: Sequence[str]) -> list[Annotated]:
    """The run's jobs, or the run itself as one check while its jobs aren't known."""
    jobs = run.get("jobs")
    # Its unread jobs may include a required one, so a failure can't pass for harmless.
    unread_failure = (
        jobs is None and check_state(run.get("status"), run.get("conclusion")) == "failed"
    )
    if not jobs:
        jobs = [
            {
                **{
                    key: run.get(key)
                    for key in (
                        "name",
                        "status",
                        "conclusion",
                        "started_at",
                        "completed_at",
                        "url",
                    )
                },
                "id": None,
                "runner": None,
                "queued_at": None,
                "failed_step": None,
            }
        ]
    return [
        {
            **{key: value for key, value in job.items() if key not in ("status", "conclusion")},
            "workflow": run.get("name"),
            "state": check_state(job.get("status"), job.get("conclusion")),
            "required": unread_failure or _is_required(str(job.get("name")), configured),
        }
        for job in jobs
    ]


def summarize_runs(
    runs: Sequence[Mapping[str, Any]],
    configured: Sequence[str] | None = None,
    *,
    complete: bool = True,
) -> Annotated:
    """One commit's runs with their checks, counts and overall state.

    :param runs: Runs as :mod:`omnigent.runner.github_ci` shapes them.
    :param configured: Required check names; read from the environment by default.
    :param complete: Whether *runs* are all of the commit's, so an absent check is missing.
    """
    configured = required_checks() if configured is None else configured
    shown: list[Annotated] = []
    checks: list[Annotated] = []
    for run in runs:
        own = _run_checks(run, configured)
        checks += own
        shown.append(
            {
                **{key: value for key, value in run.items() if key not in ("jobs", "sha")},
                "state": _overall(own, ()),
                # Whether ``checks`` are the run's jobs rather than the run itself.
                "jobs_known": bool(run.get("jobs")),
                "checks": own,
            }
        )
    names = {check["name"] for check in checks}
    # A run whose jobs aren't read yet may well have the check.
    complete = complete and all(run.get("jobs") is not None for run in runs)
    missing = [name for name in configured if name not in names] if complete else []
    state = _overall(checks, missing)
    active = state in ("running", "queued") or any(
        check["state"] in ("running", "queued") for check in checks
    )
    # Workflows on one commit overlap, so the slowest one says how much is left.
    typical = [
        run["started_at"] + run["typical_seconds"]
        for run in runs
        if run.get("typical_seconds")
        and run.get("started_at")
        and run.get("status") != "completed"
    ]
    required = [check for check in checks if check["required"] and check["state"] != "skipped"]
    return {
        "state": state,
        "active": active,
        "counts": {
            name: sum(check["state"] == name for check in checks)
            for name in ("passed", "failed", "running", "queued", "cancelled", "skipped")
        },
        "required": {
            "passed": sum(check["state"] == "passed" for check in required),
            "total": len(required) + len(missing),
        },
        "missing_required": missing,
        "failing": [check["name"] for check in checks if check["state"] == "failed"],
        "started_at": min(
            (run["started_at"] for run in runs if run.get("started_at")), default=None
        ),
        "completed_at": None
        if active
        else max((run["completed_at"] for run in runs if run.get("completed_at")), default=None),
        "expected_at": max(typical, default=None),
        "runs": shown,
    }


def session_view(payload: Mapping[str, Any]) -> Annotated:
    """A session's CI as clients get it, from the runner's answer."""
    configured = required_checks()
    commits = [
        {"sha": commit["sha"], **summarize_runs(commit["runs"], configured)}
        for commit in payload.get("commits") or []
    ]
    newest = payload.get("head_sha") or (commits[0]["sha"] if commits else None)
    return {
        **{key: payload.get(key) for key in ("repository", "branch", "pr")},
        "commits": [
            # A newer push replaces what an older commit's checks said.
            {**commit, "superseded_by": newest if commit["sha"] != newest else None}
            for commit in commits
        ],
    }


def failed_job(payload: Mapping[str, Any] | None, job_id: int) -> bool:
    """Whether *payload* shows a failed job with this id."""
    return any(
        job.get("id") == job_id
        and check_state(job.get("status"), job.get("conclusion")) == "failed"
        for commit in (payload or {}).get("commits") or []
        for run in commit["runs"]
        for job in run.get("jobs") or []
    )


@dataclass(frozen=True)
class LinkedSession:
    """A session of the caller's that links a pull request."""

    session_id: str
    title: str | None
    relationship: str


def linked_sessions(
    sessions: Iterable[tuple[str, str | None]], stored: Mapping[str, SessionPullRequests]
) -> tuple[dict[str, LinkedSession], dict[tuple[str, str], list[str]]]:
    """Which session each pull request belongs to, and which sessions can read a repository.

    :param sessions: The caller's sessions as ``(id, title)``, most recent first.
    :param stored: Each session's linked pull requests.
    :returns: The session by lowercase PR URL (the one that created it first, then the most
        recent), and session ids by ``(host, repository)``, in order of the first use.
    """
    by_pr: dict[str, LinkedSession] = {}
    readers: dict[tuple[str, str], list[str]] = {}
    for session_id, title in sessions:
        links = stored.get(session_id)
        for entry in links.entries if links else ():
            if entry.provider != "github":
                continue
            _add_link(by_pr, entry, LinkedSession(session_id, title, entry.relationship))
            ids = readers.setdefault((entry.host, entry.repository), [])
            if session_id not in ids:
                ids.append(session_id)
    return by_pr, readers


def _add_link(
    by_pr: dict[str, LinkedSession], entry: StoredPullRequest, link: LinkedSession
) -> None:
    known = by_pr.get(entry.url.lower())
    if known is None or (
        _RELATIONSHIP_RANK[link.relationship] > _RELATIONSHIP_RANK[known.relationship]
    ):
        by_pr[entry.url.lower()] = link


def repository_view(
    payload: Mapping[str, Any], sessions: Mapping[str, LinkedSession]
) -> Annotated:
    """A repository's CI as the overview shows it, from the runner's answer.

    Runs of one pull request commit form one entry; a run without a pull request is its own.
    """
    configured = required_checks()
    pull_requests = {pr["number"]: pr for pr in payload.get("pull_requests") or []}
    groups: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for run in payload.get("runs") or []:
        number = run.get("pr_number")
        key = ("pr", number, run.get("sha")) if number else ("run", run.get("id"))
        groups.setdefault(key, []).append(run)
    entries: list[Annotated] = []
    heads = _head_runs(payload)
    newest: dict[Any, str | None] = {number: runs[0].get("sha") for number, runs in heads.items()}
    for key, runs in groups.items():
        pr = pull_requests.get(key[1]) if key[0] == "pr" else None
        link = sessions.get(str(pr["url"]).lower()) if pr else None
        sha = runs[0].get("sha")
        at_head = pr is not None and newest.get(key[1]) == sha and key[1] in heads
        if at_head:
            # The commit's older runs count too, though they left the recent list.
            shown = {run.get("id") for run in runs}
            runs = [*runs, *(run for run in heads[key[1]] if run.get("id") not in shown)]
        summary = summarize_runs(runs, configured, complete=at_head)
        entries.append(
            {
                "id": "-".join(str(part) for part in key),
                "pr": pr,
                "title": pr["title"] if pr else runs[0].get("name"),
                "branch": runs[0].get("branch"),
                "sha": sha,
                "session_id": link.session_id if link else None,
                "session_title": link.title if link else None,
                "superseded_by": newest.setdefault(key[1], sha) if pr else None,
                **summary,
                "group": _group(summary),
            }
        )
    for entry in entries:
        if entry["superseded_by"] == entry["sha"]:
            entry["superseded_by"] = None
    checks = [check for entry in entries for run in entry["runs"] for check in run["checks"]]
    runs_shown = [run for entry in entries for run in entry["runs"]]
    return {
        "repository": payload.get("repository"),
        "entries": entries,
        "active_runs": sum(run["status"] != "completed" for run in runs_shown),
        "busy_runners": len(
            {
                check["runner"]
                for check in checks
                if check["state"] == "running" and check["runner"]
            }
        ),
        "queued_jobs": sum(check["state"] == "queued" for check in checks),
        "pull_requests": _pull_request_states(payload, pull_requests, configured),
        "runners": payload.get("runners"),
        "host_load": payload.get("host_load"),
    }


def _head_runs(payload: Mapping[str, Any]) -> dict[int, list[Mapping[str, Any]]]:
    """The newest commit's runs of each open pull request."""
    heads: dict[int, list[Mapping[str, Any]]] = {}
    for run in payload.get("head_runs") or []:
        heads.setdefault(run["pr_number"], []).append(run)
    return heads


def _pull_request_states(
    payload: Mapping[str, Any],
    pull_requests: Mapping[int, Mapping[str, Any]],
    configured: Sequence[str],
) -> list[Annotated]:
    """Each open pull request's newest state, however long ago its checks finished."""
    states = []
    for number, runs in _head_runs(payload).items():
        if number in pull_requests:
            summary = summarize_runs(runs, configured)
            states.append(
                {
                    "url": pull_requests[number]["url"],
                    "sha": runs[0].get("sha"),
                    "state": summary["state"],
                }
            )
    return states


def overview_totals(repositories: Sequence[Annotated]) -> Annotated:
    """The sidebar's numbers across *repositories*, as fresh as the oldest answer.

    ``loaded`` is false until every repository answered once, so nobody reads an unknown
    count as zero.
    """
    ages = [repository["updated_at"] for repository in repositories]
    runners = [runner for repository in repositories for runner in repository["runners"] or []]
    return {
        "loaded": all(age is not None for age in ages),
        "updated_at": min(ages) if ages and None not in ages else None,
        "stale": any(repository["stale"] for repository in repositories),
        "error": next((item["error"] for item in repositories if item["error"]), None),
        "active_runs": sum(repository["active_runs"] for repository in repositories),
        "busy_runners": sum(repository["busy_runners"] for repository in repositories),
        "queued_jobs": sum(repository["queued_jobs"] for repository in repositories),
        "offline_runners": sum(not runner["online"] for runner in runners),
    }


def _group(summary: Mapping[str, Any]) -> str:
    if not summary["active"]:
        return "done"
    return "running" if summary["counts"]["running"] else "queued"


@dataclass
class _Kept:
    payload: dict[str, Any] | None = None
    fetched_at: float | None = None
    read_at: float = float("-inf")
    error: str | None = None
    retry_at: float | None = None
    failures: int = 0


@dataclass(frozen=True)
class _RateLimit:
    retry_at: float
    failures: int


class CiSnapshots:
    """The last good CI answers, read again at most every :data:`FRESH_S` seconds."""

    def __init__(self, *, now: Callable[[], float] = time.time) -> None:
        self._now = now
        self._kept: WorkspaceScopedCache[tuple[str, ...], _Kept] = WorkspaceScopedCache(
            lambda: LRUCache(maxsize=512)
        )
        # GitHub limits an account, so one refused read pauses every read of its host.
        self._limits: WorkspaceScopedCache[str, _RateLimit] = WorkspaceScopedCache(
            lambda: LRUCache(maxsize=512)
        )
        self._locks: WorkspaceScopedCache[tuple[str, ...], asyncio.Lock] = WorkspaceScopedCache(
            WeakValueDictionary
        )

    async def get(
        self,
        key: tuple[str, ...],
        read: Callable[[], Awaitable[dict[str, Any]]],
        *,
        account: str,
    ) -> tuple[dict[str, Any] | None, Annotated]:
        """The runner's answer for *key* and how fresh it is.

        A failed read keeps the last good answer and pauses reads: until GitHub's reset when
        it named one, longer each time otherwise. A rate limit pauses every key of *account*.

        :param account: Whose GitHub login the read uses, e.g. the session's host id.
        :returns: The payload (``None`` until one read worked) and ``updated_at``,
            ``server_time``, ``stale`` and ``error`` for the client.
        """
        async with self._locks.setdefault(key, asyncio.Lock()):
            kept = self._kept.get(key) or _Kept()
            now = self._now()
            due = now >= (kept.retry_at if kept.retry_at is not None else kept.read_at + FRESH_S)
            limit = self._limits.get(account)
            if due and limit is not None and now < limit.retry_at:
                kept.error, kept.retry_at = "rate_limited", limit.retry_at
            elif due:
                await self._read(kept, read, account)
            if due:
                self._kept[key] = kept
        now = self._now()
        error = None
        if kept.error is not None:
            error = {"reason": kept.error, "retry_at": kept.retry_at}
        return kept.payload, {
            "updated_at": kept.fetched_at,
            # So a client whose clock is off still counts ages and durations right.
            "server_time": now,
            "stale": kept.fetched_at is not None and now - kept.fetched_at > STALE_S,
            "error": error,
        }

    async def _read(
        self, kept: _Kept, read: Callable[[], Awaitable[dict[str, Any]]], account: str
    ) -> None:
        started = self._now()
        reason, retry_at = None, None
        try:
            payload = await read()
        except OmnigentError as exc:
            if exc.code not in UNREADABLE_CODES:
                raise
            reason = "host_offline"
            if exc.code == ErrorCode.NOT_FOUND:
                # A host or runner from before CI status doesn't know the read.
                unknown = str(exc).startswith(("unknown fs op", "Resource not found"))
                reason = "unsupported" if unknown else "workspace_missing"
        except HTTPException as exc:
            # The host refuses a repository on a GitHub it isn't set up for.
            reason = "github_unreachable" if exc.status_code >= 500 else "unsupported"
        else:
            failure = payload.get("error")
            if not isinstance(failure, dict):
                fetched_at = payload.get("fetched_at")
                # The host's clock may differ; the server's own bounds it.
                kept.fetched_at = (
                    min(fetched_at, self._now())
                    if isinstance(fetched_at, int | float) and fetched_at >= started - STALE_S
                    else started
                )
                kept.payload = payload
                kept.error, kept.retry_at, kept.failures = None, None, 0
                kept.read_at = self._now()
                limit = self._limits.get(account)
                if limit is not None and kept.read_at >= limit.retry_at:
                    self._limits.pop(account, None)
                return
            reason = str(failure.get("reason") or "github_unreachable")
            retry_at = failure.get("retry_at")
        kept.failures += 1
        now = self._now()
        kept.read_at = now
        kept.error = reason
        if reason == "rate_limited":
            kept.retry_at = self._pause(account, retry_at)
        else:
            wait = _UNREACHABLE_RETRY_S * 2 ** min(kept.failures - 1, 2)
            kept.retry_at = now + min(wait, _UNREACHABLE_RETRY_MAX_S)

    def _pause(self, account: str, reset: object) -> float:
        """When *account* may read again: at GitHub's *reset* if named, else ever later."""
        now = self._now()
        limit = self._limits.get(account)
        if limit is not None and now < limit.retry_at:
            # Reads that failed together count once.
            return limit.retry_at
        failures = limit.failures + 1 if limit else 1
        if isinstance(reset, int | float) and reset > now:
            retry_at = min(float(reset), now + 3600.0)
        else:
            wait = _RATE_LIMIT_RETRY_S * 2 ** min(failures - 1, 4)
            retry_at = now + min(wait, _RATE_LIMIT_RETRY_MAX_S)
        self._limits[account] = _RateLimit(retry_at, failures)
        return retry_at
