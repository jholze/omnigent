"""E2E: where the GitHub Actions strip and overview sit, from stubbed responses.

The states and texts are covered by the component tests. Only a browser lays the page out,
so this checks the pinned strip against the header, composer and page width at desktop and
phone size, that its details and the overview open from the keyboard, and the contrast of
its texts and icons on the background colors behind them.
"""

from __future__ import annotations

import re
import time
from typing import Any

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from omnigent.stores.session_pull_request_store import PullRequestReport, SessionPullRequestStore
from tests.e2e_ui.conftest import _server_state
from tests.e2e_ui.mobile.test_android_shell import _ANDROID_SHELL_INIT_SCRIPT

_PR_URL = "https://github.com/example-org/example-repo/pull/7"
_PALETTES = ("omni", "dracula", "github", "catppuccin", "gruvbox", "solarized", "nord")
_NAMES = ("Python lint", "Pytest (SQLite, Linux)", "Web tests", "Type check", "E2E (non-blocking)")


def _commit(now: float, state: str = "failed") -> dict[str, Any]:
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
        "state": state,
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


def _stub_ci(page: Page, shown: dict[str, Any] | None = None) -> None:
    """Answer the page's CI requests; *shown* sets the overall ``state`` and the ``age``."""
    shown = shown if shown is not None else {"state": "failed", "age": 0}

    def info(route: Route) -> None:
        response = route.fetch()
        body = response.json()
        body["features"] = {**(body.get("features") or {}), "ci_status": True}
        route.fulfill(response=response, json=body)

    def fresh() -> dict[str, Any]:
        now = time.time()
        age = shown["age"]
        return {"updated_at": now - age, "server_time": now, "stale": age > 60, "error": None}

    def session_ci(route: Route) -> None:
        pull_request = {"number": 7, "title": "Add it", "url": _PR_URL, "state": "OPEN"}
        route.fulfill(
            json={
                "repository": "example-org/example-repo",
                "branch": "feature",
                "pr": pull_request,
                "commits": [_commit(time.time(), shown["state"])],
                **fresh(),
            }
        )

    def overview(route: Route) -> None:
        totals = {"active_runs": 1, "busy_runners": 1, "queued_jobs": 0}
        entry = {
            **_commit(time.time(), shown["state"]),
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
            "pull_requests": [{"url": _PR_URL, "sha": "b" * 40, "state": shown["state"]}],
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


def _header_bottom(page: Page) -> float:
    return page.locator(".chat-header *").evaluate_all(
        "(all) => Math.max(...all.map((element) => element.getBoundingClientRect().bottom))"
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
    assert _header_bottom(page) <= box["y"]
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


def test_the_strip_clears_the_header_below_a_status_bar(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A native shell moves the header below the system's status bar; the strip follows."""
    base_url, session_id = seeded_session
    page.add_init_script(_ANDROID_SHELL_INIT_SCRIPT)
    _stub_ci(page)
    page.goto(f"{base_url}/c/{session_id}")
    strip = page.get_by_test_id("ci-strip")
    expect(strip).to_be_visible(timeout=30_000)
    page.evaluate(
        "() => document.documentElement.style"
        ".setProperty('--omnigent-android-safe-area-top', '47px')"
    )
    for width, height in ((390, 844), (1000, 800), (1280, 800)):
        page.set_viewport_size({"width": width, "height": height})
        box = strip.bounding_box()
        assert box
        assert 47 < _header_bottom(page) <= box["y"], width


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


# Every visible text below 4.5:1 and icon below 3:1 in an element, as "what: ratio". Each color is
# painted over the backgrounds behind it, so translucent ones count as they look.
_LOW_CONTRAST = """(root) => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1;
    const context = canvas.getContext("2d", { willReadFrequently: true });
    const paint = (colors) => {
        context.clearRect(0, 0, 1, 1);
        for (const color of ["white", ...colors]) {
            context.fillStyle = color;
            context.fillRect(0, 0, 1, 1);
        }
        const [red, green, blue] = [...context.getImageData(0, 0, 1, 1).data].map((value) =>
            value / 255 <= 0.04045 ? value / 255 / 12.92 : ((value / 255 + 0.055) / 1.055) ** 2.4);
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
    };
    const measured = [root, ...root.querySelectorAll("*")].filter((element) =>
        element.getClientRects().length > 0 && !element.closest(".sr-only") &&
        (element.matches("svg") || [...element.childNodes].some(
            (node) => node.nodeType === Node.TEXT_NODE && node.textContent.trim())));
    if (measured.length === 0) return ["nothing to measure"];
    return measured.flatMap((element) => {
        const behind = [];
        for (let at = element; at; at = at.parentElement)
            behind.unshift(getComputedStyle(at).backgroundColor);
        const [dark, light] = [paint(behind), paint([...behind, getComputedStyle(element).color])]
            .sort((one, other) => one - other);
        const ratio = (light + 0.05) / (dark + 0.05);
        const icon = element.matches("svg");
        const name = icon ? element.getAttribute("class") : element.textContent.slice(0, 40);
        return ratio < (icon ? 3 : 4.5) ? [`${name}: ${ratio.toFixed(2)}`] : [];
    });
}"""


def _low_contrast(region: Locator) -> list[str]:
    return region.evaluate(_LOW_CONTRAST)


def _link_pull_request(session_id: str) -> None:
    now = time.time()
    SessionPullRequestStore(str(_server_state["database_uri"]), None).attach(
        session_id,
        PullRequestReport(
            url=_PR_URL,
            provider="github",
            host="github.com",
            repository="example-org/example-repo",
            number=7,
            relationship="attached",
            first_seen_at=now,
            last_seen_at=now,
        ),
    )


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("width", "height"), [(1280, 800), (390, 844)])
def test_texts_and_icons_have_enough_contrast(
    page: Page, seeded_session: tuple[str, str], width: int, height: int, theme: str
) -> None:
    base_url, session_id = seeded_session
    _link_pull_request(session_id)
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script(f"localStorage.setItem('web-theme', '{theme}')")
    shown: dict[str, Any] = {}
    _stub_ci(page, shown)
    strip = page.get_by_test_id("ci-strip")
    badge = page.get_by_test_id("ci-session-badge")
    low: dict[str, list[str]] = {}
    for state, age in (
        ("failed", 0),
        ("running", 0),
        ("passed", 0),
        ("missing_required", 0),
        ("failed_non_blocking", 120),
    ):
        shown.update(state=state, age=age)
        page.goto(f"{base_url}/c/{session_id}")
        expect(strip).to_have_attribute("data-stale", str(age > 60).lower(), timeout=30_000)
        expect(page.locator("html")).to_have_class(re.compile(rf"\b{theme}\b"))
        low[f"{state} strip"] = _low_contrast(strip)
        strip.get_by_role("button", name="Show CI details").click()
        strip.get_by_role("button", name="Failed step: Run pytest").click()
        expect(strip.get_by_test_id("ci-log-excerpt")).to_be_visible()
        low[f"{state} details"] = _low_contrast(strip)
        if width < 768:
            page.get_by_role("button", name="Open sidebar").click()
        # The open session's row, whose highlight is the hardest background for the badge.
        expect(badge).to_have_attribute("data-state-ci", state)
        low[f"{state} badge"] = _low_contrast(badge)
        indicator = page.get_by_test_id("ci-sidebar-indicator")
        low[f"{state} indicator"] = _low_contrast(indicator)
        indicator.hover()
        page.wait_for_timeout(300)  # The hover colors fade in.
        low[f"{state} hovered indicator"] = _low_contrast(indicator)
        indicator.click()
        entry = page.get_by_test_id("ci-overview-entry")
        entry.get_by_role("button", name=re.compile("#7")).click()
        expect(entry.get_by_test_id("ci-check")).to_have_count(len(_NAMES))
        low[f"{state} overview"] = _low_contrast(page.get_by_test_id("ci-overview"))
    assert {where: found for where, found in low.items() if found} == {}


def test_status_icons_stand_out_in_every_palette(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    base_url, session_id = seeded_session
    _link_pull_request(session_id)
    page.set_viewport_size({"width": 1280, "height": 800})
    # Stale and running, with failed and passed checks: every colored icon of the strip.
    _stub_ci(page, {"state": "running", "age": 120})
    page.goto(f"{base_url}/c/{session_id}")
    strip = page.get_by_test_id("ci-strip")
    strip.get_by_role("button", name="Show CI details").click(timeout=30_000)
    regions = [
        strip.get_by_test_id("ci-overall"),
        strip.get_by_test_id("ci-freshness"),
        *strip.get_by_test_id("ci-check").all(),
        page.get_by_test_id("ci-session-badge"),
    ]
    assert len(regions) == len(_NAMES) + 3
    # Backgrounds fade between palettes; measure the colors they end at.
    page.add_style_tag(content="* { transition: none !important }")
    pale = {}
    for theme in ("light", "dark"):
        for palette in _PALETTES:
            page.evaluate(
                """([theme, palette]) => {
                    const root = document.documentElement;
                    root.classList.remove("light", "dark");
                    root.classList.add(theme);
                    // The default palette has no attribute.
                    if (palette === "omni") delete root.dataset.theme;
                    else root.dataset.theme = palette;
                }""",
                [theme, palette],
            )
            icons = [found for region in regions for found in _low_contrast(region)]
            if icons := [found for found in icons if found.startswith("lucide")]:
                pale[f"{palette} {theme}"] = icons
    assert pale == {}
