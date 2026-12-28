"""AC-8: routing chip shows the "learned" badge at desktop and phone viewports.

Seeds a session with a routing_decision item whose ``router_source`` is
``"learned"``, navigates to it, and captures screenshots at the two evidence
viewports required by the spec.

Screenshots are written to the directory in ``ROUTING_BADGE_SHOT_DIR``
(defaults to ``/tmp/routing-learned-badge-shots/``).
No real router, no LLM call, no paid API traffic — the decision is seeded
directly into the spawned server's database using the same seam as
``test_smart_routing_session.py``.
"""

from __future__ import annotations

import os
from pathlib import Path

from playwright.sync_api import Browser, expect

from tests.e2e_ui.conftest import seed_committed_turn

_SHOT_DIR = Path(os.environ.get("ROUTING_BADGE_SHOT_DIR", "/tmp/routing-learned-badge-shots"))
_DESKTOP = {"width": 1440, "height": 900}
_PHONE = {"width": 390, "height": 844}

_LEARNED_MODEL = "claude-haiku"


def _seed_learned_turn(session_id: str) -> None:
    """Inject a routing_decision with router_source='learned' and one assistant turn."""
    from omnigent.entities import NewConversationItem
    from omnigent.entities.conversation import parse_item_data
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from tests.e2e_ui.conftest import _server_state

    database_uri = _server_state.get("database_uri")
    assert database_uri, "needs the spawned server's database (not --ui-base-url)"

    decision = {
        "model": _LEARNED_MODEL,
        "applied": True,
        "rationale": "Quality history shows haiku meets the bar for this task.",
        "harness": "claude-native",
        "decision_id": "e2e-learned-decision-ac8",
        "router_source": "learned",
        "scope": "turn",
    }
    store = SqlAlchemyConversationStore(str(database_uri))
    store.append(
        session_id,
        [
            NewConversationItem(
                type="routing_decision",
                response_id="routing_e2e_learned",
                data=parse_item_data("routing_decision", decision),
            ),
        ],
    )
    seed_committed_turn(session_id, prompt="Summarise the codebase", reply="Here is a summary.")


def test_learned_badge_screenshots(
    browser: Browser,
    seeded_session: tuple[str, str],
) -> None:
    """Routing chip with 'learned' badge captured at desktop and phone viewports.

    :param browser: Playwright browser fixture.
    :param seeded_session: ``(base_url, session_id)`` from the spawned server.
    :returns: None — side effect is writing PNGs to ``/tmp/pr240-shots/``.
    """
    _SHOT_DIR.mkdir(parents=True, exist_ok=True)
    base_url, session_id = seeded_session
    _seed_learned_turn(session_id)

    for name, viewport in (("desktop", _DESKTOP), ("phone", _PHONE)):
        context = browser.new_context(viewport=viewport)
        page = context.new_page()
        try:
            page.goto(f"{base_url}/c/{session_id}")

            chip = page.get_by_test_id("routing-decision-card")
            expect(chip).to_be_visible(timeout=15_000)

            learned_badge = page.get_by_test_id("routing-decision-source-learned")
            expect(learned_badge).to_be_visible()

            shot_path = _SHOT_DIR / f"routing-learned-{name}.png"
            page.screenshot(path=str(shot_path), full_page=(name == "phone"))
        finally:
            context.close()
