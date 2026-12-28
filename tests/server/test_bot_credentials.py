"""The 0600 files that carry bot secrets between the server and its machine."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from omnigent.server.bot_credentials import (
    CredentialsError,
    read_callback_auth,
    require_private_directory,
    write_credentials,
)


def test_credentials_are_private_and_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "bot.credentials"
    write_credentials(path, {"token": "first"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        write_credentials(path, {"token": "second"})
    assert json.loads(path.read_text()) == {"token": "first"}


def test_no_one_else_may_write_to_the_directory(tmp_path: Path) -> None:
    created = tmp_path / "bots"
    require_private_directory(created)
    assert stat.S_IMODE(created.stat().st_mode) == 0o700
    created.chmod(0o770)
    with pytest.raises(CredentialsError):
        require_private_directory(created)


def test_callback_auth_must_be_a_private_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "bot.callback-auth"
    assert read_callback_auth(path) is None
    real = tmp_path / "real"
    real.write_text(json.dumps({"callback_url": "https://bot.example.com", "callback_auth": "v"}))
    real.chmod(0o600)
    path.symlink_to(real)
    with pytest.raises(CredentialsError):
        read_callback_auth(path)
    assert read_callback_auth(real) == ("https://bot.example.com", "v")
    real.chmod(0o644)
    with pytest.raises(CredentialsError):
        read_callback_auth(real)
    real.chmod(0o600)
    for malformed in ("v", "[]", '{"callback_auth": "v"}', "x" * 5000):
        real.write_text(malformed)
        with pytest.raises(CredentialsError):
            read_callback_auth(real)
