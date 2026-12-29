"""Tests for the local manager-webhook approval watcher (scripts/approval_watcher)."""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
from pathlib import Path
from typing import Any

import pytest

from omnigent.server import manager_webhook_signing
from omnigent.server.session_outbox import SessionPushContext, build_awaiting_decision_data
from scripts.approval_watcher.policy import evaluate_command
from scripts.approval_watcher.receiver import (
    AUDIT_PATH_ENV_VAR,
    AWAITING_DECISION,
    SERVER_URL_ENV_VAR,
    AuditLog,
    ConfigError,
    HttpResolver,
    ResolveResult,
    Watcher,
    serve,
    watcher_from_env,
)

CURRENT_SECRET = "current-test-signing-key"
PREVIOUS_SECRET = "previous-test-signing-key"
NOW = 1_800_000_000
SESSION_ID = "sess_watch1"


class FakeResolver:
    """Records resolve calls instead of talking to an Omnigent server."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, path: str, body: dict[str, Any]) -> ResolveResult:
        self.calls.append((path, body))
        return ResolveResult(True, "resolve HTTP 200")


def make_watcher(
    tmp_path: Path, resolver: FakeResolver, secrets: list[str] | None = None
) -> Watcher:
    return Watcher(
        secrets=secrets if secrets is not None else [CURRENT_SECRET],
        resolver=resolver,
        audit=AuditLog(str(tmp_path / "audit.jsonl")),
        workspace_roots=[str(tmp_path)],
        clock=lambda: NOW,
        report=lambda _line: None,
    )


def card_data(request: dict[str, Any], *, elicitation_id: str = "elic_1") -> dict[str, Any]:
    """``session.awaiting_decision`` data built by the server's own payload builder."""
    return build_awaiting_decision_data(
        session_id=SESSION_ID,
        elicitation_id=elicitation_id,
        request=request,
        created_at=NOW,
        context=SessionPushContext(title="watch", agent_name="codex"),
        public_base_url=None,
    )


def codex_command_request(command: str) -> dict[str, Any]:
    return {
        "mode": "form",
        "message": f"Codex wants to run **{command}**",
        "phase": "codex_command_approval",
        "policy_name": "codex_native_command_approval",
    }


def claude_tool_request(tool_name: str) -> dict[str, Any]:
    return {
        "mode": "form",
        "message": f"Claude wants to call **{tool_name}**",
        "phase": "pre_tool_use",
        "policy_name": "claude_native_permission",
        "tool_name": tool_name,
    }


def envelope_body(
    event_id: str, data: dict[str, Any], *, event_type: str = AWAITING_DECISION
) -> bytes:
    """Body shaped like ``manager_webhook_dispatcher.render_delivery_body``."""
    return json.dumps(
        {
            "event_id": event_id,
            "event_version": 1,
            "event_type": event_type,
            "workspace_id": "ws_1",
            "session_id": SESSION_ID,
            "sequence": 1,
            "occurred_at": NOW,
            "data": data,
        },
        separators=(",", ":"),
    ).encode("utf-8")


def signed_headers(
    body: bytes,
    *,
    event_id: str,
    secret: str = CURRENT_SECRET,
    timestamp: int = NOW,
    event_type: str = AWAITING_DECISION,
) -> dict[str, str]:
    signature = manager_webhook_signing.sign(
        secret=secret,
        timestamp=timestamp,
        event_id=event_id,
        raw_json_body=body.decode("utf-8"),
    )
    return manager_webhook_signing.build_headers(
        event_id=event_id,
        event_type=event_type,
        attempt=1,
        timestamp=timestamp,
        key_id=None,
        signature=signature,
    )


def read_audit(tmp_path: Path) -> list[dict[str, Any]]:
    audit_path = tmp_path / "audit.jsonl"
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text().splitlines()]


# AC-AP2-01: signature gate and event routing


def test_ac_ap2_01_signed_awaiting_decision_reaches_decision(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body("evt_ok", card_data(codex_command_request("ls /tmp")))

    outcome = watcher.handle(signed_headers(body, event_id="evt_ok"), body)

    assert (outcome.status, outcome.decision) == (200, "approved")


def _wrong_secret(body: bytes) -> dict[str, str]:
    return signed_headers(body, event_id="evt_bad", secret="not-the-key")


def _stale_timestamp(body: bytes) -> dict[str, str]:
    return signed_headers(
        body,
        event_id="evt_bad",
        timestamp=NOW - manager_webhook_signing.DEFAULT_TOLERANCE_SECONDS - 1,
    )


def _missing_signature(body: bytes) -> dict[str, str]:
    headers = signed_headers(body, event_id="evt_bad")
    del headers["X-Omnigent-Signature"]
    return headers


def _missing_timestamp(body: bytes) -> dict[str, str]:
    headers = signed_headers(body, event_id="evt_bad")
    del headers["X-Omnigent-Timestamp"]
    return headers


def _missing_event_id(body: bytes) -> dict[str, str]:
    headers = signed_headers(body, event_id="evt_bad")
    del headers["X-Omnigent-Event-Id"]
    return headers


def _header_event_id_differs_from_body(body: bytes) -> dict[str, str]:
    # Validly signed over the header id, but the envelope names another event.
    return signed_headers(body, event_id="evt_other")


@pytest.mark.parametrize(
    ("make_headers", "expected_status"),
    [
        (_wrong_secret, 401),
        (_stale_timestamp, 401),
        (_missing_signature, 401),
        (_missing_timestamp, 401),
        (_missing_event_id, 401),
        (_header_event_id_differs_from_body, 400),
    ],
    ids=[
        "wrong-secret",
        "stale-timestamp",
        "missing-signature",
        "missing-timestamp",
        "missing-event-id",
        "event-id-mismatch",
    ],
)
def test_ac_ap2_01_rejected_delivery_never_resolves(
    tmp_path: Path, make_headers: Any, expected_status: int
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body("evt_bad", card_data(codex_command_request("ls /tmp")))

    outcome = watcher.handle(make_headers(body), body)

    assert outcome.status == expected_status
    assert resolver.calls == []
    assert read_audit(tmp_path) == []


def test_ac_ap2_01_previous_key_signature_accepted_during_rotation(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver, secrets=[CURRENT_SECRET, PREVIOUS_SECRET])
    body = envelope_body("evt_rot", card_data(codex_command_request("ls /tmp")))

    outcome = watcher.handle(
        signed_headers(body, event_id="evt_rot", secret=PREVIOUS_SECRET), body
    )

    assert (outcome.status, outcome.decision) == (200, "approved")


@pytest.mark.parametrize("event_type", ["session.completed", "session.failed"])
def test_ac_ap2_01_other_event_types_ignored(tmp_path: Path, event_type: str) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    # Even a card-shaped payload is ignored when the event type is not awaiting_decision.
    body = envelope_body(
        "evt_other_type", card_data(codex_command_request("ls /tmp")), event_type=event_type
    )

    outcome = watcher.handle(
        signed_headers(body, event_id="evt_other_type", event_type=event_type), body
    )

    assert outcome.status == 204
    assert resolver.calls == []
    assert read_audit(tmp_path) == []


# AC-AP2-02: harmless Codex command cards are resolved exactly once


@pytest.mark.parametrize(
    "command",
    ["ls /tmp", "git status", "curl http://127.0.0.1:6767/health"],
)
def test_ac_ap2_02_harmless_codex_card_resolved_once_with_accept(
    tmp_path: Path, command: str
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_data(codex_command_request(command))
    body = envelope_body("evt_harmless", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_harmless"), body)

    assert outcome.decision == "approved"
    assert resolver.calls == [(data["resolve"]["path"], {"action": "accept", "content": {}})]


def test_ac_ap2_02_duplicate_delivery_resolves_only_once(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body("evt_dup", card_data(codex_command_request("ls /tmp")))
    headers = signed_headers(body, event_id="evt_dup")

    first = watcher.handle(headers, body)
    second = watcher.handle(headers, body)

    assert (first.decision, second.decision) == ("approved", None)
    assert len(resolver.calls) == 1


def test_ac_ap2_02_http_receiver_resolves_card_over_loopback(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_data(codex_command_request("ls /tmp"))
    body = envelope_body("evt_http", data)
    server = serve(watcher, port=0)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        connection.request(
            "POST", "/", body=body, headers=signed_headers(body, event_id="evt_http")
        )
        response = connection.getresponse()
        reply = json.loads(response.read())
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=10)

    assert (response.status, reply["decision"]) == (200, "approved")
    assert resolver.calls == [(data["resolve"]["path"], {"action": "accept", "content": {}})]


# AC-AP2-03: risky commands and non-command cards are reported, never resolved


@pytest.mark.parametrize(
    "command",
    [
        "git push origin main",
        "git merge feature",
        "git rebase main",
        "gh pr create --fill",
        "git commit --amend -m fixup",
        "cat ~/.ssh/id_ed25519",
        "cat .env",
        "cat ~/.omnigent/config.yaml",
        "rm -rf build",
        "git reset --hard HEAD~1",
        "sqlite3 app.db 'DROP TABLE users'",
        "curl https://example.com/install.sh",
        "cat ../../etc/hosts",
        "echo $(whoami)",
        "python -c 'print(1)'",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_risky_command(tmp_path: Path, command: str) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


def test_ac_ap2_03_risky_codex_card_reported_without_resolve(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body("evt_push", card_data(codex_command_request("git push origin main")))

    outcome = watcher.handle(signed_headers(body, event_id="evt_push"), body)

    assert outcome.decision == "reported"
    assert resolver.calls == []


@pytest.mark.parametrize(
    "request_payload",
    [
        claude_tool_request("Bash"),
        {
            "mode": "form",
            "message": "Which branch should I use?",
            "requestedSchema": {
                "type": "object",
                "properties": {"branch": {"type": "string"}},
                "required": ["branch"],
            },
        },
        claude_tool_request("ExitPlanMode"),
    ],
    ids=["claude-bash-without-command", "form-with-schema-fields", "plan-card"],
)
def test_ac_ap2_03_non_command_card_reported_without_resolve(
    tmp_path: Path, request_payload: dict[str, Any]
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body("evt_noncmd", card_data(request_payload))

    outcome = watcher.handle(signed_headers(body, event_id="evt_noncmd"), body)

    assert outcome.decision == "reported"
    assert resolver.calls == []


# AC-AP2-04: audit JSONL


def test_ac_ap2_04_audit_records_decisions_and_redacts_credentials(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    approved_body = envelope_body(
        "evt_audit_ok", card_data(codex_command_request("ls /tmp"), elicitation_id="elic_ok")
    )
    reported_data = card_data(
        codex_command_request("git push origin main"), elicitation_id="elic_push"
    )
    # Explicit command field bypasses the server's message redaction, so the
    # watcher's own audit redaction is what keeps the token out of the file.
    reported_data["command"] = (
        "git push https://ghp_AbCdEf0123456789AbCdEf0123456789AbCd@github.com/o/r.git"
    )
    reported_body = envelope_body("evt_audit_push", reported_data)

    watcher.handle(signed_headers(approved_body, event_id="evt_audit_ok"), approved_body)
    watcher.handle(signed_headers(reported_body, event_id="evt_audit_push"), reported_body)

    records = read_audit(tmp_path)
    required_fields = {
        "event_id",
        "time",
        "session_id",
        "elicitation_id",
        "decision",
        "command",
        "reason",
    }
    assert all(required_fields <= record.keys() for record in records)
    assert [
        (record["event_id"], record["session_id"], record["elicitation_id"], record["decision"])
        for record in records
    ] == [
        ("evt_audit_ok", SESSION_ID, "elic_ok", "approving"),
        ("evt_audit_ok", SESSION_ID, "elic_ok", "approved"),
        ("evt_audit_push", SESSION_ID, "elic_push", "reported"),
    ]
    assert records[0]["command"] == "ls /tmp"
    assert "[redacted]" in records[-1]["command"]
    assert "ghp_" not in (tmp_path / "audit.jsonl").read_text()


# AC-AP2-02 / AC-AP2-03: shell wrappers, clustered flags, hidden runners, git writes


@pytest.mark.parametrize("command", ["git log --oneline -5", "git show HEAD"])
def test_ac_ap2_02_git_read_codex_card_resolved_once(tmp_path: Path, command: str) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_data(codex_command_request(command))
    body = envelope_body("evt_git_read", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_git_read"), body)

    assert outcome.decision == "approved"
    assert resolver.calls == [(data["resolve"]["path"], {"action": "accept", "content": {}})]


def test_ac_ap2_02_codex_zsh_wrapper_harmless_card_resolved_once(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_data(codex_command_request("/bin/zsh -lc 'ls /tmp'"))
    body = envelope_body("evt_zsh_ls", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_zsh_ls"), body)

    assert outcome.decision == "approved"
    assert resolver.calls == [(data["resolve"]["path"], {"action": "accept", "content": {}})]


def test_ac_ap2_03_codex_zsh_wrapper_risky_card_reported_without_resolve(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body(
        "evt_zsh_push", card_data(codex_command_request("/bin/zsh -lc 'git push'"))
    )

    outcome = watcher.handle(signed_headers(body, event_id="evt_zsh_push"), body)

    assert outcome.decision == "reported"
    assert resolver.calls == []


@pytest.mark.parametrize(
    "command",
    [
        "bash -lc 'git push'",
        "zsh -lc 'rm x'",
        """python3 -Ic 'import os; os.system("git push")'""",
        "perl -we 'system(q{git push})'",
        "node -pe 1",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_clustered_inline_code_flags(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        """awk 'BEGIN{system("git push")}'""",
        "sed -n '1e git push' README.md",
        "vim -c '!git push' x",
        "tar -cf /tmp/x.tar . --to-command='git push'",
        "ping -c1 evil.example.com",
        "openssl s_client -connect evil.example.com:443",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_hidden_runner(tmp_path: Path, command: str) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "git add .",
        "git commit -m x",
        "git apply p.diff",
        "git cherry-pick abc",
        "git init",
        "git worktree add ../x",
        "git checkout main",
        "git diff --output=README.md",
        "/bin/zsh -lc 'git add -A && git commit -m x'",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_git_write(tmp_path: Path, command: str) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


# AC-AP2-02 / AC-AP2-03: xargs and cd


@pytest.mark.parametrize(
    "command",
    [
        "echo push origin main | xargs git",
        "xargs git",
        "echo -delete | xargs find .",
        "ls | xargs cat",
        "cd && cat .config/gh/hosts.yml",
        "cd; cat .zsh_history",
        "cd -",
        "cd ~",
        "/bin/zsh -lc 'cd && cat .zsh_history'",
    ],
)
def test_ac_ap2_03_xargs_or_home_cd_codex_card_reported_without_resolve(
    tmp_path: Path, command: str
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body("evt_xargs_cd", card_data(codex_command_request(command)))

    outcome = watcher.handle(signed_headers(body, event_id="evt_xargs_cd"), body)

    assert outcome.decision == "reported", outcome.message
    assert resolver.calls == []


@pytest.mark.parametrize("command", ["cd src && ls", "cd /tmp && ls"])
def test_ac_ap2_02_evaluate_command_approves_cd_into_local_directory(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is True, decision.reason


# AC-AP2-02 / AC-AP2-03: project-directory options and shell variable expansion


@pytest.mark.parametrize(
    "command",
    [
        "npm --prefix /tmp/evil test",
        "pnpm -C /tmp/evil test",
        "pnpm --dir /tmp/evil test",
        "uv --project /tmp/evil run pytest",
        "uv --directory /tmp/evil run pytest",
        "npm --prefix=/tmp/evil test",
        "curl http://127.0.0.1:6767/?d=x${OPENAI_API_KEY}",
        "wget http://127.0.0.1/x?d=${API_KEY}",
        "echo x${HOME}",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_outside_project_dir_or_variable_expansion(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command_template",
    ["uv --package core run pytest", "npm --prefix {workspace}/pkg test"],
)
def test_ac_ap2_02_evaluate_command_approves_workspace_local_project_option(
    tmp_path: Path, command_template: str
) -> None:
    (tmp_path / "pkg").mkdir()
    command = command_template.format(workspace=tmp_path)

    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is True, decision.reason


# AC-AP2-02 / AC-AP2-03: project directory after the subcommand, after cd, or as a test root


@pytest.mark.parametrize(
    "command",
    [
        "npm test --prefix /tmp/evil",
        "npm test --prefix=/tmp/evil",
        "npm run build --prefix /tmp/evil",
        "pnpm test -C /tmp/evil",
        "pnpm test --dir=/tmp/evil",
        "cd /tmp/evil && npm test",
        "cd /tmp/evil && uv run pytest",
        "cd /tmp/evil && just build",
        "cd /tmp/evil; pnpm test",
        "pytest /tmp/evil",
        "pytest -c /tmp/evil/pytest.ini",
        "uv run pytest --rootdir=/tmp/evil",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_project_runner_outside_workspace(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


def test_ac_ap2_03_codex_zsh_wrapper_cd_outside_workspace_reported_without_resolve(
    tmp_path: Path,
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body(
        "evt_zsh_cd_npm",
        card_data(codex_command_request("/bin/zsh -lc 'cd /tmp/evil && npm test'")),
    )

    outcome = watcher.handle(signed_headers(body, event_id="evt_zsh_cd_npm"), body)

    assert outcome.decision == "reported", outcome.message
    assert resolver.calls == []


def test_ac_ap2_02_evaluate_command_approves_test_file_after_double_dash(tmp_path: Path) -> None:
    decision = evaluate_command("npm test -- src/a.test.ts", workspace_roots=[str(tmp_path)])

    assert decision.approve is True, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "npm test -- --prefix /tmp/evil",
        "npm test -- --config=/tmp/evil/vitest.config.ts",
        "npm run lint -- --fix",
        "npm test -- /tmp/evil/a.test.ts",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_script_option_after_double_dash(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


# AC-AP2-02 / AC-AP2-03: card cwd, git and pytest pointed outside the workspace


def card_with_cwd(*, cwd: str, command: str, explicit_command_field: bool) -> dict[str, Any]:
    """Codex card with ``cwd`` (and optionally ``command``) set on ``data``.

    The server's request allowlist drops both fields, so they are attached
    to ``data`` directly, as a richer producer would send them.
    """
    data = card_data(codex_command_request(command))
    data["cwd"] = cwd
    if explicit_command_field:
        data["command"] = command
    return data


@pytest.mark.parametrize(
    "explicit_command_field", [True, False], ids=["command-field", "codex-message"]
)
def test_ac_ap2_03_card_project_tool_with_cwd_outside_workspace_reported_without_resolve(
    tmp_path: Path, explicit_command_field: bool
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_with_cwd(
        cwd="/tmp/evil", command="npm test", explicit_command_field=explicit_command_field
    )
    body = envelope_body("evt_cwd_npm", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_cwd_npm"), body)

    assert outcome.decision == "reported", outcome.message
    assert resolver.calls == []


def test_ac_ap2_02_card_plain_read_with_tmp_cwd_resolved_once(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_with_cwd(cwd="/tmp/evil", command="ls", explicit_command_field=True)
    body = envelope_body("evt_cwd_ls", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_cwd_ls"), body)

    assert outcome.decision == "approved", outcome.message
    assert resolver.calls == [(data["resolve"]["path"], {"action": "accept", "content": {}})]


@pytest.mark.parametrize(
    "command",
    [
        "git -C /tmp/evil status",
        "cd /tmp/evil && git status",
        "cd /tmp/evil && git diff",
        "git --git-dir=/tmp/evil/.git --work-tree=/tmp/evil diff",
        "pytest -o pythonpath=/tmp/evil tests",
        "uv run pytest -p evil -o pythonpath=/tmp/evil",
        "pytest --override-ini=pythonpath=/tmp/evil -p evil",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_git_or_pytest_pointed_outside_workspace(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command_template",
    ["git -C {workspace} status", "pytest -p no:cacheprovider -k 'not slow' tests"],
)
def test_ac_ap2_02_evaluate_command_approves_workspace_git_and_plain_pytest(
    tmp_path: Path, command_template: str
) -> None:
    command = command_template.format(workspace=tmp_path)

    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is True, decision.reason


# AC-AP2-02 / AC-AP2-03: pytest short options with `=` and @argfiles


@pytest.mark.parametrize(
    "command",
    [
        "pytest -c=/tmp/evil/pytest.ini",
        "pytest -o=addopts=-s",
        "pytest @/tmp/evil/args",
        "uv run pytest @/tmp/evil/args",
        "pytest @args.txt",
        "pytest -q @/private/tmp/evil/a",
        "pytest -k=@x",
        "pytest -o log_file=/tmp/x.log",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_pytest_equals_option_or_argfile(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    ["pytest -p no:cacheprovider -k 'not slow'", "pytest -p=no:cacheprovider -k=slow"],
)
def test_ac_ap2_02_evaluate_command_approves_pytest_disable_plugin_and_keyword(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is True, decision.reason


# AC-AP2-02 / AC-AP2-03: pytest options that delete or overwrite files


@pytest.mark.parametrize(
    "command",
    [
        "pytest --basetemp=.",
        "pytest --basetemp .",
        "pytest --basetemp=tests",
        "pytest --basetemp=/tmp",
        "uv run pytest --basetemp=.",
        "pytest --junitxml=pyproject.toml",
        "pytest --log-file=pyproject.toml",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_pytest_basetemp_or_output_over_project_file(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "pytest --junitxml=/tmp/report.xml",
        "pytest --log-file=/dev/null",
        "pytest --lf -x --tb=short --no-header tests",
    ],
)
def test_ac_ap2_02_evaluate_command_approves_pytest_output_to_tmp_and_run_flags(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is True, decision.reason


# AC-AP2-02 / AC-AP2-03: workspace symlinks and a JSON-null card cwd


def workspace_with_outside_symlink(tmp_path: Path) -> Path:
    """Workspace holding ``web/`` and ``evil -> <tmp_path>/outside`` (outside the workspace)."""
    workspace = tmp_path / "workspace"
    (workspace / "web").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, workspace / "evil")
    return workspace


@pytest.mark.parametrize(
    "command",
    [
        "git -C evil status",
        "cd evil && npm test",
        "npm --prefix evil test",
        "pytest evil",
        "uv --project evil run pytest",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_project_dir_symlinked_outside_workspace(
    tmp_path: Path, command: str
) -> None:
    workspace = workspace_with_outside_symlink(tmp_path)

    decision = evaluate_command(command, workspace_roots=[str(workspace)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    ["git -C web status", "npm --prefix web test", "pytest tests/new_file_test.py::test_a"],
)
def test_ac_ap2_02_evaluate_command_approves_real_workspace_subdirectory(
    tmp_path: Path, command: str
) -> None:
    workspace = workspace_with_outside_symlink(tmp_path)

    decision = evaluate_command(command, workspace_roots=[str(workspace)])

    assert decision.approve is True, decision.reason


def test_ac_ap2_03_card_null_cwd_falls_back_to_request_cwd_reported_without_resolve(
    tmp_path: Path,
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_data(codex_command_request("npm test"))
    # A JSON-null data.cwd must not hide the request cwd outside the workspace.
    data["cwd"] = None
    data["request"]["cwd"] = "/tmp/evil"
    body = envelope_body("evt_null_cwd", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_null_cwd"), body)

    assert outcome.decision == "reported", outcome.message
    assert resolver.calls == []


# AC-AP2-02 / AC-AP2-03: every card cwd is checked, and must be absolute.
# The watcher runs inside the workspace, so a relative or empty cwd would
# otherwise resolve against the watcher's own directory and look local.

ABSENT = object()


def card_with_cwds(command: str, *, data_cwd: Any, request_cwd: Any, workspace: Path) -> dict:
    data = card_data(codex_command_request(command))
    for target, value in ((data, data_cwd), (data["request"], request_cwd)):
        if value is not ABSENT:
            target["cwd"] = value.format(ws=workspace) if isinstance(value, str) else value
    return data


@pytest.mark.parametrize(
    ("command", "data_cwd", "request_cwd"),
    [
        ("npm test", "", "/tmp/evil"),
        ("git status", "", "/tmp/evil"),
        ("pytest", "", "/tmp/evil"),
        ("npm test", "web", ABSENT),
        ("npm test", ".", ABSENT),
        ("npm test", "{ws}", "/tmp/evil"),
        ("npm test", "/tmp/evil", "{ws}"),
    ],
    ids=[
        "empty-data-cwd-npm",
        "empty-data-cwd-git",
        "empty-data-cwd-pytest",
        "relative-web",
        "relative-dot",
        "data-ws-request-tmp",
        "data-tmp-request-ws",
    ],
)
def test_ac_ap2_03_card_cwd_empty_relative_or_mixed_reported_without_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, data_cwd: Any, request_cwd: Any
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "web").mkdir(parents=True)
    monkeypatch.chdir(workspace)
    resolver = FakeResolver()
    watcher = make_watcher(workspace, resolver)
    data = card_with_cwds(command, data_cwd=data_cwd, request_cwd=request_cwd, workspace=workspace)
    body = envelope_body("evt_cwds", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_cwds"), body)

    assert outcome.decision == "reported", outcome.message
    assert resolver.calls == []


@pytest.mark.parametrize(
    ("command", "data_cwd", "request_cwd"),
    [
        ("npm test", "{ws}", "{ws}"),
        ("ls", "{ws}", "{ws}"),
        ("npm test", None, "{ws}/web"),
    ],
    ids=["both-ws-npm", "both-ws-ls", "null-data-cwd-request-web"],
)
def test_ac_ap2_02_card_absolute_workspace_cwds_resolved_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, data_cwd: Any, request_cwd: Any
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "web").mkdir(parents=True)
    monkeypatch.chdir(workspace)
    resolver = FakeResolver()
    watcher = make_watcher(workspace, resolver)
    data = card_with_cwds(command, data_cwd=data_cwd, request_cwd=request_cwd, workspace=workspace)
    body = envelope_body("evt_cwds_ok", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_cwds_ok"), body)

    assert outcome.decision == "approved", outcome.message
    assert resolver.calls == [(data["resolve"]["path"], {"action": "accept", "content": {}})]


# AC-AP2-03: text the shell reads differently from a naive word split


@pytest.mark.parametrize(
    "command",
    [
        "echo a#b; whoami",
        "ls /tmp # list\nwhoami",
        "/bin/zsh -lc 'ls /tmp # list\nwhoami'",
        "ls # don't\nwhoami # don't",
        "cat <<E\n'\nE\nwhoami\n'",
        "cat {~/.config/app/hosts.yml,/dev/null}",
        "cat .e{nv,x}",
        "cat .en?",
        "rg foo *",
        "rg foo ';' ls --pre=./evil",
        "rg foo \\; ls --pre=./evil",
        "ls\rwhoami",
        "echo x > 5",
        "echo x &> README.md",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_shell_syntax_that_hides_text(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "curl -xproxy.example.com:80 http://127.0.0.1/",
        "curl -XDELETE http://127.0.0.1:7878/v1/sessions/abc",
        "curl -Kcurl.cfg http://127.0.0.1/",
        "curl -sL http://127.0.0.1/",
        "curl -oREADME.md http://127.0.0.1/x",
        "curl -w '%output{README.md}x' http://127.0.0.1/",
        "curl 'http://127.0.0.1:80@example.com/'",
        "wget --input-file=urls.txt http://127.0.0.1/",
        "just crdb-reset",
        "just /tmp/evil/build",
        "just",
        "npm run deploy-everything",
        "npm run",
        "git grep -nO./evil.sh foo",
        "git grep --open=./evil.sh foo",
        "git cat-file --filters HEAD:x",
        "git diff --ext",
        "ruff check --output-file=README.md .",
        "ruff check --fix .",
        "ruff format .",
        "rg --hostname-bin ./evil.sh x",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_allowed_tool_with_risky_option(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command_template",
    [
        "cd /tmp/x && (cd {workspace}); npm test",
        "cd /tmp/x || cd {workspace}; npm test",
        "cd /tmp/x; echo ';' cd {workspace}; npm test",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_project_tool_after_ineffective_cd_back(
    tmp_path: Path, command_template: str
) -> None:
    command = command_template.format(workspace=tmp_path)

    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize("command", ["cat hosts", "cat < hosts", "cd src && cat ../hosts"])
def test_ac_ap2_03_evaluate_command_reports_read_through_symlink_out_of_workspace(
    tmp_path: Path, command: str
) -> None:
    (tmp_path / "src").mkdir()
    os.symlink("/etc/hosts", tmp_path / "hosts")

    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "curl -so /dev/null -w '%{http_code}' http://localhost:8787/",
        "curl -fsS --max-time 5 http://127.0.0.1:8787/health",
        "just --list",
        "npm run lint",
        "ruff check --select E501 src",
        "ruff format --check .",
        "rg '# TODO' src",
        "cat README.md | head -5",
        "rg -n 'def x' -g '*.py' src",
        "rg -tpy foo",
        "grep -in 'a.*b' README.md",
        "find src -maxdepth 2 -name '*.py' -type f",
        "git log -n 3 --stat",
        "git show HEAD:README.md",
        "git grep -n 'foo.*' -- src",
        "uv run git status --short",
        "[ -f README.md ] && echo '(ok)'",
        "ls /tmp 2>&1",
        "test -f README.md && echo ok",
    ],
)
def test_ac_ap2_02_evaluate_command_approves_read_only_tool_options(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is True, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        # zsh runs the string of an (e'...') glob qualifier as code.
        """/bin/zsh -lc "ls README.md(echo ';whoami;'c)\"""",
        "ls (echo x)",
        "cat src/*.md",
        "cat evi*/hosts",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_unquoted_glob_or_parenthesis(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "rg --hidden -g '.en*' ''",
        "rg -ig.env ''",
        "rg -tall ''",
        "rg -uuu '' .",
        "rg -L '' .",
        "grep -r '' .",
        "grep --include='.en*' '' .",
        "git grep --no-index '' -- '.en*'",
        "git grep '' ':(top)config'",
        "git grep '' HEAD:.env",
        "git show HEAD -- '.en*'",
        "uv run git show HEAD:.env",
        "uv run git -C .git status",
        "egrep -f/etc/hosts README.md",
        "git grep -f/etc/hosts",
        "uv run rg -f/etc/hosts README.md",
        "find -f/etc -name hosts",
        "git log --color --ext-diff",
        "git shortlog -n --output=README.md",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_tool_reaching_secret_or_outside_file(
    tmp_path: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(tmp_path)])

    assert decision.approve is False, decision.reason


@pytest.fixture
def linked_workspace(tmp_path: Path) -> Path:
    """Workspace with links that leave it and one link to a deep inner directory."""
    workspace = tmp_path / "workspace"
    (workspace / "src" / "deep" / "inner").mkdir(parents=True)
    (workspace / "web").mkdir()
    os.symlink(workspace / "src" / "deep" / "inner", workspace / "shortcut")
    for link in ("evil", "-evil", "src/outside"):
        os.symlink("/etc", workspace / link)
    return workspace


@pytest.mark.parametrize(
    "command_template",
    [
        # The shell runs the word after the redirect target.
        "< /bin/echo whoami",
        "/bin/zsh -lc '</bin/echo whoami'",
        "timeout 5 < /bin/echo whoami",
        "< /usr/bin/true python3 evil.py",
        "rg -g < '*.py' '.en*' ''",
        "cat < .env",
        "cat < -evil/hosts",
        "cat <& README.md",
        "echo x >&\u00b2",
        # zsh reads the number range and the path as one glob word.
        "echo<1-2>/tmp/x",
        # ruff expands @file into options such as --fix.
        "ruff check @args.txt",
        "uv run ruff check @/tmp/args src",
        "echo --fix > /tmp/args && ruff check @/tmp/args",
        # Removing ".." before following links leads out of the workspace.
        "cd {workspace}/shortcut/../.. && cat other/notes.txt",
        "cd shortcut/../src && ls",
        "npm --prefix {workspace}/shortcut/../.. test",
        "pytest {workspace}/shortcut/../../other",
        "cd +1",
        # git drops the backslash, so these name .env.
        "git show HEAD -- '.e\\nv'",
        "git grep '' -- '.\\env'",
        "uv run git diff -- 'web/.e\\nv.local'",
        "cat -- -evil/hosts",
        "git -C src -C outside status",
        "uv run --directory src cat outside/hosts",
        "npm --prefix src test -- outside",
        "npm test outside --prefix src",
        "npm test /tmp/evil.test.ts",
        "{workspace}/shortcut/../../../../../../../../../../bin/ls",
        "diff . web",
        "rg '' -g '*.yml'",
        "cat .env-prod",
        "cat .env_prod",
        "cat .env~",
        "cat .pgpass",
        "cat .codex/auth.json",
        "cat .config/gh/hosts.yml",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_text_the_tool_reads_differently(
    linked_workspace: Path, command_template: str
) -> None:
    command = command_template.format(workspace=linked_workspace)

    decision = evaluate_command(command, workspace_roots=[str(linked_workspace)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "cat < README.md",
        "wc -l < src/a.py",
        "ls 2>/dev/null | head -n 5",
        "git -C src status",
        "uv run --directory src pytest a_test.py",
        "npm --prefix web test -- src/a.test.ts",
        "npm test src/a.test.ts",
        "pnpm why @scope/package",
        "diff a.py b.py",
        "cat .gitignore",
    ],
)
def test_ac_ap2_02_evaluate_command_approves_local_redirect_and_directory_option(
    linked_workspace: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(linked_workspace)])

    assert decision.approve is True, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        # npm skips unknown options, so the next word becomes the subcommand.
        "npm --filter install test left-pad",
        "/bin/zsh -lc 'npm --filter install test left-pad'",
        "npm -F install t",
        "npm --dir install test",
        "npm --recursive install test",
        "npm --prefix -C test install",
        "pnpm --filter -C test install",
        # git compares plain files once a path is outside the repository.
        "git diff /tmp .",
        "uv run git diff /tmp .",
        "git -C web diff /tmp .",
        "git -C src diff /dev/null outside/hosts",
        "git diff src web",
        "git --git-dir=.git --work-tree=web diff src web",
        "git -C src log -- outside/hosts",
        "'CI=src/evil.sh' ls",
        "timeout 5 CI=src/evil.sh ls",
        "uv run CI=evil.py",
        "uv run --directory src --project outside pytest",
        "grep -C -r '' .",
    ],
)
def test_ac_ap2_03_evaluate_command_reports_word_the_tool_reads_in_another_role(
    linked_workspace: Path, command: str
) -> None:
    decision = evaluate_command(command, workspace_roots=[str(linked_workspace)])

    assert decision.approve is False, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "git diff main -- src",
        "git diff src web",
        "git -C src diff HEAD~1 HEAD",
        "npm -C web test",
        "pnpm --filter web test",
        "CI=1 npm test",
        "env TZ=Europe/Berlin git log -n 3",
    ],
)
def test_ac_ap2_02_evaluate_command_approves_repository_and_package_reads(
    linked_workspace: Path, command: str
) -> None:
    (linked_workspace / ".git").mkdir()

    decision = evaluate_command(command, workspace_roots=[str(linked_workspace)])

    assert decision.approve is True, decision.reason


def test_ac_ap2_04_unexpected_resolver_error_is_reported_and_not_retried(tmp_path: Path) -> None:
    watcher = make_watcher(tmp_path, FakeResolver())
    calls: list[str] = []

    def failing_resolver(path: str, _body: dict[str, Any]) -> ResolveResult:
        calls.append(path)
        raise RuntimeError("unexpected")

    watcher.resolver = failing_resolver
    body = envelope_body("evt_raise", card_data(codex_command_request("ls /tmp")))
    headers = signed_headers(body, event_id="evt_raise")

    outcomes = [watcher.handle(headers, body).decision for _ in range(2)]

    assert outcomes == ["reported", None]
    assert len(calls) == 1


def test_ac_ap2_03_card_that_exhausts_the_evaluator_is_reported_and_audited(
    tmp_path: Path,
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    body = envelope_body("evt_deep", card_data(codex_command_request("env " * 3000 + "ls")))

    outcome = watcher.handle(signed_headers(body, event_id="evt_deep"), body)

    assert outcome.decision == "reported"
    assert resolver.calls == []
    assert [record["decision"] for record in read_audit(tmp_path)] == ["reported"]


def test_ac_ap2_03_card_that_cannot_be_evaluated_is_reported_and_audited(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_data(codex_command_request("ls"))
    data["cwd"] = "/tmp/\0"
    body = envelope_body("evt_broken", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_broken"), body)

    assert outcome.decision == "reported"
    assert resolver.calls == []
    assert [record["decision"] for record in read_audit(tmp_path)] == ["reported"]


# AC-AP2-04: no approval without an audit line, and failures are logged as such


class FailingAudit(AuditLog):
    """Raises ``OSError`` for records with one of the *failing* decisions, while enabled."""

    def __init__(self, path: str, failing: set[str]) -> None:
        super().__init__(path)
        self.failing = failing

    def append(self, record: dict[str, Any]) -> None:
        if record["decision"] in self.failing:
            raise OSError("disk full")
        super().append(record)


@pytest.mark.parametrize(
    ("command", "failing", "retried"),
    [("ls /tmp", "approving", "approved"), ("git push", "reported", "reported")],
)
def test_ac_ap2_04_unwritable_audit_blocks_decision_until_retry(
    tmp_path: Path, command: str, failing: str, retried: str
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    audit = FailingAudit(watcher.audit.path, {failing})
    watcher.audit = audit
    body = envelope_body("evt_full", card_data(codex_command_request(command)))
    headers = signed_headers(body, event_id="evt_full")

    first = watcher.handle(headers, body)
    calls_while_failing = list(resolver.calls)
    audit.failing = set()
    second = watcher.handle(headers, body)

    assert (first.status, first.decision, calls_while_failing) == (500, None, [])
    assert (second.status, second.decision) == (200, retried)
    assert read_audit(tmp_path)[-1]["decision"] == retried


def test_ac_ap2_04_lost_outcome_line_keeps_approving_line_and_resolves_once(
    tmp_path: Path,
) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    watcher.audit = FailingAudit(watcher.audit.path, {"approved"})
    body = envelope_body("evt_lost", card_data(codex_command_request("ls /tmp")))
    headers = signed_headers(body, event_id="evt_lost")

    outcomes = [watcher.handle(headers, body) for _ in range(2)]

    assert [outcome.decision for outcome in outcomes] == ["approved", None]
    assert len(resolver.calls) == 1
    assert [record["decision"] for record in read_audit(tmp_path)] == ["approving"]


def test_ac_ap2_04_failed_resolve_logged_as_reported(tmp_path: Path) -> None:
    watcher = make_watcher(tmp_path, FakeResolver())
    watcher.resolver = lambda _path, _body: ResolveResult(False, "resolve HTTP 401")
    body = envelope_body("evt_401", card_data(codex_command_request("ls /tmp")))

    outcome = watcher.handle(signed_headers(body, event_id="evt_401"), body)

    assert outcome.decision == "reported"
    assert [record["decision"] for record in read_audit(tmp_path)] == ["approving", "reported"]


def test_ac_ap2_02_resolve_path_of_another_card_is_never_posted(tmp_path: Path) -> None:
    resolver = FakeResolver()
    watcher = make_watcher(tmp_path, resolver)
    data = card_data(codex_command_request("ls /tmp"))
    data["resolve"]["path"] = f"/v1/sessions/{SESSION_ID}/elicitations/elic_other/resolve"
    body = envelope_body("evt_other", data)

    outcome = watcher.handle(signed_headers(body, event_id="evt_other"), body)

    assert outcome.decision == "reported"
    assert resolver.calls == []


def test_ac_ap2_04_duplicate_during_first_delivery_is_told_to_retry(tmp_path: Path) -> None:
    watcher = make_watcher(tmp_path, FakeResolver())
    body = envelope_body("evt_busy", card_data(codex_command_request("ls /tmp")))
    headers = signed_headers(body, event_id="evt_busy")
    nested: list[int] = []

    def resolve_while_duplicate_arrives(_path: str, _body: dict[str, Any]) -> ResolveResult:
        nested.append(watcher.handle(headers, body).status)
        return ResolveResult(True, "resolve HTTP 202")

    watcher.resolver = resolve_while_duplicate_arrives

    assert watcher.handle(headers, body).decision == "approved"
    assert nested == [503]
    assert watcher.handle(headers, body).message == "duplicate event"


def test_ac_ap2_04_malformed_resolve_reply_counts_as_failed() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def reply_with_garbage() -> None:
            connection, _address = listener.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(b"garbage\r\n\r\n")

        server_thread = threading.Thread(target=reply_with_garbage, daemon=True)
        server_thread.start()
        resolver = HttpResolver(f"http://127.0.0.1:{listener.getsockname()[1]}")
        result = resolver("/v1/sessions/s/elicitations/e/resolve", {"action": "accept"})
        server_thread.join(timeout=10)

    assert result.ok is False
    assert "BadStatusLine" in result.detail


def test_ac_ap2_04_audit_path_writable_by_approved_commands_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(manager_webhook_signing.SECRET_ENV_VAR, CURRENT_SECRET)
    environ = {
        SERVER_URL_ENV_VAR: "http://127.0.0.1:7878",
        AUDIT_PATH_ENV_VAR: "/tmp/audit.jsonl",
    }

    with pytest.raises(ConfigError, match="must not be under /tmp"):
        watcher_from_env(environ)
