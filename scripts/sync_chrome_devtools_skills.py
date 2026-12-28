"""Vendor the official Chrome DevTools MCP skills at the pinned release.

Run after bumping ``CHROME_DEVTOOLS_MCP_VERSION``:
``uv run python scripts/sync_chrome_devtools_skills.py``.
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from omnigent.chrome_devtools_mcp import CHROME_DEVTOOLS_MCP_VERSION, CHROME_DEVTOOLS_SKILLS

REPO = "ChromeDevTools/chrome-devtools-mcp"
TAG = f"chrome-devtools-mcp-v{CHROME_DEVTOOLS_MCP_VERSION}"
SKILLS_DIR = Path(__file__).resolve().parent.parent / "omnigent" / "resources" / "skills"


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def main() -> None:
    tree = json.loads(_get(f"https://api.github.com/repos/{REPO}/git/trees/{TAG}?recursive=1"))
    paths = [item["path"] for item in tree["tree"] if item["type"] == "blob"]
    for name in CHROME_DEVTOOLS_SKILLS:
        for path in (p for p in paths if p.startswith(f"skills/{name}/")):
            text = _get(f"https://raw.githubusercontent.com/{REPO}/{TAG}/{path}").decode()
            target = SKILLS_DIR / path.removeprefix("skills/")
            target.parent.mkdir(parents=True, exist_ok=True)
            note = f"\n<!-- upstream: {REPO}@{TAG} (Apache-2.0) -->\n"
            suffix = note if path.endswith("SKILL.md") else ""
            target.write_text(text.rstrip("\n") + "\n" + suffix)
            print(f"wrote {target.relative_to(SKILLS_DIR.parent.parent.parent)}")


if __name__ == "__main__":
    main()
