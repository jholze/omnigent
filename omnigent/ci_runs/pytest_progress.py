"""Turn pytest's terminal output and plugin events into run counts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

# ``tests/a.py ..F.s   [ 12%]``, ``..F.s  [ 12%]`` (``-q``, xdist).
_PROGRESS_LINE = re.compile(
    r"^(?:\S+\.py\s+)?(?P<chars>[.FEsxXRf]+)\s*\[\s*(?P<percent>\d+)%\]\s*$"
)
# ``tests/a.py::test_b PASSED  [ 12%]`` (``-v``).
_VERBOSE_LINE = re.compile(
    r"^(?P<nodeid>\S+::\S.*?)\s+(?P<outcome>PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)"
    r"(?:\s.*?)?\s*\[\s*(?P<percent>\d+)%\]\s*$"
)
# ``[gw3] [ 12%] PASSED tests/a.py::test_b`` (xdist ``-v``).
_XDIST_VERBOSE_LINE = re.compile(
    r"^\[gw\d+\]\s+\[\s*(?P<percent>\d+)%\]\s+"
    r"(?P<outcome>PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)\s+(?P<nodeid>\S+)"
)
_COLLECTED = re.compile(r"^collected (?P<total>\d+) items?")
_XDIST_COLLECTED = re.compile(r"^\d+ workers? \[(?P<total>\d+) items?\]")
# ``FAILED tests/a.py::test_b - AssertionError`` in the short test summary.
_SHORT_SUMMARY = re.compile(r"^(?P<outcome>FAILED|ERROR) (?P<nodeid>\S+)")
# ``==== 3 failed, 10 passed, 2 skipped in 1.23s ====`` or the ``-q`` form.
_FINAL_SUMMARY = re.compile(
    r"^=*\s*(?P<body>(?:\d+ [a-z]+(?:, )?)+) in [\d.]+s(?: \([^)]*\))?\s*=*$"
)
_SUMMARY_PART = re.compile(r"(?P<count>\d+) (?P<label>[a-z]+)")

_CHAR_OUTCOMES = {".": "passed", "F": "failed", "E": "errors", "s": "skipped", "x": "skipped"}
_CHAR_OUTCOMES["X"] = "passed"
_WORD_OUTCOMES = {
    "PASSED": "passed",
    "FAILED": "failed",
    "SKIPPED": "skipped",
    "ERROR": "errors",
    "XFAIL": "skipped",
    "XPASS": "passed",
}
_SUMMARY_LABELS = {
    "passed": "passed",
    "failed": "failed",
    "skipped": "skipped",
    "error": "errors",
    "errors": "errors",
    "xfailed": "skipped",
    "xpassed": "passed",
}
PLUGIN_OUTCOMES = frozenset({"passed", "failed", "skipped", "errors"})


@dataclass
class PytestProgress:
    """Counts read so far; ``final`` is set once pytest printed its summary line."""

    passed: int = 0
    failed: int = 0
    skipped: int = 0
    errors: int = 0
    total: int | None = None
    percent: int | None = None
    first_failure: str | None = None
    final: bool = False
    from_plugin: bool = False

    @property
    def done(self) -> int:
        """Tests with an outcome so far."""
        return self.passed + self.failed + self.skipped + self.errors

    def _count(self, outcome: str, nodeid: str | None = None) -> None:
        setattr(self, outcome, getattr(self, outcome) + 1)
        if outcome in ("failed", "errors") and nodeid and self.first_failure is None:
            self.first_failure = nodeid[:500]

    def feed_line(self, line: str) -> bool:
        """Read one line of pytest's output; returns whether anything changed."""
        text = line.rstrip("\r\n")
        if self.final:
            return False
        if match := _FINAL_SUMMARY.match(text):
            counts = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}
            for part in _SUMMARY_PART.finditer(match.group("body")):
                key = _SUMMARY_LABELS.get(part.group("label"))
                if key:
                    counts[key] += int(part.group("count"))
            self.passed, self.failed = counts["passed"], counts["failed"]
            self.skipped, self.errors = counts["skipped"], counts["errors"]
            self.final = True
            self.percent = 100
            return True
        if match := _SHORT_SUMMARY.match(text):
            if self.first_failure is None:
                self.first_failure = match.group("nodeid")[:500]
                return True
            return False
        if match := (_COLLECTED.match(text) or _XDIST_COLLECTED.match(text)):
            self.total = int(match.group("total"))
            return True
        if self.from_plugin:
            # The plugin already counted each outcome; text only adds the above.
            return False
        if match := (_VERBOSE_LINE.match(text) or _XDIST_VERBOSE_LINE.match(text)):
            self._count(_WORD_OUTCOMES[match.group("outcome")], match.group("nodeid"))
            self.percent = min(100, int(match.group("percent")))
            return True
        if match := _PROGRESS_LINE.match(text):
            for char in match.group("chars"):
                if outcome := _CHAR_OUTCOMES.get(char):
                    self._count(outcome)
            self.percent = min(100, int(match.group("percent")))
            return True
        return False

    def feed_plugin_event(self, raw: str) -> bool:
        """Read one JSON line from the pytest plugin; returns whether anything changed."""
        try:
            event = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(event, dict) or self.final:
            return False
        kind = event.get("event")
        if kind == "collected" and isinstance(event.get("total"), int):
            self.total = max(0, event["total"])
            return True
        outcome = event.get("outcome")
        if kind == "report" and isinstance(outcome, str) and outcome in PLUGIN_OUTCOMES:
            if not self.from_plugin:
                # Switch sources: drop counts already parsed from text.
                self.passed = self.failed = self.skipped = self.errors = 0
                self.from_plugin = True
            nodeid = event.get("nodeid")
            self._count(outcome, nodeid if isinstance(nodeid, str) else None)
            if self.total:
                self.percent = min(100, self.done * 100 // self.total)
            return True
        return False
