"""UI journey: an automation created over ``/mcp`` shows on the Automations page.

AC-AUT-006 (UI part) and AC-AUT-015 (pause/resume display). The automation is
created, paused and resumed through the ``automation_*`` MCP tools with
``confirm`` true; the page must show it, then the paused pill, then no pill.
LLM-free: no run is started.

Set ``OMNIGENT_E2E_SHOT_DIR`` to also save a screenshot per step.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from omnigent.db.utils import builtin_agent_id
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from tests.e2e_ui.scheduled.test_scheduled_tasks_page import _open_automations_page, _row_by_name
from tests.server.chat_testkit import result_json

_VIEWPORTS = [
    pytest.param({"width": 1280, "height": 800}, id="desktop-1280x800"),
    pytest.param({"width": 390, "height": 844}, id="phone-390x844"),
]


def _mcp_tool(base_url: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call one MCP tool and return its parsed result, failing on a tool error."""
    response = httpx.post(
        f"{base_url}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers={"MCP-Protocol-Version": "2025-11-25"},
        timeout=30.0,
    )
    response.raise_for_status()
    result = response.json()["result"]
    assert result.get("isError") is not True, result
    return result_json(result)


def _shot(page: Page, label: str, viewport: dict[str, int]) -> None:
    shot_dir = os.environ.get("OMNIGENT_E2E_SHOT_DIR")
    if shot_dir:
        Path(shot_dir).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(shot_dir) / f"{label}-{viewport['width']}.png"))


@pytest.mark.parametrize("viewport", _VIEWPORTS)
def test_automation_created_over_mcp_shows_paused_and_resumed_on_the_page(
    page: Page, automations_v2_server: str, viewport: dict[str, int]
) -> None:
    """AC-AUT-006 (page) and AC-AUT-015 (display): create, pause, then resume over MCP."""
    page.set_viewport_size(viewport)
    base_url = automations_v2_server
    name = f"MCP visible {viewport['width']}"

    created = _mcp_tool(
        base_url,
        "automation_create",
        {
            "name": name,
            "prompt": "Check the board",
            "rrule": "FREQ=WEEKLY;BYDAY=SU;BYHOUR=20;BYMINUTE=0",
            "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            "timezone": "Europe/Berlin",
            "confirm": True,
        },
    )

    _open_automations_page(page, base_url)
    row = _row_by_name(page, name)
    expect(row).to_be_visible(timeout=30_000)
    expect(row.get_by_test_id("task-paused-pill")).to_have_count(0)
    _shot(page, "created", viewport)

    _mcp_tool(
        base_url,
        "automation_update",
        {"automation_id": created["id"], "pause": True, "confirm": True},
    )
    page.reload()
    expect(_row_by_name(page, name).get_by_test_id("task-paused-pill")).to_be_visible(
        timeout=30_000
    )
    _shot(page, "paused", viewport)

    _mcp_tool(
        base_url,
        "automation_update",
        {"automation_id": created["id"], "resume": True, "confirm": True},
    )
    page.reload()
    expect(_row_by_name(page, name)).to_be_visible(timeout=30_000)
    expect(_row_by_name(page, name).get_by_test_id("task-paused-pill")).to_have_count(0)
    _shot(page, "resumed", viewport)
