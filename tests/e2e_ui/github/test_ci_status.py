"""E2E: where the GitHub Actions strip and overview sit, from stubbed responses.

The states and texts are covered by the component tests. Only a browser lays the page out,
so this checks the pinned strip against the header, composer and page width at desktop and
phone size, and that its details and the overview open from the keyboard.
"""

from __future__ import annotations

import re
import time
from typing import Any

import pytest
from playwright.sync_api import Page, Route, expect

_PR_URL = "https://github.com/example-org/example-repo/pull/7"
_NAMES = ("Python lint", "Pytest (SQLite, Linux)", "Web tests", "Type check", "E2E (non-blocking)")


def _commit(now: float) -> dict[str, Any]:
    checks = [
        {
            "id": index + 1,
            "name": name,
            "workflow": "CI",
            "state": "failed" if index == 1 else "running" if index == 2 else "passed",
            "required": "non-blocking" not in name,
            "runner": f"runner-{index}",
            "started_at": now - 300,
            "completed_at": None if index == 2 else now - 60,
            "url": f"{_PR_URL}/checks",
            "failed_step": "Run pytest" if index == 1 else None,
        }
        for index, name in enumerate(_NAMES)
    ]
    return {
        "sha": "b" * 40,
        "superseded_by": None,
        "state": "failed",
        "active": True,
        "counts": {"passed": 3, "failed": 1, "running": 1, "queued": 0},
        "required": {"passed": 2, "total": 4},
        "missing_required": [],
        "failing": [_NAMES[1]],
        "started_at": now - 300,
        "completed_at": None,
        "expected_at": now + 300,
        "runs": [
            {
                "id": 1,
                "name": "CI",
                "url": f"{_PR_URL}/checks",
                "state": "failed",
                "started_at": now - 300,
                "completed_at": None,
                "checks": checks,
            }
        ],
    }


def _stub_ci(page: Page) -> None:
    def info(route: Route) -> None:
        response = route.fetch()
        body = response.json()
        body["features"] = {**(body.get("features") or {}), "ci_status": True}
        route.fulfill(response=response, json=body)

    def fresh() -> dict[str, Any]:
        now = time.time()
        return {"updated_at": now, "server_time": now, "stale": False, "error": None}

    def session_ci(route: Route) -> None:
        pull_request = {"number": 7, "title": "Add it", "url": _PR_URL, "state": "OPEN"}
        route.fulfill(
            json={
                "repository": "example-org/example-repo",
                "branch": "feature",
                "pr": pull_request,
                "commits": [_commit(time.time())],
                **fresh(),
            }
        )

    def overview(route: Route) -> None:
        totals = {"active_runs": 1, "busy_runners": 1, "queued_jobs": 0}
        entry = {
            **_commit(time.time()),
            "id": "pr-7",
            "pr": {"number": 7, "title": "Add it", "url": _PR_URL},
            "title": "Add it",
            "branch": "feature",
            "session_id": None,
            "session_title": None,
            "group": "running",
        }
        repository = {
            "repository": "example-org/example-repo",
            "entries": [entry],
            "pull_requests": [],
            "runners": None,
            "host_load": None,
            **totals,
            **fresh(),
        }
        route.fulfill(
            json={
                "loaded": True,
                "repositories": [repository],
                "offline_runners": 0,
                **totals,
                **fresh(),
            }
        )

    page.route("**/v1/info", info)
    page.route(re.compile(r"/resources/github/ci(?:\?|$)"), session_ci)
    page.route(re.compile(r"/v1/ci/status$"), overview)
    page.route(
        re.compile(r"/resources/github/ci/jobs/\d+/log"),
        lambda route: route.fulfill(
            json={"step": "Run pytest", "lines": ["E   assert 1 == 2 " + "x" * 300] * 30}
        ),
    )


def _fits_width(page: Page) -> bool:
    return page.evaluate(
        "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )


@pytest.mark.parametrize(("width", "height"), [(1280, 800), (390, 844)])
def test_the_strip_is_pinned_and_fits(
    page: Page, seeded_session: tuple[str, str], width: int, height: int
) -> None:
    base_url, session_id = seeded_session
    page.set_viewport_size({"width": width, "height": height})
    _stub_ci(page)
    page.goto(f"{base_url}/c/{session_id}")

    strip = page.get_by_test_id("ci-strip")
    expect(strip).to_be_visible(timeout=30_000)
    expect(strip).to_contain_text("Red")
    # A phone shows the summary alone; its jobs are behind the expander.
    expect(page.get_by_test_id("ci-strip-job")).to_have_count(0 if width < 768 else len(_NAMES))

    details = strip.get_by_role("button", name="Show CI details")
    details.focus()
    page.keyboard.press("Enter")
    expect(page.get_by_test_id("ci-check")).to_have_count(len(_NAMES))
    page.get_by_role("button", name="Failed step: Run pytest").click()
    expect(page.get_by_test_id("ci-log-excerpt")).to_be_visible()

    box = strip.bounding_box()
    transcript = page.locator(".session-chat-transcript").bounding_box()
    composer = page.get_by_placeholder(re.compile("message", re.I)).first.bounding_box()
    assert box and transcript and composer
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    # The strip has its own room above the scrolling messages and clear of the composer.
    assert box["y"] + box["height"] <= transcript["y"] + 1
    assert box["y"] + box["height"] <= composer["y"]
    assert _fits_width(page)

    strip.get_by_role("button", name="Hide CI details").click()
    pinned = strip.bounding_box()
    # Messages taller than the viewport, as a long or streaming answer adds them.
    page.evaluate(
        """() => {
            const messages = document.createElement("div");
            messages.style.cssText = "height: 5000px; flex: none";
            document.querySelector(".transcript-hide-native-scrollbar").append(messages);
        }"""
    )
    for top in (0, 100_000):
        scrolled = page.locator(".transcript-hide-native-scrollbar").first.evaluate(
            "(element, top) => { element.scrollTop = top; return element.scrollTop; }", top
        )
        assert (scrolled > 0) == (top > 0)
        assert strip.bounding_box() == pinned


def test_the_overview_opens_from_the_sidebar(page: Page, seeded_session: tuple[str, str]) -> None:
    base_url, session_id = seeded_session
    page.set_viewport_size({"width": 1280, "height": 800})
    _stub_ci(page)
    page.goto(f"{base_url}/c/{session_id}")

    indicator = page.get_by_test_id("ci-sidebar-indicator")
    expect(indicator).to_contain_text("CI 1 active", timeout=30_000)
    indicator.focus()
    page.keyboard.press("Enter")
    panel = page.get_by_test_id("ci-overview")
    expect(panel.get_by_test_id("ci-overview-entry")).to_have_count(1)
    expect(panel).to_contain_text("runners not available")
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(indicator).to_be_focused()
