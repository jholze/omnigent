import re
from pathlib import Path

from omnigent.server.mcp_tool_meta import MIXED_ALIASES, alias_canonical

DOCS_DIR = Path(__file__).resolve().parents[2] / "docs"


def test_mcp_guide_limits_legacy_tool_names_to_compatibility_note() -> None:
    guide = (DOCS_DIR / "mcp.md").read_text(encoding="utf-8")
    before_note, after_heading = guide.split("**Hidden aliases", 1)
    note, after_note = after_heading.split("\n\n", 1)
    legacy_names = set(re.findall(r"`([^`]+)`", note)) & MIXED_ALIASES
    assert legacy_names == MIXED_ALIASES

    reference = before_note + after_note
    for alias in MIXED_ALIASES:
        assert f"| `{alias}` |" not in reference
        assert not re.search(rf"`{alias}` (?:with action |`)", reference)
        assert f"| `{alias_canonical(alias, None)}` |" in reference
