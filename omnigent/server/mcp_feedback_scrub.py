"""Redaction for MCP feedback text: secrets, personal data, paths and argument values.

Everything here runs on the event loop with text an agent chose, so the input is cut
to :data:`SCRUB_INPUT_MAX_CHARS` before any pattern sees it, every pattern is linear,
and the work on argument values has a fixed budget.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Collection, Iterable, Mapping
from typing import Any
from urllib.parse import quote

from omnigent.process_logging import redact_log_text

SCRUB_INPUT_MAX_CHARS = 4000
#: Dropped from the end of cut text; longer than :data:`_ANCHOR_CHARS`, so an argument
#: value that the cut split is either recognized by its start or dropped here.
_CUT_MARGIN_CHARS = 64
_ANCHOR_CHARS = 32
_MAX_ARGUMENT_VALUES = 500
_MAX_ARGUMENT_CHARS = 64_000

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----.*?(?:-----END [A-Z ]{0,40}-----|\Z)", re.DOTALL
)
# Provider tokens that the shared log redaction does not know.
_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"(?:AKIA|ASIA|AGPA|AIDA|AROA)[A-Z0-9]{12,}"
    r"|(?:ogc_|github_pat_|gl[a-z]{2,6}-|npm_|pypi-|hf_|[spr]k_(?:live|test)_|whsec_|xapp-"
    r"|ya29\.|SG\.|do[opr]_v1_|hv[sbr]\.|glsa_|gsk_|xai-|pplx-|tvly-|nvapi-|dckr_pat_"
    r"|shp[a-z]{2}_|lin_api_|ntn_|figd_|ATATT|PMAK-|sntry[su]_|AGE-SECRET-KEY-|r8_"
    r"|sq0[a-z]{3}-)[\w.=-]{8,}"
    r")"
)
# A run of letters and digits this long is a key or an id, not a word.
_OPAQUE = re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{20,}")
# The lookbehind allows one start per run, which keeps a long run without "@" linear.
_EMAIL = re.compile(r"(?<![\w.+%-])[\w.+%-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?<![\w+.-])[A-Za-z][A-Za-z0-9+.-]{1,20}://[^\s\"'<>`]*")
_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}\b"
)
_HEX_ID = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_PREFIXED_ID = re.compile(r"\b(?:conv|sess|call|resp|msg|item|run|task)_[A-Za-z0-9]{6,}\b")
_LONG_NUMBER = re.compile(r"\b\d{5,}\b")
_WHITESPACE = re.compile(r"(\s+)")
_WORD = re.compile(r"\w+")
# Only for error messages: they may quote an argument value back.
_QUOTED = re.compile(r"'[^'\n]{1,200}'|\"[^\"\n]{1,200}\"|`[^`\n]{1,200}`")
_QUOTED_PHRASE = re.compile(r"(?<!\w)([\"'`])([^\"'`\n]{1,200})\1(?!\w)")
_FILE_EXTENSION = re.compile(r"\.[A-Za-z]\w{0,7}$")
_NEW_ROOT = re.compile(r"[/~<]|[A-Za-z]:[\\/]")
_OPENING = "([{\"'`"
_CLOSING = ")]}\"'`.,;:!?"
#: How many words after a path may still belong to it ("/a/My Documents/b.txt").
_PATH_WORDS = 4


def scrub_text(
    value: Any,
    max_chars: int,
    *,
    argument_values: Iterable[Any] | None = None,
    known_names: Collection[str] = frozenset(),
) -> str | None:
    """Redact secrets, replace ids, emails, URLs, paths and long numbers, and cap length.

    :param value: Free text from an agent or an error message; non-strings give ``None``.
        Only the first :data:`SCRUB_INPUT_MAX_CHARS` characters are read.
    :param max_chars: Length cap after normalizing, e.g. ``300``.
    :param argument_values: For an error message: the call's argument values. Each one,
        and every quoted fragment, becomes ``<value>``. With too many values to check,
        the message is dropped.
    :param known_names: Public tool and argument names, kept even where a value is part
        of one (``read`` in ``session_files_read``).
    :returns: The scrubbed text, or ``None`` when nothing is left.
    """
    if not isinstance(value, str):
        return None
    text = _storable(value[:SCRUB_INPUT_MAX_CHARS])
    was_cut = len(value) > SCRUB_INPUT_MAX_CHARS
    if argument_values is not None:
        echoed = _argument_strings(argument_values)
        if echoed is None:
            return None
        text = _mask_arguments(text, echoed, known_names)
    if was_cut:
        text = _drop_split_tail(text)
    if argument_values is not None:
        text = _QUOTED.sub("<value>", text)
    text = _PRIVATE_KEY.sub("<token>", text)
    text = redact_log_text(text, include_whitespace_credentials=True)
    text = _TOKEN.sub("<token>", text)
    text = _URL.sub("<url>", text)
    text = _EMAIL.sub("<email>", text)
    text = _UUID.sub("<id>", text)
    text = _PREFIXED_ID.sub("<id>", text)
    text = _HEX_ID.sub("<id>", text)
    text = _OPAQUE.sub("<token>", text)
    text = _QUOTED_PHRASE.sub(_scrub_quoted_path, text)
    text = _scrub_paths(text, was_cut=was_cut)
    text = _LONG_NUMBER.sub("<n>", text)
    text = _WHITESPACE.sub(" ", text).strip()
    if not text:
        return None
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def _storable(text: str) -> str:
    """*text* without lone surrogates, which JSON allows and UTF-8 does not."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _drop_split_tail(text: str) -> str:
    """Remove the end of cut text, where half a secret would no longer be recognized."""
    words = text[:-_CUT_MARGIN_CHARS].rsplit(None, 1)
    if len(words) < 2:
        return ""
    kept = words[0]
    for mark in "\"'`":
        line_start = kept.rfind("\n") + 1
        if kept.count(mark, line_start) % 2:
            kept = kept[: kept.rfind(mark)]
    return kept


def _argument_strings(values: Iterable[Any]) -> set[str] | None:
    """Texts under which argument values may be echoed; ``None`` when over budget.

    Walks nested values and keys. Numbers count; booleans and ``None`` say nothing.
    """
    found: set[str] = set()
    pending = list(values)
    seen = 0
    chars = 0
    while pending:
        value = pending.pop()
        seen += 1
        if seen > _MAX_ARGUMENT_VALUES:
            return None
        if isinstance(value, Mapping):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list | tuple):
            pending.extend(value)
        elif isinstance(value, str) or (
            isinstance(value, int | float) and not isinstance(value, bool)
        ):
            text = _storable(str(value).strip()[:SCRUB_INPUT_MAX_CHARS])
            chars += len(text)
            if chars > _MAX_ARGUMENT_CHARS:
                return None
            if text:
                # As is, percent-encoded in a route path, and escaped by JSON or repr().
                found |= {text, quote(text, safe=""), json.dumps(text)[1:-1], repr(text)[1:-1]}
    return found


def _mask_arguments(text: str, echoed: set[str], known_names: Collection[str]) -> str:
    """Replace each argument value in *text* with ``<value>``, in one pass over the original."""
    names = [match.span() for match in _WORD.finditer(text) if match.group() in known_names]
    name_starts = [start for start, _end in names]
    spans: list[tuple[int, int]] = []
    for argument in echoed:
        anchor = argument[:_ANCHOR_CHARS]
        start = text.find(anchor)
        while start >= 0:
            end = start + _shared_prefix(text, start, argument)
            index = bisect_right(name_starts, start) - 1
            in_name = index >= 0 and end <= names[index][1]
            if not in_name and (_distinctive(argument) or _stands_alone(text, start, end)):
                spans.append((start, end))
            start = text.find(anchor, end)
    parts: list[str] = []
    cursor = 0
    for start, end in sorted(spans):
        if start > cursor or not parts:
            parts += [text[cursor:start], "<value>"]
        cursor = max(cursor, end)
    return "".join(parts) + text[cursor:]


def _shared_prefix(text: str, start: int, argument: str) -> int:
    """How many characters of *argument* follow at *start*; a message may cut a value short."""
    low, high = min(len(argument), _ANCHOR_CHARS), len(argument)
    while low < high:
        middle = (low + high + 1) // 2
        if text.startswith(argument[:middle], start):
            low = middle
        else:
            high = middle - 1
    return low


def _distinctive(argument: str) -> bool:
    """Whether *argument* is replaced inside words too; a digit or "a" only on its own."""
    return len(argument) >= 3 and not argument.isdigit()


def _stands_alone(text: str, start: int, end: int) -> bool:
    before = text[start - 1] if start else " "
    after = text[end] if end < len(text) else " "
    return not (before.isalnum() or before == "_" or after.isalnum() or after == "_")


def _scrub_quoted_path(match: re.Match[str]) -> str:
    mark, phrase = match.groups()
    return f"{mark}<path>{mark}" if _is_path(phrase) else match.group(0)


def _is_path(word: str) -> bool:
    return ("/" in word or "\\" in word) and bool(word.strip("/\\"))


def _scrub_paths(text: str, *, was_cut: bool) -> str:
    """Replace every word with a slash or backslash, and the words a path continues in.

    This also hits phrases such as "and/or": a lost word is better than a stored path.
    """
    parts = _WHITESPACE.split(text)  # words at even positions, whitespace between them
    out: list[str] = []
    index = 0
    while index < len(parts):
        word = parts[index]
        if index % 2 == 0 and _is_path(word.lstrip(_OPENING).rstrip(_CLOSING)):
            opening = word[: len(word) - len(word.lstrip(_OPENING))]
            index = _path_end(parts, index, was_cut=was_cut)
            last = parts[index]
            out.append(f"{opening}<path>{last[len(last.rstrip(_CLOSING)) :]}")
        else:
            out.append(word)
        index += 1
    return "".join(out)


def _path_end(parts: list[str], index: int, *, was_cut: bool) -> int:
    """Position of the last word of the path that starts at *index*.

    A path with spaces goes on when one of the next words has a separator or a file
    extension, or directly follows with a capital ("/home/a/My Documents").
    """
    first = parts[index]
    if first.rstrip(_CLOSING) != first or _FILE_EXTENSION.search(first):
        return index
    end = index
    for position in range(index + 2, index + 2 + 2 * _PATH_WORDS, 2):
        if position >= len(parts):
            # The cut may have removed the part that shows where the path ends.
            return len(parts) - 1 if was_cut else end
        word = parts[position]
        core = word.rstrip(_CLOSING)
        if not core or "\n" in parts[position - 1] or _NEW_ROOT.match(core):
            break
        directly_after = position == end + 2
        escaped_space = directly_after and parts[end].endswith("\\")
        capital = directly_after and core[0].isupper()
        if _is_path(core) or _FILE_EXTENSION.search(core) or escaped_space or capital:
            end = position
        if core != word or _FILE_EXTENSION.search(core):
            break
    return end
