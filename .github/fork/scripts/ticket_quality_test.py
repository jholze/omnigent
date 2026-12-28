"""Offline model fixture, real isolated replay."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ticket_quality as quality

BODY = """On the base revision, running python increment.py prints 1 for input 1.
## Acceptance criteria
- **AC-1:** Running python increment.py should print 2.
"""
COMMAND = "python increment.py | grep -x 2"
FIX = {
    "edits": [{"path": "increment.py", "old": "print(1)", "new": "print(1 + 1)"}],
    "checks": {"AC-1": COMMAND},
}


class TicketQualityTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.root.chmod(0o755)
        self.source = self.root / "increment.py"
        self.source.write_text("print(1)\n")

    def test_invalid_active_ids(self):
        with patch.object(quality, "model") as model:
            for line in ("- [ ] AC-2", "1. AC-2", "- AC-2a"):
                with self.subTest(line=line), self.assertRaisesRegex(ValueError, "Malformed"):
                    quality.verify({"body": BODY + line}, self.root)
            model.assert_not_called()

    def test_long_inspection(self):
        result = quality.sandbox(self.root, "head -c 100000 /dev/zero", inspect=True)
        self.assertIn("Truncated", result["output"])
        self.assertLess(len(result["output"]), 16100)

    def run_event(self, pull, *issues):
        event = self.root / "event.json"
        branch = pull.get("head", {}).get("ref", "topic")
        run = {
            "head_sha": "current",
            "head_branch": branch,
            "pull_requests": [],
            "head_repository": {"owner": {"login": "author"}, "id": 8},
        }
        event.write_text(json.dumps({"workflow_run": run}))
        live = {
            "title": "fix: increment",
            "body": "",
            "labels": [],
            "base": {"ref": "main"},
            **pull,
            "head": {"ref": branch, "sha": "current", "repo": {"id": 8}, **pull.get("head", {})},
        }
        with (
            patch.dict(os.environ, GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY="owner/repo"),
            patch.object(
                quality, "gh", side_effect=[json.dumps(item) for item in ([live], *issues)]
            ) as api,
        ):
            quality.main()
        return api

    def test_unrelated_or_stale_request(self):
        for fields in (
            {"head": {"sha": "older"}},
            {"head": {"repo": {"id": 9}}},
            {"base": {"ref": "other"}},
        ):
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ValueError, "triggering head"),
            ):
                self.run_event({"title": "docs: example", **fields})

    def test_live_exemptions(self):
        for pull in (
            {"title": "docs: example"},
            {"labels": [{"name": "Docs"}]},
            {"head": {"ref": "sync/upstream-main", "sha": "current"}},
        ):
            with self.subTest(pull=pull):
                self.assertEqual(self.run_event(pull).call_count, 1)
        with self.assertRaisesRegex(ValueError, "Expected one"):
            self.run_event({})
        with self.assertRaisesRegex(ValueError, "Expected one"):
            self.run_event({"body": "Closes #1 Fixes #2"})

    def test_live_closing_issue_and_offline_dependencies(self):
        def check_export(ticket, root):
            self.assertEqual(ticket, {"body": BODY})
            for command in (
                "pytest -q tests/server/test_mcp_idempotency.py",
                "cd web && pnpm --version && vitest run src/lib/adminView.test.ts",
            ):
                result = quality.sandbox(root, command)
                self.assertEqual(result["exit"], 0, result["output"])

        issue = {"body": BODY, "title": "hidden"}
        with patch.object(quality, "verify", side_effect=check_export) as verify:
            api = self.run_event({"body": "Refs #1 Fixes #2"}, issue, issue)
        verify.assert_called_once()
        self.assertEqual(api.call_args_list[1].args, ("api", "repos/owner/repo/issues/2"))

    def test_isolated_replay(self):
        inspect = {"inspect": 'test ! -e .git && test -z "$GITHUB_EVENT_PATH" && cat increment.py'}
        with patch.object(quality, "model", side_effect=[inspect, FIX, {"AC-1": True}]) as model:
            quality.verify({"body": BODY + "- ~~AC-2 retired~~"}, self.root)
        messages = model.call_args_list[1].args[0]
        self.assertEqual(messages[1], {"role": "user", "content": BODY + "- ~~AC-2 retired~~"})
        self.assertEqual(json.loads(messages[-1]["content"]), {"exit": 0, "output": "print(1)\n"})
        self.assertEqual(self.source.read_text(), "print(1 + 1)\n")

    def test_extra_context_never_reaches_agent(self):
        with patch.object(quality, "model") as model:
            for field in ("chat", "diff", "review", "pr_description", "title"):
                with self.assertRaisesRegex(ValueError, "only the issue body"):
                    quality.verify({"body": BODY, field: "hint"}, self.root)
            model.assert_not_called()

    def test_green_baseline(self):
        self.source.write_text("print(2)\n")
        with (
            patch.object(quality, "model", return_value=FIX),
            self.assertRaisesRegex(ValueError, "reproduce"),
        ):
            quality.verify({"body": BODY}, self.root)

    def test_missing_grade(self):
        with (
            patch.object(quality, "model", side_effect=[FIX, {}]),
            self.assertRaisesRegex(ValueError, "Unproven"),
        ):
            quality.verify({"body": BODY}, self.root)


if __name__ == "__main__":
    unittest.main()
