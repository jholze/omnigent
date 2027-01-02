"""Redaction of MCP feedback text: what must never be stored, and how long it may take."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from urllib.parse import quote

import pytest

from omnigent.server.mcp_feedback_scrub import SCRUB_INPUT_MAX_CHARS, scrub_text


@pytest.mark.parametrize(
    ("raw", "scrubbed"),
    [
        (r"C:\Users\sam\Documents\payroll.xlsx", "<path>"),
        (r"C:\Users\Sam Doe\Documents\pay roll.xlsx", "<path>"),
        (r"\\server\share\payroll", "<path>"),
        ("open ~/payroll.txt now", "open <path> now"),
        ("reports/q3/payroll.csv", "<path>"),
        ("see /secret.txt.", "see <path>."),
        ("at /home/sam/My Documents/pay roll.xlsx failed", "at <path> failed"),
        ("folder /home/sam/My Documents is gone", "folder <path> is gone"),
        (r"/home/sam/pay\ roll is gone", "<path> is gone"),
        ("/home/sam/my documents", "<path>"),
        ("/home/sam/my old documents is gone", "<path> is gone"),
        ("%2Fhome%2Fsam%2Fpayroll.csv", "<path>"),
        ("%252Fhome%252Fsam", "<path>"),
        ("GET /v1/sessions call works", "GET <path> call works"),
        ("'/home/sam/pay roll' is gone", "'<path>' is gone"),
        ("wrote /tmp/a.txt and sent it", "wrote <path> and sent it"),
        ("GET https://example.com/t/s3cr3t/x failed", "GET <url> failed"),
        ("AKIAIOSFODNN7EXAMPLE", "<token>"),
        ("glpat-abcdefghij1234567890", "<token>"),
        ("npm_abcdefghijklmnopqrstuvwxyz0123456789", "<token>"),
        ("oa_cred_ab-cd_ef-gh", "<token>"),
        ("use Vb3_xY-k9Q_pLm-Zt7Rw_aa here", "use <token> here"),
        ("use abcdefghij0123456789 here", "use <token> here"),
        ("-----BEGIN RSA PRIVATE KEY-----\nabc\ndef", "<token>"),
        ("mail sam%40example.com", "mail <email>"),
        ("create_session started no turn in 12 tries", None),
    ],
)
def test_paths_tokens_and_addresses_are_replaced_in_any_text(
    raw: str, scrubbed: str | None
) -> None:
    assert scrub_text(raw, 300) == (raw if scrubbed is None else scrubbed)


@pytest.mark.parametrize(
    ("raw", "scrubbed"),
    [
        ("Authorization: Basic c2FtOnMzY3I=", "Authorization: [REDACTED]"),
        ("Authorization: token ab-cd_ef gh\nnext line", "Authorization: [REDACTED] next line"),
        (
            'Authorization: Digest username="sam", realm="r", response="a-b"\nnext line',
            "Authorization: [REDACTED] next line",
        ),
        (
            'Authorization: Digest username="sam",\n  response="a-b"\nnext line',
            "Authorization: [REDACTED] next line",
        ),
        (
            """curl -H 'Authorization: Digest username="sam", response="a-b"' failed""",
            "curl -H 'Authorization: [REDACTED]",
        ),
        (
            "curl -H 'Authorization: Basic ab-cd' failed",
            "curl -H 'Authorization: [REDACTED] failed",
        ),
        (
            "{'Authorization': 'token ab-cd ef', 'x': 1}",
            "{'Authorization': '[REDACTED]', 'x': 1}",
        ),
        (r'"Authorization": "Basic ab\"cd ef", "x": 1', '"Authorization": "[REDACTED]", "x": 1'),
        ("Proxy-Authorization: Negotiate ab cd", "Proxy-Authorization: [REDACTED]"),
        ("Authorization Basic ab-cd ef", "Authorization <token>"),
        ("Cookie: id=ab-cd; theme=dark\nnext line", "Cookie: <token> next line"),
        ("sent Basic c2FtOnMzY3I= there", "sent Basic <token> there"),
        ("the basic functionality needs authorization", None),
    ],
)
def test_the_whole_value_of_a_credential_header_is_removed(raw: str, scrubbed: str | None) -> None:
    """AC-7: only ``Bearer`` has a one-word value; other schemes go on after the first word."""
    assert scrub_text(raw, 300) == (raw if scrubbed is None else scrubbed)


@pytest.mark.parametrize(
    "unit",
    [
        "cookie:",
        "cookie:\n ",
        "authorization",
        "Basic ",
        "aA1-",
        "a.",
        "a-",
        "a/",
        "a@",
        "a%40",
        "/a A ",
        "'a",
        "token ",
        "aA1",
    ],
)
def test_a_huge_text_costs_no_more_than_the_input_cap(unit: str) -> None:
    """Quadratic patterns needed minutes for this; the limit leaves room for a busy machine."""
    huge = unit * 500_000
    started = time.perf_counter()
    scrubbed = scrub_text(huge, 200, argument_values=[huge])
    assert time.perf_counter() - started < 2
    assert scrubbed is None or len(scrubbed) <= 200


@pytest.mark.parametrize(
    "secret",
    [
        "glpat-abcdefghij1234567890",
        "sam.doe@example.com",
        "password='correct horse battery staple'",
        "/home/sam/pay roll/final list.xlsx",
        "https://example.com/t/s3cr3t",
    ],
)
def test_a_secret_split_by_the_input_cap_is_still_removed(secret: str) -> None:
    for visible in range(1, len(secret)):
        filler = "https://example.com/x " * SCRUB_INPUT_MAX_CHARS
        text = filler[: SCRUB_INPUT_MAX_CHARS - visible - 1] + " " + secret + " tail" * 50
        # The filler shrinks a lot, so the cut position is well inside the stored length.
        scrubbed = scrub_text(text, SCRUB_INPUT_MAX_CHARS) or ""
        words = set(scrubbed.replace("<url>", "").replace("…", "").split())
        assert words <= {"<path>", "http", "https:", "h", "ht", "htt", "https"}, (visible, words)


def test_an_argument_value_split_by_the_input_cap_is_still_removed() -> None:
    title = "Quarterly bonus plan for the whole sales team " * 3
    for visible in (5, 20, 31, 32, 33, 60, 100):
        text = "ok " * SCRUB_INPUT_MAX_CHARS
        text = text[: SCRUB_INPUT_MAX_CHARS - visible] + title + "tail " * 50
        scrubbed = scrub_text(text, SCRUB_INPUT_MAX_CHARS, argument_values=[title]) or ""
        assert set(scrubbed.split()) <= {"ok", "o", "<value>", "ok<value>", "o<value>"}


def test_argument_values_are_replaced_in_every_form() -> None:
    arguments = [
        "  Alpha Plan ",
        {"Beta Key": [42, 3.5, "x"]},
        "M\u00fcller & Co",
        'say "hi"\nnow',
        True,
        None,
    ]
    message = (
        "Alpha Plan, Beta Key, 42 of 1420, 3.5, x in max, M%C3%BCller%20%26%20Co, "
        'M\\u00fcller & Co, say \\"hi\\"\\nnow, True'
    )
    assert scrub_text(message, 300, argument_values=arguments) == (
        "<value>, <value>, <value> of 1420, <value>, <value> in max, <value>, <value>, "
        "<value>, True"
    )


@pytest.mark.parametrize(
    "encode",
    [
        lambda text: text,
        lambda text: quote(text, safe=""),
        lambda text: json.dumps(text)[1:-1],
        lambda text: repr(text)[1:-1],
    ],
    ids=["raw", "url", "json", "repr"],
)
def test_an_argument_value_with_an_email_is_replaced_as_a_whole(
    encode: Callable[[str], str],
) -> None:
    value = 'Notiz für max.muster@example.com\nPetra "Falke"\' Abfindung'
    message = f"bad title {encode(value)}"
    assert scrub_text(message, 300, argument_values=[value]) == "bad title <value>"


@pytest.mark.parametrize(
    ("local", "domain"),
    [
        ("max.muster", "example.com"),
        ("max.muster", "a" * 40 + ".example.com"),
        ("m" * 40, "example.com"),
    ],
)
def test_a_value_cut_inside_its_email_is_replaced(local: str, domain: str) -> None:
    value = f"Kundin Petra Falke {local}@{domain} wegen Abfindung"
    # A start shorter than 32 characters or a cut in a long local part is not recognized.
    for length in range(max(32, value.index("@") + 8), len(value) + 1):
        scrubbed = scrub_text(f"bad title {value[:length]}", 300, argument_values=[value])
        assert scrubbed == "bad title <value>", length


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        (
            f"to=max%40{'a' * 40}.example.com%2Cpetra.falke%40example.com",
            "to=<email>",
        ),
        (
            f"open /Users/sam/Angebot Petra Meyer petra@{'a' * 40}.example.com.pdf failed",
            "open <path> failed",
        ),
    ],
    ids=["second-address", "path-with-spaces"],
)
def test_a_long_domain_does_not_weaken_other_rules(text: str, scrubbed: str) -> None:
    assert scrub_text(text, 300) == scrubbed


@pytest.mark.parametrize("separator", [",", ", ", ";", "%2C", "%20"])
@pytest.mark.parametrize("encode", [str, quote, lambda text: quote(text, safe="")])
@pytest.mark.parametrize("domain", ["a" * 40, "MailServerDepartmentGermanyBerlin01"])
def test_no_address_of_a_list_is_kept(
    encode: Callable[[str], str], separator: str, domain: str
) -> None:
    names = ["max.muster", "petra.falke", "jan+12345-67890", "lena.koch"]
    addresses = separator.join(f"{name}@{domain}.example.com" for name in names)
    scrubbed = scrub_text(f"to={encode(addresses)} failed", 300)
    assert scrubbed is not None
    assert scrubbed.startswith("to=<email>") and scrubbed.endswith(" failed")
    assert not [name for name in ("max", "petra", "jan", "lena") if name in scrubbed]


def test_a_domain_given_as_an_argument_does_not_keep_the_local_part() -> None:
    scrubbed = scrub_text("no user max@example.com", 300, argument_values=["example.com"])
    assert scrubbed == "no user <email>"


def test_a_value_cut_short_by_the_message_is_replaced() -> None:
    title = "Quarterly bonus plan for the whole sales team"
    assert scrub_text(f"bad title {title[:40]}...", 300, argument_values=[title]) == (
        "bad title <value>..."
    )


def test_a_short_value_does_not_damage_public_names() -> None:
    known = {"session_files_read", "session_id"}
    message = "session_files_read: read failed, session_id is required"
    assert scrub_text(message, 300, argument_values=["read", "session"], known_names=known) == (
        "session_files_read: <value> failed, session_id is required"
    )


def test_too_many_argument_values_drop_the_message() -> None:
    assert scrub_text("bad item 7", 300, argument_values=[list(range(100_000))]) is None


def test_lone_surrogates_do_not_break_storing() -> None:
    assert scrub_text("bad \ud800 text", 300, argument_values=["\udfff"]) == "bad <value> text"


@pytest.mark.parametrize(
    "text",
    [
        "API key: Bearer SyntheticCanary",
        "token password = SyntheticCanary",
        "password: ```a SyntheticCanary```",
        "pass_word: `correct SyntheticCanary horse`",
        "aPi\u200b_kEy：SyntheticCanary",
    ],
)
def test_formatted_values_are_redacted_before_masking(text: str) -> None:
    assert "SyntheticCanary" not in (scrub_text(text, 200, argument_values=["pass", "API"]) or "")


@pytest.mark.timeout(5)
def test_long_malformed_credentials_are_bounded() -> None:
    for unit in ("pass_word\n", "API\u00a0 - ", "password=`" + "\\`" * 2000, "token ", "a."):
        text = unit * (1_000_000 // len(unit))
        result = scrub_text(text, 200, argument_values=["\u200b", "password"])
        assert result is None or len(result) <= 200
