"""E2E: a runner started from inside an Omnigent session still comes online.

A zygote-forked runner exports ``OMNIGENT_RUNNER_ZYGOTE_HARNESS_FD`` and every
shell it launches inherits it. A runner exec'd from such a shell (a test suite,
a local ``omnigent`` stack) must not wrap that fd number: in a fresh process it
names the asyncio self-pipe, and switching it to blocking mode freezes the
event loop before the tunnel connects, so the runner never reports online.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.runner._zygote import ZYGOTE_HARNESS_FD_ENV_VAR
from tests._helpers.server_runner import server_runner

pytestmark = pytest.mark.posix_only

# fd of the event loop's self-pipe in a freshly exec'd runner; the value a
# session runner leaked into its agent shells.
_SELF_PIPE_FD = "5"


def test_runner_with_inherited_zygote_fd_comes_online(tmp_path: Path) -> None:
    """The runner ignores a zygote fd it inherited across exec and connects.

    :param tmp_path: Root for the isolated server/runner stack.
    """
    with server_runner(tmp_path, health_timeout=45.0) as stack:
        # start_runner waits until the server reports the runner online.
        stack.start_runner(env={ZYGOTE_HARNESS_FD_ENV_VAR: _SELF_PIPE_FD})
