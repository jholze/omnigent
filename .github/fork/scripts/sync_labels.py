#!/usr/bin/env python3
"""Sync a repository's labels with .github/fork/labels.json.

Dry run by default; ``--apply`` writes. Labels missing from the file are
reported, never deleted. A rename whose target already exists moves the old
label's issues and pull requests to the target before the old label is deleted.
``--upstream-diff`` compares the file with the upstream repository's live
labels (read-only). Pure stdlib plus the ``gh`` CLI.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

LABELS_FILE = Path(__file__).resolve().parents[1] / "labels.json"


@dataclass
class SyncPlan:
    create: list[dict] = field(default_factory=list)
    update: list[tuple[str, dict]] = field(default_factory=list)
    rename: list[tuple[str, dict]] = field(default_factory=list)
    merge: list[tuple[str, str]] = field(default_factory=list)
    unmanaged: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.create or self.update or self.rename or self.merge)


def _key(name: str) -> str:
    return name.casefold()


def _differs(current: dict, desired: dict) -> bool:
    return (
        current["name"] != desired["name"]
        or current.get("color", "").lower() != desired["color"].lower()
        or (current.get("description") or "") != desired["description"]
    )


def plan_sync(desired: list[dict], current: list[dict], renames: dict[str, str]) -> SyncPlan:
    """Return the changes that make ``current`` match ``desired``."""
    plan = SyncPlan()
    current_by_key = {_key(label["name"]): label for label in current}
    desired_by_key = {_key(label["name"]): label for label in desired}
    handled: set[str] = set()

    for old_name, new_name in renames.items():
        old = current_by_key.get(_key(old_name))
        if old is None or _key(old_name) == _key(new_name):
            continue
        target = desired_by_key[_key(new_name)]
        handled.add(_key(old_name))
        if _key(new_name) in current_by_key:
            plan.merge.append((old["name"], target["name"]))
        else:
            plan.rename.append((old["name"], target))
            handled.add(_key(new_name))

    for key, label in desired_by_key.items():
        if key in handled:
            continue
        existing = current_by_key.get(key)
        if existing is None:
            plan.create.append(label)
        elif _differs(existing, label):
            plan.update.append((existing["name"], label))

    plan.unmanaged = sorted(
        label["name"]
        for key, label in current_by_key.items()
        if key not in desired_by_key and key not in handled
    )
    return plan


def upstream_diff(config: dict, upstream: list[dict]) -> dict[str, list[str]]:
    """Compare the file with upstream's live labels."""
    mirrored = {
        _key(label["name"]): label for label in config["labels"] if label["source"] == "upstream"
    }
    skipped = {_key(name) for name in config["skipped_upstream"]}
    upstream_keys = {_key(label["name"]) for label in upstream}
    new_upstream, drifted = [], []
    for label in upstream:
        key = _key(label["name"])
        if key in mirrored:
            if _differs(label, mirrored[key]):
                drifted.append(label["name"])
        elif key not in skipped:
            new_upstream.append(label["name"])
    gone = [label["name"] for key, label in mirrored.items() if key not in upstream_keys]
    return {
        "new_upstream": sorted(new_upstream),
        "drifted": sorted(drifted),
        "gone_upstream": sorted(gone),
    }


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def fetch_labels(repo: str) -> list[dict]:
    out = _gh("api", "--paginate", f"repos/{repo}/labels?per_page=100")
    # --paginate concatenates one JSON array per page.
    decoder, labels, index = json.JSONDecoder(), [], 0
    while index < len(out):
        page, index = decoder.raw_decode(out, index)
        labels.extend(page)
        while index < len(out) and out[index].isspace():
            index += 1
    return labels


def _label_fields(label: dict) -> list[str]:
    return [
        "-f",
        f"color={label['color']}",
        "-f",
        f"description={label['description']}",
    ]


def apply_plan(repo: str, plan: SyncPlan) -> None:
    for label in plan.create:
        _gh(
            "api",
            "-X",
            "POST",
            f"repos/{repo}/labels",
            "-f",
            f"name={label['name']}",
            *_label_fields(label),
        )
    for old_name, label in [*plan.rename, *plan.update]:
        _gh(
            "api",
            "-X",
            "PATCH",
            f"repos/{repo}/labels/{quote(old_name, safe='')}",
            "-f",
            f"new_name={label['name']}",
            *_label_fields(label),
        )
    for old_name, new_name in plan.merge:
        numbers = _gh(
            "api",
            "--paginate",
            f"repos/{repo}/issues?state=all&per_page=100&labels={quote(old_name)}",
            "--jq",
            ".[].number",
        ).split()
        for number in numbers:
            _gh(
                "api",
                "-X",
                "POST",
                f"repos/{repo}/issues/{number}/labels",
                "-f",
                f"labels[]={new_name}",
            )
        _gh("api", "-X", "DELETE", f"repos/{repo}/labels/{quote(old_name, safe='')}")


def print_plan(plan: SyncPlan) -> None:
    for label in plan.create:
        print(f"create  {label['name']}")
    for old_name, label in plan.rename:
        print(f"rename  {old_name} -> {label['name']}")
    for old_name, new_name in plan.merge:
        print(f"merge   {old_name} -> {new_name} (relabel, then delete {old_name})")
    for old_name, label in plan.update:
        print(f"update  {old_name} -> color {label['color']}, description")
    for name in plan.unmanaged:
        print(f"keep    {name} (not in labels.json; never deleted)")
    if plan.is_empty():
        print("labels already match labels.json")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name to sync")
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument(
        "--upstream-diff",
        action="store_true",
        help="only compare labels.json with upstream's live labels",
    )
    args = parser.parse_args(argv)
    config = json.loads(LABELS_FILE.read_text())

    if args.upstream_diff:
        diff = upstream_diff(config, fetch_labels(config["upstream"]))
        print(json.dumps(diff, indent=2))
        return 0

    plan = plan_sync(config["labels"], fetch_labels(args.repo), config["renames"])
    print_plan(plan)
    if args.apply and not plan.is_empty():
        apply_plan(args.repo, plan)
        print("applied")
    return 0


if __name__ == "__main__":
    sys.exit(main())
