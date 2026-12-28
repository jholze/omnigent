"""The fork's upstream-sync job reports a stuck sync PR instead of skipping silently."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/fork/upstream-sync.sh"
HEALTH = ROOT / "scripts/fork/sync_pr_health.py"
NOW = dt.datetime(2026, 11, 18, 4, 0, tzinfo=dt.UTC)
GREEN = [
    {"name": "Python lint (ruff, pyrefly)", "conclusion": "SUCCESS"},
    {"name": "Web (lint, typecheck, vitest, build)", "conclusion": "SUCCESS"},
    {"name": "Pytest (SQLite)", "conclusion": "SUCCESS"},
]


def _health() -> Any:
    spec = importlib.util.spec_from_file_location("sync_pr_health", HEALTH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pr(**overrides: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {
        "number": 149,
        "headRefName": "sync/upstream-20261031",
        "createdAt": "2026-11-16T18:38:18Z",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": GREEN,
        "url": "https://github.com/jholze/omnigent/pull/149",
    }
    pr.update(overrides)
    return pr


def test_no_sync_pr_is_not_classified() -> None:
    other = _pr(headRefName="feat/x")
    cross_repo = _pr(isCrossRepository=True)
    assert _health().classify([other, cross_repo], now=NOW, stale_days=7) is None


def test_fresh_green_sync_pr_is_open() -> None:
    state, summary, details = _health().classify([_pr()], now=NOW, stale_days=7)
    assert (state, summary) == ("open", "#149 sync/upstream-20261031")
    assert details["reasons"] == []


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"createdAt": "2026-10-31T18:38:18Z"}, "open for 17 days (limit 7)"),
        ({"mergeable": "CONFLICTING"}, "has merge conflicts"),
        (
            {"statusCheckRollup": [*GREEN[:2], {**GREEN[2], "conclusion": "FAILURE"}]},
            "failing checks: Pytest (SQLite)",
        ),
    ],
)
def test_stale_conflicting_or_red_sync_pr_is_blocked(
    overrides: dict[str, Any], reason: str
) -> None:
    state, summary, details = _health().classify([_pr(**overrides)], now=NOW, stale_days=7)
    assert state == "blocked"
    assert reason in summary
    assert details["reasons"] == [reason]


def test_non_required_check_failure_does_not_block() -> None:
    rollup = [*GREEN, {"name": "E2E UI", "conclusion": "FAILURE"}]
    state, _, _ = _health().classify([_pr(statusCheckRollup=rollup)], now=NOW, stale_days=7)
    assert state == "open"


class _Hook(BaseHTTPRequestHandler):
    received: list[tuple[str | None, dict[str, Any]]] = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append((self.headers.get("Authorization"), json.loads(body)))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        return


def _fake_env(tmp_path: Path, pr_list: list[dict[str, Any]]) -> tuple[Path, dict[str, str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "origin",
            "https://github.com/jholze/omnigent.git",
        ],
        check=True,
    )
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/sh\ncat <<'JSON'\n{json.dumps(pr_list)}\nJSON\n")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    # A fake osascript records each notification; the real one must never
    # pop up on the CI Mac.
    osascript = bin_dir / "fake-osascript"
    osascript.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do printf "%s\\037" "$a"; done >> "$NOTIFY_LOG"\n'
        'echo >> "$NOTIFY_LOG"\n'
    )
    osascript.chmod(osascript.stat().st_mode | stat.S_IEXEC)
    env = {
        "HOME": str(home),
        # HOME points at an empty directory, so give git the identity a real
        # machine has in ~/.gitconfig; without it the merge stops before conflicting.
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "UPSTREAM_SYNC_STATUS_FILE": str(tmp_path / "status.json"),
        "UPSTREAM_SYNC_ENV_FILE": str(tmp_path / "upstream-sync.env"),
        "UPSTREAM_SYNC_DESKTOP_NOTIFY": "1",
        "UPSTREAM_SYNC_OSASCRIPT": str(osascript),
        "NOTIFY_LOG": str(tmp_path / "notifications.log"),
    }
    return repo, env


def _notifications(env: dict[str, str]) -> list[list[str]]:
    """Return each fake osascript call as its argv."""
    log = Path(env["NOTIFY_LOG"])
    if not log.exists():
        return []
    return [line.split("\x1f")[:-1] for line in log.read_text().splitlines() if line]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
    )


def _conflicting_remotes(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Build local origin and upstream repos whose mains conflict in one file."""
    base = tmp_path / "base"
    base.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(base)], check=True)
    (base / "app.py").write_text("value = 0\n")
    _git(base, "add", "app.py")
    _git(base, "commit", "-q", "-m", "base")
    origin = tmp_path / "origin.git"
    upstream = tmp_path / "upstream.git"
    for bare in (origin, upstream):
        subprocess.run(["git", "clone", "-q", "--bare", str(base), str(bare)], check=True)
    for bare, value in ((origin, "1"), (upstream, "2")):
        work = tmp_path / f"work-{value}"
        subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
        (work / "app.py").write_text(f"value = {value}\n")
        _git(work, "commit", "-q", "-am", f"change {value}")
        _git(work, "push", "-q", "origin", "HEAD:main")
    repo = tmp_path / "sync-repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    # Fetch from the local bare repo, while the push URL passes the fork guard.
    _git(repo, "remote", "set-url", "--push", "origin", "https://github.com/jholze/omnigent.git")
    _git(repo, "remote", "add", "upstream", str(upstream))
    return repo, origin, upstream


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl is required")
def test_blocked_sync_pr_logs_writes_status_and_notifies(tmp_path: Path) -> None:
    stuck = _pr(createdAt="2026-10-31T18:38:18Z", mergeable="CONFLICTING")
    repo, env = _fake_env(tmp_path, [stuck])
    server = HTTPServer(("127.0.0.1", 0), _Hook)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    secret = "test-key-must-not-leak"
    Path(env["UPSTREAM_SYNC_ENV_FILE"]).write_text(
        f"UPSTREAM_SYNC_WEBHOOK_URL=http://127.0.0.1:{server.server_port}/hook\n"
        f"UPSTREAM_SYNC_WEBHOOK_KEY={secret}\n"
    )
    _Hook.received = []
    try:
        proc = subprocess.run(
            ["bash", str(SCRIPT), "--repo", str(repo)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        server.shutdown()
    assert proc.returncode == 4, proc.stderr
    assert "WARNING: upstream sync is blocked: #149 sync/upstream-20261031" in proc.stdout
    assert "has merge conflicts" in proc.stdout
    assert "notify: webhook HTTP 200" in proc.stdout
    assert secret not in proc.stdout + proc.stderr
    status = json.loads(Path(env["UPSTREAM_SYNC_STATUS_FILE"]).read_text())
    assert status["state"] == "blocked"
    assert status["pr"]["number"] == 149
    assert status["pr"]["mergeable"] == "CONFLICTING"
    [(auth, payload)] = _Hook.received
    assert auth == f"Bearer {secret}"
    assert payload["source"] == "omnigent-upstream-sync"
    assert "#149" in payload["text"]
    [call] = _notifications(env)
    assert call[-2].startswith("WARNING: upstream sync is blocked: #149")
    assert call[-1] == "Omnigent upstream sync"
    assert secret not in " ".join(call)


def test_healthy_open_sync_pr_exits_3_without_notifying(tmp_path: Path) -> None:
    created = (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo, env = _fake_env(tmp_path, [_pr(createdAt=created)])
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(repo)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 3, proc.stderr
    assert "open sync PR exists: #149 sync/upstream-20261031" in proc.stdout
    assert "notify:" not in proc.stdout
    assert _notifications(env) == []
    assert json.loads(Path(env["UPSTREAM_SYNC_STATUS_FILE"]).read_text())["state"] == "open_pr"


def test_blocked_sync_pr_without_webhook_still_writes_status(tmp_path: Path) -> None:
    created = (dt.datetime.now(dt.UTC) - dt.timedelta(days=18)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo, env = _fake_env(tmp_path, [_pr(createdAt=created)])
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(repo)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 4, proc.stderr
    assert "notify: no webhook configured" in proc.stdout
    assert json.loads(Path(env["UPSTREAM_SYNC_STATUS_FILE"]).read_text())["state"] == "blocked"


def test_merge_conflict_prints_error_block_writes_status_and_notifies(tmp_path: Path) -> None:
    _, env = _fake_env(tmp_path, [])
    repo, _, _ = _conflicting_remotes(tmp_path)
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(repo)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "ERROR: upstream sync hit merge conflicts; no PR was opened." in proc.stderr
    assert "(1 commits not in fork main)" in proc.stderr
    assert "conflicting files (1):\n    app.py\n" in proc.stderr
    assert "next step:" in proc.stderr
    status = json.loads(Path(env["UPSTREAM_SYNC_STATUS_FILE"]).read_text())
    assert status["state"] == "conflict"
    assert "1 files" in status["message"]
    [call] = _notifications(env)
    assert "merge conflicts" in call[-2]
    # A conflict leaves no local sync branch.
    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "sync/*"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert branches.strip() == ""


def test_merge_conflict_dry_run_leaves_existing_branch_untouched(tmp_path: Path) -> None:
    _, env = _fake_env(tmp_path, [])
    repo, _, _ = _conflicting_remotes(tmp_path)
    fake_date = Path(env["HOME"]) / ".local/bin/date"
    fake_date.write_text("#!/bin/sh\nprintf '%s\\n' 20261218\n")
    fake_date.chmod(0o700)
    branch = "sync/upstream-20261218"
    _git(repo, "branch", branch, "HEAD")
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(repo), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "ERROR: upstream sync hit merge conflicts" in proc.stderr
    assert "notify: dry-run, no notification sent" in proc.stdout
    assert _notifications(env) == []
    assert not Path(env["UPSTREAM_SYNC_STATUS_FILE"]).exists()
    _git(repo, "rev-parse", "--verify", branch)


def test_blocked_sync_pr_dry_run_leaves_status_untouched(tmp_path: Path) -> None:
    created = (dt.datetime.now(dt.UTC) - dt.timedelta(days=18)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo, env = _fake_env(tmp_path, [_pr(createdAt=created)])
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(repo), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 4, proc.stderr
    assert "notify: dry-run, no notification sent" in proc.stdout
    assert _notifications(env) == []
    assert not Path(env["UPSTREAM_SYNC_STATUS_FILE"]).exists()


def test_other_error_exits_1_and_notifies(tmp_path: Path) -> None:
    repo, env = _fake_env(tmp_path, [])
    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin", "https://example.com/x.git"],
        check=True,
    )
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(repo)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1, proc.stderr
    assert "origin is not jholze/omnigent; refusing" in proc.stderr
    assert "ERROR: upstream sync failed (exit 1)" in proc.stderr
    assert json.loads(Path(env["UPSTREAM_SYNC_STATUS_FILE"]).read_text())["state"] == "error"
    [call] = _notifications(env)
    assert call[-2].startswith("ERROR: upstream sync failed (exit 1)")


def test_desktop_notify_off_skips_osascript(tmp_path: Path) -> None:
    created = (dt.datetime.now(dt.UTC) - dt.timedelta(days=18)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo, env = _fake_env(tmp_path, [_pr(createdAt=created)])
    env["UPSTREAM_SYNC_DESKTOP_NOTIFY"] = "0"
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(repo)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 4, proc.stderr
    assert _notifications(env) == []
