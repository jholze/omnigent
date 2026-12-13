"""Which server ``omnigent ci run`` reports to, and how a failed connection reads."""

from __future__ import annotations

import httpx
import pytest

from omnigent.ci_runs.connection import ResolvedServer, SessionReporter, resolve_server


def _resolve(
    *,
    explicit: str | None = None,
    env: dict[str, str] | None = None,
    in_session: bool = True,
    configured: str | None = "http://configured",
    local: str | None = "http://local",
) -> ResolvedServer | None:
    return resolve_server(
        explicit=explicit,
        environ=env or {},
        in_session=in_session,
        configured=lambda: configured,
        local=lambda: local,
    )


SESSION = {"RUNNER_SERVER_URL": "http://127.0.0.1:6000/"}


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"explicit": "http://flag/", "env": SESSION}, ResolvedServer("http://flag", "--server")),
        ({"env": SESSION}, ResolvedServer("http://127.0.0.1:6000", "session")),
        ({"env": SESSION, "in_session": False}, ResolvedServer("http://configured", "config")),
        ({"env": {"RUNNER_SERVER_URL": " "}}, ResolvedServer("http://configured", "config")),
        ({"configured": None}, ResolvedServer("http://local", "local")),
        ({"configured": None, "local": None}, None),
    ],
)
def test_resolve_server_order(kwargs: dict[str, object], expected: ResolvedServer | None) -> None:
    assert _resolve(**kwargs) == expected  # type: ignore[arg-type]


def _reporter(answer: httpx.Response | Exception) -> SessionReporter:
    def handle(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    client = httpx.Client(base_url="http://s.example", transport=httpx.MockTransport(handle))
    return SessionReporter(ResolvedServer("http://s.example", "session"), "s1", client)


def test_connected_reporter_has_no_warning_suffix() -> None:
    reporter = _reporter(httpx.Response(200, json={}))
    assert reporter.check() and reporter("ci_run", {})
    assert reporter.connected and reporter.summary_suffix() == ""


def test_unauthorized_session_explains_how_to_sign_in() -> None:
    reporter = _reporter(httpx.Response(401))
    assert not reporter.check()
    assert reporter.warning() == (
        "omnigent ci run: NOT CONNECTED — session s1 on http://s.example (session): "
        "HTTP 401 (not signed in: run `omnigent login <server>`). "
        "The run continues, but the session will not show it."
    )


def test_lost_reports_are_counted_in_the_result_line() -> None:
    reporter = _reporter(httpx.ConnectError("refused"))
    assert not reporter("ci_run", {}) and not reporter("ci_run", {})
    assert (
        reporter.summary_suffix()
        == " · NOT CONNECTED to http://s.example (ConnectError, 2 reports lost)"
    )
