"""E2E: Usage → Provider health and the skip card of the quota pre-check (AC-018).

A dedicated server runs with a fallback chain over two providers served by the
mock LLM. Real ``omnigent run`` turns go through the OpenAI Agents SDK harness:
session A meets a 402 on the primary and switches, session B skips the primary
before any request. The SPA is then checked at 1440×900 and 390×844, and a
reset in Usage lets the next turn of session B use the primary again.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml
from playwright.sync_api import Browser, Locator, Page, ViewportSize, expect

from tests._helpers.live_server import isolated_local_server, isolated_process_env
from tests.e2e_ui.conftest import _BUILD_OUTPUT, configure_mock_llm, reset_mock_llm

_PRIMARY_MODEL = "quota-precheck-primary"
_RESERVE_MODEL = "quota-precheck-reserve"
_PRIMARY_REPLY = "Answered by the primary provider."
_RESERVE_REPLY = "Answered by the reserve provider."
_VIEWPORTS: dict[str, ViewportSize] = {
    "desktop": {"width": 1440, "height": 900},
    "phone": {"width": 390, "height": 844},
}
_MIN_TAP_PX = 44.0
_BERLIN = ZoneInfo("Europe/Berlin")
_TURN_TIMEOUT_S = 180

# No Codex binary runs here, so its rate-limit report (FR-007) is replayed in the
# server: the first shared failure of a tenant also marks the Codex pool low.
_SERVER_BOOTSTRAP = (
    "from omnigent.server import model_availability as availability\n"
    "_record = availability.ProviderMonitor.record_decision\n"
    "def record_decision(self, tenant, item, now):\n"
    "    self.record_quota(tenant, 'codex', 97, now + 3600, now)\n"
    "    return _record(self, tenant, item, now)\n"
    "availability.ProviderMonitor.record_decision = record_decision\n"
    "from omnigent.cli import main\n"
    "main()\n"
)


def _config(mock_url: str) -> dict[str, Any]:
    def provider(model: str) -> dict[str, Any]:
        return {
            "kind": "key",
            "openai": {
                "api_key": "mock-key",
                "base_url": f"{mock_url}/v1",
                "wire_api": "chat",
                "models": {"default": model},
            },
        }

    return {
        "providers": {
            "primary": provider(_PRIMARY_MODEL) | {"default": True},
            "reserve": provider(_RESERVE_MODEL),
        },
        "fallback": {
            "enabled": True,
            "mode": "enforce",
            "chains": {
                "economy": [
                    {"provider": "primary", "model": _PRIMARY_MODEL},
                    {"provider": "reserve", "model": _RESERVE_MODEL},
                ]
            },
        },
    }


_AGENT_YAML = f"""\
spec_version: 1
name: quota-precheck
description: Quota pre-check browser test agent.
executor:
  type: omnigent
  config:
    harness: openai-agents-sdk
    model: {_PRIMARY_MODEL}
    auth:
      type: provider
      name: primary
prompt: |
  Reply briefly.
"""


@pytest.fixture(scope="module")
def quota_stack(
    built_spa: None, mock_llm_server_url: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[dict[str, Any]]:
    """Yield the server URL, a turn runner and the mock URL; nothing is shared."""
    root = tmp_path_factory.mktemp("quota_precheck_stack")
    config_dir = root / "config"
    config_dir.mkdir()
    config_path = config_dir / "config.yaml"
    config_path.write_text(yaml.safe_dump(_config(mock_llm_server_url)))
    agent_dir = root / "agent"
    agent_dir.mkdir()
    (agent_dir / "config.yaml").write_text(_AGENT_YAML)
    client_home = root / "client-home"
    client_home.mkdir()
    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(
        mock_llm_server_url,
        [{"error": "Insufficient Balance", "status_code": 402}, {"text": _PRIMARY_REPLY}],
        key=_PRIMARY_MODEL,
    )
    configure_mock_llm(mock_llm_server_url, [{"text": _RESERVE_REPLY}] * 4, key=_RESERVE_MODEL)

    with isolated_local_server(
        root / "server",
        bootstrap=_SERVER_BOOTSTRAP,
        env={
            "OMNIGENT_FEATURES": "usage_page",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "OMNIGENT_CONFIG_HOME": str(config_dir),
        },
        extra_args=["-c", str(config_path)],
    ) as base_url:

        def run_turn(prompt: str, resume: str | None = None) -> str:
            """Run one real turn and return its session id."""
            command = [
                sys.executable,
                "-m",
                "omnigent",
                "run",
                str(agent_dir),
                "-p",
                prompt,
                "--server",
                base_url,
                *(("--resume", resume) if resume else ()),
            ]
            env = isolated_process_env(
                client_home,
                {
                    "OMNIGENT_CONFIG_HOME": str(config_dir),
                    "OPENAI_AGENTS_DISABLE_TRACING": "1",
                },
                None,
            )
            result = subprocess.run(
                command,
                env=env,
                capture_output=True,
                text=True,
                timeout=_TURN_TIMEOUT_S,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            output = result.stdout + result.stderr
            match = re.search(r"/c/([0-9a-f]{32})", output)
            assert match, f"omnigent run printed no session (exit {result.returncode}):\n{output}"
            return match[1]

        yield {"base_url": base_url, "run_turn": run_turn, "mock_url": mock_llm_server_url}


def _requests(mock_url: str, model: str) -> int:
    response = httpx.get(f"{mock_url}/mock/requests", params={"key": model}, timeout=5.0)
    response.raise_for_status()
    return len(response.json()["requests"])


def _routing_decisions(base_url: str, session_id: str) -> list[dict[str, Any]]:
    response = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items", params={"limit": 100}, timeout=10.0
    )
    response.raise_for_status()
    return [item for item in response.json()["data"] if item["type"] == "routing_decision"]


def _berlin_clock(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, _BERLIN).strftime("%H:%M")


def _assert_no_horizontal_scroll(page: Page, region: Locator) -> None:
    """Neither the page nor anything in *region* scrolls or is cut off sideways."""
    region_overflow = region.evaluate(
        """(root) => [root, ...root.querySelectorAll('*')]
            .filter((el) => el.scrollWidth > el.clientWidth + 1
              && getComputedStyle(el).overflowX !== 'visible')
            .map((el) => el.tagName + '.' + el.className)
            .concat(root.getBoundingClientRect().right > window.innerWidth + 1 ? ['region'] : [])
        """
    )
    page_overflow = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
    assert region_overflow == [] and not page_overflow, (
        f"horizontal scroll at {page.viewport_size}: {region_overflow}, page={page_overflow}"
    )


def _health_card(page: Page, title: str) -> Locator:
    return page.locator("article").filter(has=page.get_by_text(title, exact=True))


def test_provider_health_and_skip_card_at_desktop_and_phone(
    browser: Browser, quota_stack: dict[str, Any], output_path: str
) -> None:
    """AC-018 Usage shows open, credit, low and Berlin times; the transcript shows the skip."""
    base_url, run_turn, mock_url = (
        quota_stack["base_url"],
        quota_stack["run_turn"],
        quota_stack["mock_url"],
    )
    shots = Path(output_path)
    shots.mkdir(parents=True, exist_ok=True)

    run_turn("Session A: say hello.")
    assert _requests(mock_url, _PRIMARY_MODEL) == 1
    switched = run_turn("Session B: say hello.")
    # FR-001 The new session sends nothing to the known exhausted primary.
    assert _requests(mock_url, _PRIMARY_MODEL) == 1
    assert _requests(mock_url, _RESERVE_MODEL) == 2
    [decision] = _routing_decisions(base_url, switched)
    assert decision["skipped_before_request"] is True and decision["reason"] == "credit"

    usage = httpx.get(f"{base_url}/v1/usage", timeout=10.0).json()["provider_health"]
    rows = {row["provider"]: row for row in usage}
    assert rows["primary"]["state"] == "open" and rows["primary"]["reason"] == "credit"
    assert rows["codex"]["low_until"] is not None

    for name, viewport in _VIEWPORTS.items():
        context = browser.new_context(
            viewport=viewport,
            is_mobile=name == "phone",
            has_touch=name == "phone",
            record_video_dir=os.environ.get("OMNIGENT_E2E_RECORD_DIR"),
        )
        page = context.new_page()
        try:
            page.goto(f"{base_url}/usage")
            expect(page.get_by_role("heading", name="Provider health")).to_be_visible(
                timeout=30_000
            )
            primary = _health_card(page, f"primary / {_PRIMARY_MODEL}")
            expect(primary).to_contain_text("open credit")
            expect(primary).to_contain_text(_berlin_clock(rows["primary"]["open_until"]))
            codex = _health_card(page, "codex / pool codex")
            expect(codex).to_contain_text("· low")
            expect(codex).to_contain_text(_berlin_clock(rows["codex"]["low_until"]))
            reset = primary.get_by_role("button", name="Reset breaker")
            box = reset.bounding_box()
            assert box is not None and box["height"] >= _MIN_TAP_PX, box
            health = page.locator("section").filter(
                has=page.get_by_role("heading", name="Provider health")
            )
            _assert_no_horizontal_scroll(page, health)
            page.screenshot(path=str(shots / f"usage-{name}.png"))
            codex.scroll_into_view_if_needed()
            page.screenshot(path=str(shots / f"usage-low-{name}.png"))

            page.goto(f"{base_url}/c/{switched}")
            skipped = page.get_by_test_id("routing-decision-skipped")
            expect(skipped).to_have_text("· skipped before request · credit", timeout=30_000)
            expect(page.get_by_text(_RESERVE_REPLY)).to_be_visible()
            _assert_no_horizontal_scroll(page, page.get_by_test_id("routing-decision-card"))
            skipped.scroll_into_view_if_needed()
            page.screenshot(path=str(shots / f"transcript-{name}.png"))

            if name == "phone":
                # FR-017 Reset on the phone; the session's next turn tries the primary again.
                page.goto(f"{base_url}/usage")
                primary = _health_card(page, f"primary / {_PRIMARY_MODEL}")
                primary.get_by_role("button", name="Reset breaker").tap()
                expect(primary).to_contain_text("closed", timeout=15_000)
                expect(primary.get_by_role("button", name="Reset breaker")).to_have_count(0)
        finally:
            context.close()

    assert run_turn("Session B again: say hello.", resume=switched) == switched
    assert _requests(mock_url, _PRIMARY_MODEL) == 2
    decisions = _routing_decisions(base_url, switched)
    assert len(decisions) == 1, decisions
