"""Offline model fixture, real isolated replay."""

import json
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

    def test_isolated_replay(self):
        inspect = {"inspect": 'test ! -e .git && test -z "$GITHUB_EVENT_PATH" && cat increment.py'}
        with patch.object(quality, "model", side_effect=[inspect, FIX, {"AC-1": True}]) as model:
            quality.verify({"body": BODY}, self.root)
        messages = model.call_args_list[1].args[0]
        self.assertEqual(messages[1], {"role": "user", "content": BODY})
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
