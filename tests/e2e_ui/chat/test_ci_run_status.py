"""CI runs in a session: the shell row becomes a live card, the composer gets a chip.

Drives the real ``ci_run`` events route that ``omnigent ci run`` posts to, on
desktop and phone viewports. Set ``OMNIGENT_CI_SHOTS_DIR`` to keep screenshots.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import Page, expect

_RUN_ID = "ci_e2e0001"
_NAME = "Fork-CI · unit"
_COMMAND = f'omnigent ci run --detach --name "{_NAME}" -- uv run pytest -n 8 tests/unit'


def _post(base_url: str, session_id: str, event_type: str, data: dict[str, Any]) -> None:
    resp = httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={"type": event_type, "data": data},
        timeout=10.0,
    )
    resp.raise_for_status()


def _report(base_url: str, session_id: str, **fields: Any) -> None:
    now = time.time()
    run = {
        "run_id": _RUN_ID,
        "name": _NAME,
        "status": "running",
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "total": 2950,
        "started_at": now - 754,
        "updated_at": now,
        "log_path": f"/tmp/omnigent-ci/{_RUN_ID}.log",
        **fields,
    }
    _post(base_url, session_id, "ci_run", run)


def _seed_turn(base_url: str, session_id: str) -> None:
    """A live turn whose agent started the suite in the background."""
    response_id = "resp_ci_1"
    _post(
        base_url,
        session_id,
        "external_session_status",
        {"status": "running", "response_id": response_id},
    )
    item = {"response_id": response_id}
    _post(
        base_url,
        session_id,
        "external_conversation_item",
        {
            **item,
            "item_type": "function_call",
            "item_data": {
                "agent": "claude-native-ui",
                "name": "Bash",
                "arguments": json.dumps({"command": _COMMAND}),
                "call_id": "call_ci_1",
            },
        },
    )
    _post(
        base_url,
        session_id,
        "external_conversation_item",
        {
            **item,
            "item_type": "function_call_output",
            "item_data": {
                "call_id": "call_ci_1",
                "output": f"Started CI run {_RUN_ID} ({_NAME}) in the background. "
                f"Log: /tmp/omnigent-ci/{_RUN_ID}.log.",
            },
        },
    )


def _shot(page: Page, name: str) -> None:
    folder = os.environ.get("OMNIGENT_CI_SHOTS_DIR")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"{name}.png"))


def test_ci_run_card_and_chip_follow_the_run(page: Page, seeded_session: tuple[str, str]) -> None:
    base_url, session_id = seeded_session
    page.set_viewport_size({"width": 1280, "height": 800})
    _seed_turn(base_url, session_id)
    _report(base_url, session_id, percent=18, passed=520, skipped=11, eta_seconds=3400)
    page.goto(f"{base_url}/c/{session_id}")

    card = page.get_by_test_id("ci-run-card").first
    expect(card).to_be_visible(timeout=20_000)
    expect(card).to_contain_text(_NAME)
    chip = page.get_by_test_id("ci-status-chip")
    expect(chip).to_have_text("CI 18% · 0 failed", timeout=15_000)

    # Progress arrives live, and the first failure turns everything red at once.
    _report(
        base_url,
        session_id,
        percent=42,
        passed=1201,
        failed=1,
        skipped=12,
        eta_seconds=1040,
        first_failure="tests/unit/test_sessions.py::test_resume_after_restart",
    )
    expect(chip).to_have_text("CI 42% · 1 failed", timeout=15_000)
    expect(chip).to_have_attribute("data-state-ci", "running")
    expect(chip).to_have_class(re.compile(r"text-destructive"))
    failure = card.get_by_test_id("ci-first-failure")
    expect(failure).to_contain_text("test_resume_after_restart")
    expect(card.get_by_test_id("ci-count-failed")).to_contain_text("1")
    page.wait_for_timeout(1_200)  # let the counters settle for the screenshot
    _shot(page, "desktop-running")

    chip.click()
    popover = page.get_by_test_id("ci-status-popover")
    expect(popover).to_be_visible()
    expect(popover.get_by_test_id("ci-run-card")).to_have_count(1)
    page.wait_for_timeout(400)
    _shot(page, "desktop-popover")
    page.keyboard.press("Escape")

    _report(
        base_url,
        session_id,
        status="failed",
        percent=100,
        passed=2933,
        failed=3,
        skipped=14,
        exit_code=1,
        finished_at=time.time(),
        first_failure="tests/unit/test_sessions.py::test_resume_after_restart",
    )
    expect(chip).to_have_text("CI 3 failed", timeout=15_000)
    expect(card).to_have_attribute("data-status", "failed")
    expect(card.get_by_test_id("ci-status-tag")).to_have_attribute("data-kind", "failed")

    # Phone: the bar is hidden, so a compact dial sits in the header.
    page.set_viewport_size({"width": 390, "height": 844})
    compact = page.get_by_test_id("ci-status-chip-compact")
    expect(compact).to_be_visible(timeout=15_000)
    expect(compact).to_have_text("3")
    expect(card).to_be_visible()
    card.scroll_into_view_if_needed()
    width = page.evaluate("document.documentElement.scrollWidth")
    assert width <= 390, f"phone layout overflows horizontally: {width}px"
    page.wait_for_timeout(800)  # past the sidebar's collapse and the counters' flash
    _shot(page, "phone-card")
    compact.click()
    expect(page.get_by_test_id("ci-status-popover")).to_be_visible()
    page.wait_for_timeout(400)  # past the popover's enter animation
    _shot(page, "phone-popover")
