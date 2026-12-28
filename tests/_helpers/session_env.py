"""Drop the per-process context an Omnigent session stamps on its agent shell.

A test run started from inside a session inherits the launching runner's
identity, zygote fds, log file and terminal ids. Servers and runners the
suite starts must not adopt them. Stdlib-only: ``tests/conftest.py`` calls it
before any Omnigent module is imported.
"""

from __future__ import annotations

from collections.abc import MutableMapping

INHERITED_SESSION_ENV_PREFIXES: tuple[str, ...] = ("OMNIGENT_RUNNER_", "OMNIGENT_TERMINAL_")
INHERITED_SESSION_ENV_NAMES: frozenset[str] = frozenset(
    {
        "OMNIGENT",
        "OMNIGENT_CLIENT_COMPONENT",
        "OMNIGENT_CLIENT_SURFACE",
        "OMNIGENT_EXECUTION_SOURCE",
        "OMNIGENT_PROCESS_LOG_FILE",
        "OMNIGENT_USER_ID",
    }
)


def is_inherited_session_env(name: str) -> bool:
    """Return whether *name* is session context a launched process must not reuse."""
    return name in INHERITED_SESSION_ENV_NAMES or name.startswith(INHERITED_SESSION_ENV_PREFIXES)


def drop_inherited_session_env(environ: MutableMapping[str, str]) -> list[str]:
    """Remove inherited session context from *environ* in place.

    :param environ: Environment to scrub, normally ``os.environ``.
    :returns: The removed names, sorted (never their values).
    """
    removed = sorted(name for name in environ if is_inherited_session_env(name))
    for name in removed:
        del environ[name]
    return removed
