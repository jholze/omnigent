"""Start Claude with its subscription token in a pipe instead of the environment.

``ps -E`` shows the environment a process was exec'd with, so the token must not
be there. tmux closes inherited descriptors, so the parent leaves the token in an
owner-only file; this pane process reads it once, deletes it, and execs the
command with ``CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`` naming a drained-once pipe.

Runs as ``python -I -S _claude_token_exec.py PAYLOAD COMMAND [ARG...]`` before any
sandbox starts. The standalone path uses only the standard library.

Custom launchers must exec Claude directly or forward the descriptor named by
CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR, e.g. subprocess.run(..., pass_fds=(fd,)).
Do not read it in the wrapper: the pipe can only be consumed once.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys

PAYLOAD_DESCRIPTOR_ENV = "OMNIGENT_CLAUDE_PAYLOAD_FD"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
TOKEN_DESCRIPTOR_ENV = "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
# Smaller than every supported platform's pipe buffer, so the write cannot block.
MAX_TOKEN_BYTES = 8 * 1024


def _open_payload(path: str) -> int:
    """Unlink the private file before crossing the sandbox boundary."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("payload must be an owner-only file")
        os.unlink(path)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def prepare_target(descriptor: int, command: list[str]) -> tuple[dict[str, str], tuple[int, ...]]:
    """Restore private operands and install the login after all environment changes."""
    info = os.fstat(descriptor)
    if (
        descriptor < 3
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise OSError("invalid private launcher descriptor")
    with os.fdopen(descriptor, encoding="utf-8") as source:
        payload = json.load(source)
    if "wrapper_args" in payload:
        # Only the in-package sandbox launcher receives deferred split strings.
        from omnigent.inner.claude_token_launch import take_claude_token

        source_env = dict(os.environ)
        if payload["token"]:
            source_env[TOKEN_ENV] = payload["token"]
        launch = take_claude_token("env", payload["wrapper_args"], source_env)
        if not launch.payload or "args" not in launch.payload:
            raise RuntimeError("Cannot safely expand the sandboxed Claude wrapper.")
        payload = launch.payload
    command.extend(payload.get("args", []))
    environment = _target_environment(payload.get("environment"))
    environment.pop(TOKEN_ENV, None)
    token = payload.get("token")
    if not token:
        return environment, ()
    pipe = _token_descriptor(token)
    environment[TOKEN_DESCRIPTOR_ENV] = str(pipe)
    return environment, (pipe,)


def _target_environment(changes: object) -> dict[str, str]:
    """Apply the ``env`` wrapper operations the parent took off the command line."""
    environment = dict(os.environ)
    if not isinstance(changes, dict):
        return environment
    if not changes["inherit"]:
        environment.clear()
    for name in changes["unset"]:
        environment.pop(name, None)
    for name, value in changes["variables"].items():
        environment[name] = value
    return environment


def _token_descriptor(token: str) -> int:
    """Return an inheritable pipe that yields *token* once, then end of file."""
    data = token.encode()
    if len(data) > MAX_TOKEN_BYTES:
        raise ValueError("token is too long")
    read_end, write_end = os.pipe()
    os.write(write_end, data)
    os.close(write_end)
    os.set_inheritable(read_end, True)
    return read_end


def main(argv: list[str]) -> int:
    """Exec the command in *argv*; return an exit status only when that fails."""
    sandboxed = argv[0] == "--sandboxed"
    payload_path, *command = argv[1:] if sandboxed else argv
    try:
        descriptor = _open_payload(payload_path)
        if sandboxed:
            os.set_inheritable(descriptor, True)
            environment = dict(os.environ)
            environment.pop(TOKEN_ENV, None)
            environment[PAYLOAD_DESCRIPTOR_ENV] = str(descriptor)
        else:
            # Resolve env itself before applying its PATH assignment.
            if command[0] == "env":
                executable = shutil.which("env")
                if executable is None:
                    raise FileNotFoundError("env")
                command[0] = executable
            environment, _ = prepare_target(descriptor, command)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # Only the type: decoding errors can quote the payload.
        print(f"Cannot hand Claude its login: {type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        os.execvpe(command[0], command, environment)
    except OSError as exc:
        print(f"{command[0]}: {exc.strerror}", file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
