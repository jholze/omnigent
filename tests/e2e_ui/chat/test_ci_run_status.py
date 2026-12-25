"""CI runs from a real agent session: the agent types ``omnigent ci run`` into its terminal.

Nothing is injected: the runner's terminal shell runs the real CLI, which finds
the session's own server from the runner environment (a decoy configured server
points elsewhere), reports a real pytest run, and wakes the session at the end.
A gate file holds the suite at 42% with one failure, so the running state can be
asserted and captured. Set ``OMNIGENT_CI_SHOTS_DIR`` to keep screenshots.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import shlex
import sys
import tarfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests._helpers.session import bind_session_runner, post_session_bundle, send_user_text
from tests.e2e_ui.conftest import (
    _TERMINAL_AGENT_NAME,
    _TERMINAL_AGENT_YAML,
    _ensure_runner_online,
    _server_state,
    configure_mock_llm,
    reset_mock_llm,
)

_NAME = "Fork-CI · unit"
_FIRST_FAILURE = "test_resume_after_restart[case-04]"
_SUITE = """\
import pathlib, time
import pytest

GATE = pathlib.Path({gate!r})
FAILING = {{3, 77, 91}}
SKIPPED = {{10, 20, 30, 60}}


@pytest.mark.parametrize("case", range(100), ids=lambda case: f"case-{{case + 1:02d}}")
def test_resume_after_restart(case):
    if case == 42:  # hold the run at 42% until the test opens the gate
        deadline = time.time() + 240
        while not GATE.exists() and time.time() < deadline:
            time.sleep(0.2)
    time.sleep(0.12)
    if case in SKIPPED:
        pytest.skip("needs Postgres")
    assert case not in FAILING, "session did not resume"
"""


def _shot(page: Page, name: str) -> None:
    folder = os.environ.get("OMNIGENT_CI_SHOTS_DIR")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"{name}.png"))


def _open_tool_rows(page: Page) -> None:
    """Open the turn's "Worked for …" fold and its tool group, where the CI row sits."""
    for toggle in (r"^Worked", r"^Called \d+ tools"):
        button = page.get_by_role("button", name=re.compile(toggle)).first
        expect(button).to_be_visible(timeout=15_000)
        if button.get_attribute("aria-expanded") != "true":
            button.click()


def _snapshot(base_url: str, session_id: str) -> dict[str, Any]:
    resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json()


def _run(base_url: str, session_id: str) -> dict[str, Any] | None:
    runs = _snapshot(base_url, session_id)["ci_runs"]
    return runs[-1] if runs else None


@pytest.fixture
def ci_agent_session(
    terminal_agent: str,
    mock_llm_server_url: str,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str, Path]]:
    """A runner-bound terminal-agent session scripted to start the CI suite.

    :returns: ``(base_url, session_id, gate_path)``.
    """
    base_url = terminal_agent
    gate = tmp_path / "gate"
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_sessions.py").write_text(_SUITE.format(gate=str(gate)), encoding="utf-8")
    # The user's configured server is somewhere else; the session's own must win.
    decoy = tmp_path / "decoy-config"
    decoy.mkdir()
    (decoy / "config.yaml").write_text("server: http://127.0.0.1:9\n", encoding="utf-8")
    python = shlex.quote(sys.executable)
    command = (
        f"OMNIGENT_CONFIG_HOME={shlex.quote(str(decoy))} {python} -m omnigent ci run --detach "
        f"--name '{_NAME}' -- {python} -m pytest -q -p no:cacheprovider {shlex.quote(str(suite))}"
    )
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_launch",
                        "name": "sys_terminal_launch",
                        "arguments": json.dumps({"terminal": "zsh", "session": "ci"}),
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "call_id": "call_ci",
                        "name": "sys_terminal_send",
                        "arguments": json.dumps(
                            {"terminal": "zsh", "session": "ci", "text": command}
                        ),
                    }
                ]
            },
            {"text": "The unit suite is running; I will wait for its result."},
        ],
        match="start the unit suite",
    )
    respawned = _ensure_runner_online(base_url, tmp_path_factory)
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as archive,
        tarfile.open(fileobj=archive, mode="w") as tar,
    ):
        data = _TERMINAL_AGENT_YAML.encode()
        info = tarfile.TarInfo(name=f"{_TERMINAL_AGENT_NAME}.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    created = post_session_bundle(
        httpx.post, f"{base_url}/v1/sessions", buffer.getvalue(), timeout=10.0
    )
    created.raise_for_status()
    session_id = created.json()["session_id"]
    bind_session_runner(
        httpx.patch, base_url, session_id, str(_server_state["runner_id"]), timeout=60.0
    )
    try:
        yield base_url, session_id, gate
    finally:
        gate.touch()  # never leave the suite waiting
        httpx.delete(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
        reset_mock_llm(mock_llm_server_url)
        if respawned is not None:
            respawned.terminate()
            respawned.wait(timeout=5)


def test_agent_ci_run_reports_through_the_real_cli(
    page: Page, ci_agent_session: tuple[str, str, Path]
) -> None:
    base_url, session_id, gate = ci_agent_session
    with httpx.Client(base_url=base_url) as client:
        send_user_text(client, session_id=session_id, text="Please start the unit suite.")

    # The CLI found this server from the session's runner, not the decoy config.
    poll_until(lambda: (_run(base_url, session_id) or {}).get("percent") == 42, timeout_s=120)
    held = _run(base_url, session_id)
    assert held is not None
    assert (held["name"], held["status"], held["failed"]) == (_NAME, "running", 1)
    assert held["first_failure"].endswith(_FIRST_FAILURE)
    assert held["total"] == 100 and held["eta_seconds"] is not None

    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{base_url}/c/{session_id}")
    chip = page.get_by_test_id("ci-status-chip")
    expect(chip).to_have_text("CI 42% · 1 test failed", timeout=20_000)
    expect(chip).to_have_class(re.compile(r"text-destructive"))
    _open_tool_rows(page)
    card = page.get_by_test_id("ci-run-card").first
    expect(card).to_be_visible(timeout=15_000)
    expect(card).to_have_attribute("data-connected", "true")
    expect(card.get_by_test_id("ci-status-tag")).to_have_text("42%")
    expect(card.get_by_test_id("ci-first-failure")).to_contain_text(_FIRST_FAILURE)
    expect(card).to_contain_text("left")
    expect(card.get_by_role("button", name="Open log")).to_be_visible()
    card.scroll_into_view_if_needed()
    page.wait_for_timeout(1_000)  # counters and bar settle for the capture
    _shot(page, "desktop-running")

    chip.click()
    popover = page.get_by_test_id("ci-status-popover")
    expect(popover).to_have_attribute("aria-label", "Test runs")
    expect(popover.get_by_test_id("ci-run-card")).to_have_count(1)
    page.wait_for_timeout(400)  # past the popover's enter animation
    _shot(page, "desktop-popover")
    page.keyboard.press("Escape")

    gate.touch()
    poll_until(
        lambda: (_run(base_url, session_id) or {}).get("status") not in (None, "running"),
        timeout_s=120,
    )
    final = _run(base_url, session_id)
    assert final is not None
    assert (final["status"], final["failed"], final["skipped"]) == ("failed", 3, 4)
    expect(chip).to_have_text("CI 3 tests failed", timeout=15_000)

    # --detach woke the agent with the result instead of it polling the log.
    def woken() -> bool:
        resp = httpx.get(f"{base_url}/v1/sessions/{session_id}/items", timeout=10.0)
        resp.raise_for_status()
        return f"[System: CI run {final['run_id']} finished]" in resp.text

    poll_until(woken, timeout_s=60)

    page.set_viewport_size({"width": 390, "height": 844})
    compact = page.get_by_test_id("ci-status-chip-compact")
    expect(compact).to_have_text("3", timeout=15_000)
    _open_tool_rows(page)  # the phone layout renders the transcript afresh
    card = page.get_by_test_id("ci-run-card").first
    expect(card).to_have_attribute("data-status", "failed")
    card.scroll_into_view_if_needed()
    width = page.evaluate("document.documentElement.scrollWidth")
    assert width <= 390, f"phone layout overflows horizontally: {width}px"
    page.wait_for_timeout(800)  # past the sidebar's collapse
    _shot(page, "phone-card")
    compact.click()
    expect(page.get_by_test_id("ci-status-popover")).to_be_visible()
    page.wait_for_timeout(400)
    _shot(page, "phone-popover")
