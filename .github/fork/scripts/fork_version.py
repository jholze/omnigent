#!/usr/bin/env python3
"""Compute the fork's next release tag: ``v<upstream>-fork.<n>``.

``<upstream>`` is the upstream release the fork is based on. It comes from
``--base`` (e.g. the version ``omnigent --version`` reports) or from the newest
``Upstream-Sync: ... vX.Y.Z`` commit subject on the target branch. ``<n>`` is
one more than the highest *published* fork release for that base, so a draft
for the next tag is reused instead of creating another. Pure stdlib plus ``gh``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys

from gh_cli import gh

SYNC_SUBJECT = re.compile(r"^Upstream-Sync:.*\bv(?P<version>\d+\.\d+\.\d+)\b")
RELEASE_VERSION = re.compile(r"^v?(?P<version>\d+\.\d+\.\d+)$")
# "omnigent 0.25.0 (bece4936, built 2026-12-13T11:12:45Z)"
INSTALLED_VERSION = re.compile(
    r"^omnigent (?P<version>\d+\.\d+\.\d+)\S* \((?P<sha>[0-9a-f]{7,40})[,)]"
)


def parse_installed_version(line: str) -> tuple[str, str]:
    """Upstream base and commit from ``omnigent --version`` output."""
    found = INSTALLED_VERSION.match(line.strip())
    if not found:
        raise ValueError(f"cannot read version and commit from: {line!r}")
    return found.group("version"), found.group("sha")


def base_from_subjects(subjects: list[str]) -> str | None:
    """Upstream version of the newest Upstream-Sync subject (subjects newest first)."""
    for subject in subjects:
        found = SYNC_SUBJECT.match(subject)
        if found:
            return found.group("version")
    return None


def normalize_base(base: str) -> str:
    found = RELEASE_VERSION.match(base.strip())
    if not found:
        raise ValueError(f"base must be an upstream release like 0.25.0, got {base!r}")
    return found.group("version")


def next_tag(base: str, releases: list[dict]) -> str:
    """Next ``v<base>-fork.<n>`` given ``[{"tagName", "isDraft"}]``."""
    pattern = re.compile(rf"^v{re.escape(base)}-fork\.(\d+)$")
    published = [
        int(found.group(1))
        for release in releases
        if not release.get("isDraft") and (found := pattern.match(release["tagName"]))
    ]
    return f"v{base}-fork.{max(published, default=0) + 1}"


def previous_tag(releases: list[dict]) -> str | None:
    """Newest published fork release tag, if any (``releases`` newest first)."""
    for release in releases:
        if not release.get("isDraft") and "-fork." in release["tagName"]:
            return release["tagName"]
    return None


def fetch_releases(repo: str) -> list[dict]:
    return json.loads(
        gh("release", "list", "--repo", repo, "--limit", "200", "--json", "tagName,isDraft")
    )


def fetch_subjects(repo: str, ref: str, pages: int = 5) -> list[str]:
    subjects: list[str] = []
    for page in range(1, pages + 1):
        out = gh(
            "api",
            f"repos/{repo}/commits?sha={ref}&per_page=100&page={page}",
            "--jq",
            '.[].commit.message | split("\\n")[0]',
        )
        if not out.strip():
            break
        subjects.extend(out.splitlines())
        if base_from_subjects(subjects):
            break
    return subjects


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base", help="upstream release, e.g. 0.25.0")
    parser.add_argument(
        "--installed-version",
        help="`omnigent --version` output; sets --base and adds its commit to --json",
    )
    parser.add_argument("--ref", default="main", help="branch or SHA to read sync subjects from")
    parser.add_argument("--json", action="store_true", help="print tag, previous tag and base")
    args = parser.parse_args(argv)

    commit = None
    if args.installed_version:
        args.base, commit = parse_installed_version(args.installed_version)
    base = args.base or base_from_subjects(fetch_subjects(args.repo, args.ref))
    if not base:
        parser.error("no Upstream-Sync vX.Y.Z subject found; pass --base")
    base = normalize_base(base)
    releases = fetch_releases(args.repo)
    tag = next_tag(base, releases)
    if args.json:
        print(
            json.dumps(
                {"base": base, "tag": tag, "previous": previous_tag(releases), "commit": commit}
            )
        )
    else:
        print(tag)
    return 0


if __name__ == "__main__":
    sys.exit(main())
