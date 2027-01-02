"""Claude credentials stay out of command lines, and the login out of ``ps -E``."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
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
expected = {api!r}
scratch = os.environ.get("SCRATCH", "")
report = {{"login": login == {dummy!r}, "absent": login is None,
          "api": {{name: os.environ.get(name) == value for name, value in expected.items()}},
          "expanded": bool(scratch) and scratch != {tmpdir!r}
                      and os.environ.get("CACHE_DIR") == scratch + "/cache",
          "tmpdir": os.environ.get("TMPDIR") == {tmpdir!r}, "clean": "TMUX" not in os.environ}}
pathlib.Path({report!r} + ".tmp").write_text(json.dumps(report))
os.replace({report!r} + ".tmp", {report!r})
time.sleep(60)
"""


@dataclass
class _Launch:
    """What Claude received, and where a dummy secret was visible.

    Holds no environment values: a failing assertion would print them.
    """

    login: bool
    absent: bool
    expanded: bool
    tmpdir: bool
    clean: bool
    api: dict[str, bool]
    exposed_in: set[str]
    leftover_files: int


@pytest.fixture(autouse=True)
def isolate_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (_TOKEN, f"{_TOKEN}_FILE_DESCRIPTOR", *_API_CREDENTIALS):
        monkeypatch.delenv(name, raising=False)


async def _launch_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrapper: list[str] | None,
    secrets: Collection[str],
    *,
    sandbox: str = "none",
    expected_login: str | None = _DUMMY_TOKEN,
) -> _Launch:
    """Launch the native Claude terminal through the runner's registry and inspect it."""
    if shutil.which("tmux") is None:
        pytest.skip("requires a real tmux binary")
    report = tmp_path / "report.json"
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(
        _FAKE_CLAUDE.format(
            python=sys.executable,
            api=_API_CREDENTIALS,
            dummy=expected_login,
            tmpdir=str(tmp_path),
            report=str(report),
        )
    )
    claude.chmod(0o700)
    spawned: list[tuple[tuple[str, ...], dict[str, str]]] = []
    create_process = asyncio.create_subprocess_exec

    async def record_process(*argv: str, **options: object) -> asyncio.subprocess.Process:
        environment = options.get("env")
        spawned.append((argv, dict(os.environ if environment is None else environment)))
        return await create_process(*argv, **options)

    run = subprocess.run

    def record_run(argv: list[str], **options: object) -> subprocess.CompletedProcess:
        environment = options.get("env")
        spawned.append((tuple(argv), dict(os.environ if environment is None else environment)))
        return run(argv, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_process)
    monkeypatch.setattr(subprocess, "run", record_run)
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals)
    target = str(claude) if sandbox == "none" else claude.name
    command, args = (str(claude), []) if wrapper is None else ("env", [*wrapper, target])
    spec = TerminalEnvSpec(
        command=command,
        args=args,
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(
                type=sandbox, write_paths=[str(tmp_path)], env_passthrough=[_TOKEN]
            ),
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
        assert any(str(claude) in process.cmdline() for process in running)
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
            absent=seen["absent"],
            expanded=seen["expanded"],
            tmpdir=seen["tmpdir"],
            clean=seen["clean"],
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
        pytest.param(
            [f"{_TOKEN}=dummy-wrapper-login", "env", "-u", _TOKEN], None, id="nested-unset"
        ),
        pytest.param([f"{_TOKEN}=dummy-wrapper-login", "env", "-i"], None, id="nested-clear"),
        pytest.param(["-u", f"{_TOKEN}_FILE_DESCRIPTOR"], _DUMMY_TOKEN, id="descriptor"),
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
        tmp_path,
        monkeypatch,
        wrapper,
        (_DUMMY_TOKEN, "dummy-wrapper-login"),
        expected_login=expected_login,
    )

    assert launch.login
    assert launch.absent == (expected_login is None)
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

    if source == "wrapper":
        wrapper = [f"{name}={value}" for name, value in _API_CREDENTIALS.items()]

    launch = await _launch_claude(tmp_path, monkeypatch, wrapper, _API_CREDENTIALS.values())

    assert all(launch.api.values())
    assert not launch.exposed_in & {"spawned argv", "running argv"}


async def test_sandboxed_env_wrapper_still_picks_claude_from_its_own_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Moving credentials out of the wrapper does not start another ``claude``."""
    sandbox, tool = (
        ("darwin_seatbelt", "sandbox-exec")
        if sys.platform == "darwin"
        else ("linux_bwrap", "bwrap")
    )
    if shutil.which(tool) is None:
        pytest.skip(f"requires {tool}")
    monkeypatch.setenv(_TOKEN, _DUMMY_TOKEN)
    other = tmp_path / "other" / "claude"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\nexit 9\n")
    other.chmod(0o700)
    monkeypatch.setenv("PATH", f"{other.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("TMPDIR", raising=False)
    wrapper = [
        "-S",
        "-i SCRATCH=${TMPDIR} CACHE_DIR=${TMPDIR}/cache",
        f"{_TOKEN}={_DUMMY_TOKEN}",
        f"TMPDIR={tmp_path}",
        f"PATH={tmp_path / 'bin'}",
        "ANTHROPIC_API_KEY=dummy-api-key",
    ]

    launch = await _launch_claude(tmp_path, monkeypatch, wrapper, (_DUMMY_TOKEN,), sandbox=sandbox)

    assert launch.login and launch.tmpdir and launch.clean and launch.expanded
    assert launch.api["ANTHROPIC_API_KEY"]
    assert launch.exposed_in == set()


async def test_message_delivery_and_attach_clients_do_not_inherit_the_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every tmux client started for a running pane leaves the login out."""
    from omnigent.harnesses.claude_native import bridge, main

    # Records each client's operation and which of the two variables it inherited.
    log = tmp_path / "clients"
    stub = tmp_path / "stub" / "tmux"
    stub.parent.mkdir()
    stub.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "while args[0] in ('-S', '-f'): del args[:2]\n"
        f"leaked = any({_DUMMY_TOKEN!r} in value for value in os.environ.values())\n"
        f"with open({str(log)!r}, 'a') as stream:\n"
        "    print(args[0], 'login' if leaked else '', "
        "'tmux' if 'TMUX' in os.environ else '', file=stream)\n"
        "print('80 10 latest')\n"
    )
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv(_TOKEN, _DUMMY_TOKEN)
    monkeypatch.setenv("ARBITRARY_ALIAS", f"Bearer {_DUMMY_TOKEN}")
    monkeypatch.setenv("TMUX", "/fixture/outer,1,0")
    socket = tmp_path / "tmux.sock"

    with bridge._usable_composer_height(str(socket), "main") as grew:
        assert grew
    bridge._claude_pane_state(str(socket), "main")
    bridge._capture_pane(str(socket), "main")
    await main._attach_direct_tmux(socket, "main")

    clients = [line.split() for line in log.read_text().splitlines()]
    assert {client[0] for client in clients} >= {
        "display-message",
        "resize-window",
        "capture-pane",
        "attach",
    }
    assert [client[0] for client in clients if "login" in client] == []
    assert ["attach"] in clients


@pytest.mark.parametrize("name", [_TOKEN, *_API_CREDENTIALS])
def test_unsupported_env_wrapper_cannot_put_a_credential_on_the_command_line(name: str) -> None:
    """A wrapper the parser cannot rewrite is refused without repeating the value."""
    from omnigent.inner.claude_token_launch import take_claude_token

    with pytest.raises(RuntimeError) as refusal:
        take_claude_token("env", ["-v", f"{name}={_DUMMY_TOKEN}", "claude"], {})
    assert _DUMMY_TOKEN not in str(refusal.value)


@pytest.mark.parametrize(
    "operand",
    [
        "claude --model=${CLAUDE_CODE_OAUTH_TOKEN}",
        "ANTHROPIC_AUTH_TOKEN=${CLAUDE_CODE_OAUTH_TOKEN} claude",
    ],
)
def test_reject_token_expansion_into_visible_channels(operand: str) -> None:
    from omnigent.inner.claude_token_launch import take_claude_token

    with pytest.raises(RuntimeError) as refusal:
        take_claude_token(
            "/usr/bin/env", ["-S", f"{_TOKEN}=${{{_TOKEN}}} {operand}"], {_TOKEN: _DUMMY_TOKEN}
        )
    assert _DUMMY_TOKEN not in str(refusal.value)


def test_opaque_wrapper_cannot_restore_an_unset_login() -> None:
    from omnigent.inner.claude_token_launch import take_claude_token

    with pytest.raises(RuntimeError):
        take_claude_token("env", ["-v", "-u", _TOKEN, "claude"], {_TOKEN: _DUMMY_TOKEN})


def test_short_api_placeholder_does_not_block_executable_path() -> None:
    from omnigent.inner.claude_token_launch import take_claude_token

    path = "/usr/local/bin/claude"
    assert take_claude_token(path, [], {"ANTHROPIC_API_KEY": "local"}).command == path


@pytest.mark.parametrize(
    ("name", "value", "argument"),
    [
        ("ANTHROPIC_API_KEY", "local", "/Users/example/.local/share/omnigent/mcp.json"),
        ("ANTHROPIC_API_KEY", "local", "--setting-sources=user,project,local"),
        ("ANTHROPIC_API_KEY", "local", '{"scope": "local"}'),
        ("ANTHROPIC_AUTH_TOKEN", "ollama", "Compare the ollama models with the local ones."),
        ("ANTHROPIC_AUTH_TOKEN", "ollama", "MODEL_DIR=/opt/ollama/models"),
        ("ANTHROPIC_AUTH_TOKEN", "ollama", "TOKEN=ollama-example"),
    ],
)
def test_short_api_placeholder_may_be_part_of_an_argument(
    name: str, value: str, argument: str
) -> None:
    from omnigent.inner.claude_token_launch import take_claude_token

    args = ["--append-system-prompt", argument]
    assert take_claude_token("claude", args, {name: value}).args == args


@pytest.mark.parametrize("value", ["local", "a.b+c", _DUMMY_TOKEN])
@pytest.mark.parametrize(
    "form",
    [
        "{}",
        "ANTHROPIC_API_KEY={}",
        "GATEWAY='{}'",
        "run with GATEWAY={} now",
        "--api-key={}",
        '{{"env": {{"ANTHROPIC_API_KEY": "{}"}}}}',
        r'{{"command": "echo \"token\": \"{}\""}}',
        "x-api-key: {}",
        "Authorization: Bearer {}",
    ],
)
def test_api_credential_in_an_argument_is_refused_at_any_length(form: str, value: str) -> None:
    from omnigent.inner.claude_token_launch import take_claude_token

    with pytest.raises(RuntimeError) as refusal:
        take_claude_token("claude", [form.format(value)], {"ANTHROPIC_API_KEY": value})
    assert value not in str(refusal.value)


@pytest.mark.parametrize("length", [15, 16])
def test_api_credential_of_ordinary_length_is_refused_inside_a_word(length: int) -> None:
    from omnigent.inner.claude_token_launch import take_claude_token

    value = "k" * length
    args = [f"/tmp/x{value}x/file"]
    if length < 16:
        assert take_claude_token("claude", args, {"ANTHROPIC_API_KEY": value}).args == args
    else:
        with pytest.raises(RuntimeError, match="expose a credential"):
            take_claude_token("claude", args, {"ANTHROPIC_API_KEY": value})


def test_short_login_token_is_still_refused_inside_a_word() -> None:
    from omnigent.inner.claude_token_launch import take_claude_token

    with pytest.raises(RuntimeError, match="expose a credential"):
        take_claude_token("claude", ["/Users/example/.local/share"], {_TOKEN: "local"})


async def test_custom_launcher_forwards_login_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = tmp_path / "launcher"
    launcher.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        f"descriptor = int(os.environ['{_TOKEN}_FILE_DESCRIPTOR'])\n"
        "sys.exit(subprocess.run(sys.argv[1:], pass_fds=(descriptor,)).returncode)\n"
    )
    launcher.chmod(0o700)
    monkeypatch.setenv(_TOKEN, _DUMMY_TOKEN)
    launch = await _launch_claude(tmp_path, monkeypatch, [str(launcher)], (_DUMMY_TOKEN,))
    assert launch.login and not launch.exposed_in
