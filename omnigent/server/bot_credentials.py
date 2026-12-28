"""Host-local files that hand secrets to and from a bot's host.

The token and signing secrets of a new agent account go into
``<directory>/<handle>.credentials``; a routine's Bearer value comes in through
``<directory>/<handle>.callback-auth``. Both are 0600 and only named by the
handle, so no caller chooses a path and no secret passes through a tool result.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

DEFAULT_DIRECTORY = "~/.local/share/omnigent-bots"
_MAX_CALLBACK_AUTH_FILE_BYTES = 4096


class CredentialsError(Exception):
    """A credentials file or directory that cannot be used. Never names a secret."""


def credentials_path(directory: Path, handle: str) -> Path:
    """Where the credentials of *handle* are written."""
    return directory / f"{handle}.credentials"


def callback_auth_path(directory: Path, handle: str) -> Path:
    """Where the host leaves the Bearer value of *handle*'s routine callback."""
    return directory / f"{handle}.callback-auth"


def write_credentials(path: Path, payload: dict[str, Any]) -> None:
    """Write *payload* into a new 0600 file. An existing file is never replaced."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def require_private_directory(directory: Path) -> None:
    """Create *directory* if needed and refuse one that others may write to.

    :raises CredentialsError: When it cannot hold secrets.
    """
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.stat()
    except OSError as exc:
        raise CredentialsError(f"cannot use {directory}: {exc.strerror}") from None
    if not stat.S_ISDIR(info.st_mode) or _foreign(info) or info.st_mode & 0o022:
        raise CredentialsError(
            f"{directory} must belong to the server's user, writable by no one else"
        )
    if not os.access(directory, os.W_OK | os.X_OK):
        raise CredentialsError(f"{directory} is not writable")


def read_callback_auth(path: Path) -> tuple[str, str] | None:
    """Return the callback URL and Bearer value left in *path*, ``None`` without a file.

    The file has the JSON body of ``PATCH .../callback-auth``. Its URL is the only
    one the value may be sent to, so a bot cannot redirect it.

    :raises CredentialsError: When the file is a link, not private, or malformed.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CredentialsError(f"cannot read {path}: {exc.strerror}") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or _foreign(info) or info.st_mode & 0o077:
            raise CredentialsError(f"{path} must be a regular 0600 file of the server's user")
        raw = handle.read(_MAX_CALLBACK_AUTH_FILE_BYTES + 1)
    if len(raw) > _MAX_CALLBACK_AUTH_FILE_BYTES:
        raise CredentialsError(f"{path} is too large")
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    url, auth = (
        (body.get("callback_url"), body.get("callback_auth"))
        if isinstance(body, dict)
        else (None, None)
    )
    if not isinstance(url, str) or not isinstance(auth, str):
        raise CredentialsError(f"{path} must be JSON with callback_url and callback_auth")
    return url, auth


def _foreign(info: os.stat_result) -> bool:
    """Whether another user owns the file (not checked where there are no user ids)."""
    current = getattr(os, "geteuid", None)
    return current is not None and info.st_uid != current()
