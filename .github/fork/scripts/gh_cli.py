"""Small ``gh`` CLI wrapper shared by the fork scripts (stdlib only)."""

from __future__ import annotations

import json
import subprocess
import sys


def gh(*args: str) -> str:
    """Run ``gh`` and return stdout; on failure print its stderr and re-raise."""
    try:
        return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    except subprocess.CalledProcessError as error:
        print(f"gh {' '.join(args[:4])} failed: {error.stderr.strip()}", file=sys.stderr)
        raise


def parse_pages(out: str) -> list:
    """Flatten ``gh api --paginate`` output (one JSON array per page)."""
    decoder, items, index = json.JSONDecoder(), [], 0
    while index < len(out):
        if out[index].isspace():
            index += 1
            continue
        page, index = decoder.raw_decode(out, index)
        items.extend(page)
    return items


def gh_json_pages(path: str) -> list:
    return parse_pages(gh("api", "--paginate", path))
