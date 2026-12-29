"""Start Claude with its subscription token in a pipe instead of the environment.

``ps -E`` shows the environment a process was exec'd with, so the token must not
be there. tmux closes inherited descriptors, so the parent leaves the token in an
owner-only file; this pane process reads it once, deletes it, and execs the
command with ``CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`` naming a drained-once pipe.

Runs as ``python -I -S _claude_token_exec.py PAYLOAD COMMAND [ARG...]`` before any
sandbox starts. Standard library only.
"""

from __future__ import annotations

import json
import os
import stat
import sys

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
TOKEN_DESCRIPTOR_ENV = "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
# Smaller than every supported platform's pipe buffer, so the write cannot block.
MAX_TOKEN_BYTES = 8 * 1024


def _consume_payload(path: str) -> dict[str, object]:
    """Read and delete the owner-only payload file."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, encoding="utf-8") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("payload must be an owner-only file")
        os.unlink(path)
        payload = json.load(source)
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    return payload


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
    payload_path, *command = argv
    try:
        payload = _consume_payload(payload_path)
        environment = _target_environment(payload.get("environment"))
        token = payload.get("token")
        if isinstance(token, str):
            # A shell startup file can export the token again inside the pane.
            environment.pop(TOKEN_ENV, None)
            environment[TOKEN_DESCRIPTOR_ENV] = str(_token_descriptor(token))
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
