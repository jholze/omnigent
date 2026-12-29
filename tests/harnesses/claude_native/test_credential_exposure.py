"""Claude credentials stay out of command lines, and the login out of ``ps -E``."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

import psutil
import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.runner.resource_registry import (
    CLAUDE_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
)
from omnigent.terminals.registry import TerminalRegistry

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")

_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
_DUMMY_TOKEN = "dummy-subscription-login"
_API_CREDENTIALS = {
    "ANTHROPIC_API_KEY": "dummy-api-key",
    "ANTHROPIC_AUTH_TOKEN": "dummy-auth-token",
    "ANTHROPIC_CUSTOM_HEADERS": "X-Dummy: dummy-header",
}
# Stands in for Claude: resolves the login as the CLI does, then stays running.
_FAKE_CLAUDE = """#!{python}
import json, os, pathlib, time
login = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
descriptor = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR")
if login is None and descriptor is not None:
    login = pathlib.Path("/dev/fd", descriptor).read_text()
names = {names!r}
report = {{"pid": os.getpid(), "login": login, "api": {{n: os.environ.get(n) for n in names}}}}
pathlib.Path({report!r} + ".tmp").write_text(json.dumps(report))
os.replace({report!r} + ".tmp", {report!r})
time.sleep(60)
"""


@dataclass
class _Launch:
    """What Claude received, and where a dummy secret was visible.

    Holds no environment values: a failing assertion would print them.
    """

    login: str | None
    api: dict[str, str | None]
    exposed_in: set[str]
    leftover_files: int


async def _launch_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrapper: list[str] | None,
    secrets: Collection[str],
) -> _Launch:
    """Launch the native Claude terminal through the runner's registry and inspect it."""
    report = tmp_path / "report.json"
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    names = list(_API_CREDENTIALS)
    claude.write_text(_FAKE_CLAUDE.format(python=sys.executable, names=names, report=str(report)))
    claude.chmod(0o700)
    spawned: list[tuple[tuple[str, ...], dict[str, str]]] = []
    create_process = asyncio.create_subprocess_exec

    async def record_process(*argv: str, **options: object) -> asyncio.subprocess.Process:
        environment = options.get("env")
        spawned.append((argv, dict(os.environ if environment is None else environment)))
        return await create_process(*argv, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_process)
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals)
    command, args = (str(claude), []) if wrapper is None else ("env", [*wrapper, str(claude)])
    spec = TerminalEnvSpec(
        command=command,
        args=args,
        os_env=OSEnvSpec(
            type="caller_process", cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none")
        ),
        keep_alive_after_exit=True,
    )
    try:
        await registry.launch_required_terminal(
            "credential-exposure",
            "claude",
            "main",
            spec,
            resource_role=CLAUDE_NATIVE_TERMINAL_ROLE,
        )
        instance = terminals.get("credential-exposure", "claude", "main")
        assert instance is not None
        async with asyncio.timeout(20):
            while not report.exists():
                await asyncio.sleep(0.05)
        server_pid = int(await instance._tmux_output("display-message", "-p", "#{pid}"))
        seen = json.loads(report.read_text())
        server = psutil.Process(server_pid)
        running = [server, *server.children(recursive=True)]
        assert seen["pid"] in {process.pid for process in running}
        files_dir = instance._launch_command_tmpdir
        # ``environ()`` is what ``ps -E`` prints: KERN_PROCARGS2 or /proc/PID/environ.
        places = {
            "spawned argv": [word for argv, _ in spawned for word in argv],
            "spawned environment": [value for _, env in spawned for value in env.values()],
            "running argv": [word for process in running for word in process.cmdline()],
            "running environment": [
                value for process in running for value in process.environ().values()
            ],
        }
        return _Launch(
            login=seen["login"],
            api=seen["api"],
            exposed_in={
                place
                for place, texts in places.items()
                if any(secret in text for text in texts for secret in secrets)
            },
            leftover_files=len([*files_dir.iterdir()]) if files_dir is not None else 0,
        )
    finally:
        await terminals.shutdown()


@pytest.mark.parametrize(
    ("wrapper", "expected_login"),
    [
        pytest.param(None, _DUMMY_TOKEN, id="plain"),
        pytest.param(["-u", "CLAUDECODE"], _DUMMY_TOKEN, id="env-wrapper"),
        pytest.param([f"{_TOKEN}=dummy-wrapper-login"], "dummy-wrapper-login", id="assigned"),
        pytest.param(["-S", f"{_TOKEN}=${{{_TOKEN}}}"], _DUMMY_TOKEN, id="split-expanded"),
        pytest.param(["-u", _TOKEN], None, id="dropped"),
    ],
)
async def test_subscription_login_reaches_claude_without_argv_or_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrapper: list[str] | None,
    expected_login: str | None,
) -> None:
    """Claude gets the login, but no process shows it to ``ps`` or ``ps -E``."""
    monkeypatch.setenv(_TOKEN, _DUMMY_TOKEN)

    launch = await _launch_claude(
        tmp_path, monkeypatch, wrapper, (_DUMMY_TOKEN, "dummy-wrapper-login")
    )

    assert launch.login == expected_login
    assert launch.exposed_in == set()
    assert launch.leftover_files == 0


@pytest.mark.parametrize("source", ["inherited", "wrapper"])
async def test_api_credentials_never_reach_a_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """API credentials keep their environment delivery, and stay out of every argv."""
    wrapper = None
    for name, value in _API_CREDENTIALS.items():
        if source == "inherited":
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    if source == "wrapper":
        wrapper = [f"{name}={value}" for name, value in _API_CREDENTIALS.items()]

    launch = await _launch_claude(tmp_path, monkeypatch, wrapper, _API_CREDENTIALS.values())

    assert launch.api == _API_CREDENTIALS
    assert not launch.exposed_in & {"spawned argv", "running argv"}


def test_unsupported_env_wrapper_cannot_put_the_login_on_the_command_line() -> None:
    """A wrapper the parser cannot rewrite is refused without repeating the value."""
    from omnigent.inner.claude_token_launch import take_claude_token

    with pytest.raises(RuntimeError) as refusal:
        take_claude_token("env", ["--unknown", f"{_TOKEN}={_DUMMY_TOKEN}", "claude"], {})
    assert _DUMMY_TOKEN not in str(refusal.value)
