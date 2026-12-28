#!/usr/bin/env python3
"""Deterministic labels for the fork's pull requests and issues.

Pull requests get ``comp:*`` from .github/areas.json paths, ``size/*`` from
upstream's .github/scripts/pr-size/compute_label.py, a type label from the
conventional-commit title or branch prefix, and ``needs-issue`` when an issue
reference is required but missing. Issues get ``needs-triage`` until they carry
a priority, plus a type label when the title makes it unambiguous. Labels are
only added, except ``size/*`` and ``needs-issue``, which this script owns.
Pure stdlib plus the ``gh`` CLI.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

from gh_cli import gh, gh_json_pages

GITHUB_DIR = Path(__file__).resolve().parents[2]
AREAS_FILE = GITHUB_DIR / "areas.json"
SIZE_SCRIPT = GITHUB_DIR / "scripts" / "pr-size" / "compute_label.py"

TYPE_LABELS = ("Bug", "Feature", "Docs", "fork:chore")
UPSTREAM_SYNC = "fork:upstream-sync"
NEEDS_ISSUE = "needs-issue"
NEEDS_TRIAGE = "needs-triage"
TRIAGE_DONE = ("triaged", "P0-critical", "P1-high", "P2-medium", "P3-low")

CONVENTIONAL_TYPES = {
    "feat": "Feature",
    "perf": "Feature",
    "fix": "Bug",
    "revert": "Bug",
    "docs": "Docs",
    "doc": "Docs",
    "chore": "fork:chore",
    "refactor": "fork:chore",
    "test": "fork:chore",
    "tests": "fork:chore",
    "ci": "fork:chore",
    "build": "fork:chore",
    "style": "fork:chore",
    "deps": "fork:chore",
    "spec": "Docs",
}
CONVENTIONAL_TITLE = re.compile(r"^(?P<kind>[a-z]+)(?:\([^)]*\))?!?:\s")
UPSTREAM_SYNC_TITLE = re.compile(r"^(upstream-sync\b|sync upstream\b)", re.IGNORECASE)
ISSUE_REFERENCE = re.compile(
    r"(?i)\b(?P<verb>close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?|part of|related to)\b:?\s+"
    r"(?:#|https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/issues/)(?P<number>\d+)"
)
# Template guidance and examples must not count as a reference.
NON_CONTENT = re.compile(r"<!--.*?-->|```.*?```|`[^`\n]*`", re.DOTALL)
ISSUE_TITLE_TYPES = (
    (re.compile(r"^\[bug\]|^e2e:|^bug:|^fix(\(|:)", re.IGNORECASE), "Bug"),
    (
        re.compile(
            r"^\[feature\]|^feat(\(|:)|^epic:|\[(build|prototyping|polish|feature)\]",
            re.IGNORECASE,
        ),
        "Feature",
    ),
    (re.compile(r"^\[docs?\]|^docs?(\(|:)", re.IGNORECASE), "Docs"),
)
# Types that may land without an issue, mirroring the PR template.
LINK_EXEMPT = {"Docs", "fork:chore", UPSTREAM_SYNC, "dependencies"}


def load_areas(path: Path = AREAS_FILE) -> list[dict]:
    return json.loads(path.read_text())["areas"]


def comp_labels(filenames: list[str], areas: list[dict]) -> list[str]:
    """``comp:*`` labels for the changed files; the last matching area wins per file."""
    labels = set()
    for filename in filenames:
        match = None
        for area in areas:
            if any(filename.startswith(prefix) for prefix in area["paths"]):
                match = area["label"]
        if match:
            labels.add(match)
    return sorted(labels)


def type_label(title: str, branch: str) -> str | None:
    """Type from a conventional-commit title, else from the branch prefix."""
    found = CONVENTIONAL_TITLE.match(title.strip().lower())
    if found and found.group("kind") in CONVENTIONAL_TYPES:
        return CONVENTIONAL_TYPES[found.group("kind")]
    prefix = branch.split("/", 1)[0].lower() if "/" in branch else ""
    return CONVENTIONAL_TYPES.get(prefix)


def is_upstream_sync(title: str, branch: str) -> bool:
    return bool(UPSTREAM_SYNC_TITLE.match(title.strip())) or branch.startswith("sync/upstream")


def linked_issues(
    body: str | None, repo: str | None = None, *, closing_only: bool = False
) -> list[int]:
    """Issue numbers the body references; URLs count only when they point at ``repo``."""
    text = NON_CONTENT.sub(" ", body or "")
    return sorted(
        {
            int(found.group("number"))
            for found in ISSUE_REFERENCE.finditer(text)
            if (not closing_only or found["verb"].lower().startswith(("close", "fix", "resolve")))
            and (
                found.group("repo") is None
                or (repo is not None and found.group("repo").lower() == repo.lower())
            )
        }
    )


def inferred_labels(pr: dict) -> set[str]:
    current = {label["name"] for label in pr.get("labels", [])}
    wanted: set[str] = set()
    title, branch = pr["title"], pr["head"]["ref"]
    if is_upstream_sync(title, branch):
        wanted.add(UPSTREAM_SYNC)
    elif not current & set(TYPE_LABELS):
        kind = type_label(title, branch)
        if kind:
            wanted.add(kind)
    return wanted


def pr_labels(pr: dict, filenames: list[str], size: str, areas: list[dict]) -> dict:
    """Return ``{"add", "remove", "linked"}`` for a pull request.

    ``linked`` is False when an issue reference is required but missing.
    """
    current = {label["name"] for label in pr.get("labels", [])}
    wanted = set(comp_labels(filenames, areas)) | {size}
    wanted.update(inferred_labels(pr))
    effective = current | wanted
    repo = pr.get("base", {}).get("repo", {}).get("full_name")
    linked = bool(linked_issues(pr.get("body"), repo) or effective & LINK_EXEMPT)
    remove = {name for name in current if name.startswith("size/") and name != size}
    if linked:
        remove.add(NEEDS_ISSUE)
    else:
        wanted.add(NEEDS_ISSUE)
    return {
        "add": sorted(wanted - current),
        "remove": sorted(remove & current),
        "linked": linked,
    }


def issue_labels(issue: dict) -> list[str]:
    """Labels to add to an issue."""
    current = {label["name"] for label in issue.get("labels", [])}
    add = set()
    if not current & set(TRIAGE_DONE):
        add.add(NEEDS_TRIAGE)
    if not current & set(TYPE_LABELS):
        for pattern, label in ISSUE_TITLE_TYPES:
            if pattern.search(issue["title"].strip()):
                add.add(label)
                break
    return sorted(add - current)


def _size_module():
    spec = importlib.util.spec_from_file_location("compute_pr_size", SIZE_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _edit_labels(repo: str, number: int, add: list[str], remove: list[str], apply: bool) -> None:
    print(f"#{number}: add {add or '-'} remove {remove or '-'}")
    if not apply:
        return
    for name in add:
        gh("api", "-X", "POST", f"repos/{repo}/issues/{number}/labels", "-f", f"labels[]={name}")
    for name in remove:
        gh("api", "-X", "DELETE", f"repos/{repo}/issues/{number}/labels/{quote(name, safe='')}")


def label_pr(repo: str, number: int, apply: bool) -> bool:
    """Label one pull request; return whether it references an issue or is exempt."""
    pr = json.loads(gh("api", f"repos/{repo}/pulls/{number}"))
    files = gh_json_pages(f"repos/{repo}/pulls/{number}/files?per_page=100")
    size_module = _size_module()
    size = size_module.size_label(size_module.total_changes(files))
    change = pr_labels(pr, [entry["filename"] for entry in files], size, load_areas())
    _edit_labels(repo, number, change["add"], change["remove"], apply)
    return change["linked"]


def label_issue(repo: str, number: int, apply: bool) -> None:
    issue = json.loads(gh("api", f"repos/{repo}/issues/{number}"))
    _edit_labels(repo, number, issue_labels(issue), [], apply)


def backfill(repo: str, apply: bool) -> None:
    for item in gh_json_pages(f"repos/{repo}/issues?state=open&per_page=100"):
        if "pull_request" in item:
            label_pr(repo, item["number"], apply)
        else:
            _edit_labels(repo, item["number"], issue_labels(item), [], apply)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("pr", "issue", "backfill"))
    parser.add_argument("--repo", required=True)
    parser.add_argument("--number", type=int)
    parser.add_argument("--apply", action="store_true", help="write labels (default: dry run)")
    parser.add_argument(
        "--require-issue",
        action="store_true",
        help="pr: exit 1 when an issue reference is required but missing",
    )
    args = parser.parse_args(argv)

    if args.command == "backfill":
        backfill(args.repo, args.apply)
        return 0
    if args.number is None:
        parser.error("--number is required for pr and issue")
    if args.command == "issue":
        label_issue(args.repo, args.number, args.apply)
        return 0
    linked = label_pr(args.repo, args.number, args.apply)
    if args.require_issue and not linked:
        print(
            "::error::Reference the issue in the PR body (Closes #N / Refs #N), or use a "
            "docs/chore/CI title or branch."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
