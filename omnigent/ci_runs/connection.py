"""Which server ``omnigent ci run`` reports to, and whether it is reachable.

Inside an agent session the shell's runner names its own server in
``RUNNER_SERVER_URL``; that wins over the user's configured default, which can
point at a different server. Runner credentials are never passed to child
shells, so requests use the CLI's own credentials for that server.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

import httpx

from omnigent.server_rejection import send_waiting_out_rate_limits

SESSION_SERVER_ENV = "RUNNER_SERVER_URL"
NOT_CONNECTED = "NOT CONNECTED"
# A server that keeps failing is given up on, so reports do not stall the run.
MAX_CONSECUTIVE_FAILURES = 3
REQUEST_TIMEOUT = httpx.Timeout(10.0, connect=2.0)
ServerSource = Literal["--server", "session", "config", "local"]


@dataclass(frozen=True)
class ResolvedServer:
    """A server URL and where it came from, e.g. ``("http://127.0.0.1:6767", "session")``."""

    url: str
    source: ServerSource


def resolve_server(
    *,
    explicit: str | None,
    environ: Mapping[str, str],
    in_session: bool,
    configured: Callable[[], str | None],
    local: Callable[[], str | None],
) -> ResolvedServer | None:
    """Pick the server: ``--server``, then the session's own, then config, then a local one.

    :param in_session: Whether the shell belongs to a session; only then is the
        runner's server used, so a stray variable cannot redirect other calls.
    :param configured: Returns the configured default server, if any.
    :param local: Returns a healthy local server, if any.
    """
    if explicit:
        return ResolvedServer(explicit.rstrip("/"), "--server")
    session_url = environ.get(SESSION_SERVER_ENV, "").strip()
    if in_session and session_url:
        return ResolvedServer(session_url.rstrip("/"), "session")
    if url := configured():
        return ResolvedServer(url.rstrip("/"), "config")
    if url := local():
        return ResolvedServer(url.rstrip("/"), "local")
    return None


def _describe(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        hint = " (not signed in: run `omnigent login <server>`)" if code in (401, 403) else ""
        return f"HTTP {code}{hint}"
    return type(exc).__name__


@dataclass
class SessionReporter:
    """Posts one session's events and remembers why reporting failed, if it did."""

    server: ResolvedServer
    session_id: str
    client: httpx.Client
    error: str | None = None
    lost: int = field(default=0)
    failures_in_a_row: int = field(default=0)

    def check(self) -> bool:
        """Read the session once, so a wrong server or missing login shows before the run."""
        try:
            send_waiting_out_rate_limits(
                lambda: self.client.get(f"/v1/sessions/{self.session_id}"), method="GET"
            ).raise_for_status()
        except httpx.HTTPError as exc:
            self.error = _describe(exc)
            # A wrong server or missing login will not fix itself; a timeout might.
            unreachable = isinstance(exc, httpx.HTTPStatusError | httpx.ConnectError)
            self.failures_in_a_row = MAX_CONSECUTIVE_FAILURES if unreachable else 1
            return False
        return True

    def __call__(self, event_type: str, data: dict[str, object]) -> bool:
        if self.failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
            self.lost += 1
            return False
        try:
            send_waiting_out_rate_limits(
                lambda: self.client.post(
                    f"/v1/sessions/{self.session_id}/events",
                    json={"type": event_type, "data": data},
                ),
                method="POST",
            ).raise_for_status()
        except httpx.HTTPError as exc:
            self.lost += 1
            self.failures_in_a_row += 1
            self.error = _describe(exc)
            return False
        # A report that arrives proves the connection, whatever failed before.
        self.failures_in_a_row = 0
        self.error = None
        return True

    @property
    def connected(self) -> bool:
        """Whether every report so far reached the session."""
        return self.error is None

    def warning(self) -> str:
        """The line printed when reports do not reach the session."""
        return (
            f"omnigent ci run: {NOT_CONNECTED} — session {self.session_id} on "
            f"{self.server.url} ({self.server.source}): {self.error}. "
            "The run continues, but the session will not show it."
        )

    def summary_suffix(self) -> str:
        """Appended to the result line when reports were lost."""
        if self.connected:
            return ""
        lost = f", {self.lost} reports lost" if self.lost else ""
        return f" · {NOT_CONNECTED} to {self.server.url} ({self.error}{lost})"


def result_suffix(reporter: SessionReporter | None, session_id: str | None) -> str:
    """What the result line adds about the session connection, if anything."""
    if reporter is not None:
        return reporter.summary_suffix()
    return f" · {NOT_CONNECTED} (no server found)" if session_id is not None else ""
