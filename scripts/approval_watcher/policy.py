"""Fail-closed allow-list for ``session.awaiting_decision`` cards.

No I/O beyond path checks and the packaged approval policy, so tests can feed
command strings directly. A card is approved only when a command can be
extracted, every program in it is on the allow-list, every argument passes
the path, secret, and network checks, and the server's own approval policy
does not object either. Anything else is reported.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from omnigent.policies.approval_policy import (
    ApprovalPolicy,
    ShellWord,
    decide,
    load_global_policy,
    shell_words,
)
from omnigent.policies.builtins._shell import UnsupportedShellSyntax, split_command_segments

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_FIXED_LOCAL_ROOTS = ("/tmp", "/private/tmp")
_FIXED_LOCAL_FILES = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})

# A program named by absolute path is trusted only from these directories.
_TRUSTED_BIN_DIRS = frozenset(
    {"/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin", "/sbin", "/usr/sbin"}
)

# Codex command approvals carry the command only inside the message.
_CODEX_COMMAND_PHASE = "codex_command_approval"
_CODEX_COMMAND_POLICY = "codex_native_command_approval"
_CODEX_MESSAGE_RE = re.compile(r"\A\s*Codex wants to run \*\*(?P<command>.+)\*\*\s*\Z", re.DOTALL)

_MAX_SHELL_DEPTH = 3

# Programs without an option that reads, writes, or runs anything by itself.
_PLAIN_TOOLS = frozenset(
    {"echo", "pwd", "test", "[", "true", "false", "basename", "dirname", "realpath"}
)


@dataclass(frozen=True)
class _Options:
    """The options one read-only tool may use; any other option is reported.

    :param flags: Short letters without a value.
    :param values: Short letters that always take a value, attached or as the next word.
    :param long_flags: Long options without a value.
    :param long_values: Long options accepted only as ``--name=value``.
    :param count: Accept ``-20`` as a line or commit count.
    """

    flags: str = ""
    values: str = ""
    long_flags: frozenset[str] = frozenset()
    long_values: frozenset[str] = frozenset()
    count: bool = False


# No recursion (it would read .env), no -f (reads a pattern file), no --include.
_GREP_OPTIONS = _Options(
    flags="EFGPivwxcnlLqsoHhab",
    values="eABCm",
    long_flags=frozenset({"--ignore-case", "--line-number", "--count", "--only-matching"}),
    long_values=frozenset({"--color", "--context", "--max-count"}),
)
_READ_TOOL_OPTIONS = {
    "ls": _Options(
        flags="aAlhtrRSF1dGisnpc",
        long_flags=frozenset({"--all"}),
        long_values=frozenset({"--color"}),
    ),
    "cat": _Options(flags="nbsevtAET"),
    "head": _Options(flags="qv", values="nc", long_values=frozenset({"--lines"}), count=True),
    "tail": _Options(flags="qvf", values="nc", long_values=frozenset({"--lines"}), count=True),
    "wc": _Options(flags="lwcmL"),
    "diff": _Options(flags="uqwbBi", values="U", long_flags=frozenset({"--brief", "--unified"})),
    "grep": _GREP_OPTIONS,
    "egrep": _GREP_OPTIONS,
    "fgrep": _GREP_OPTIONS,
}
# No --hidden/-u/-L (secret or linked files), --pre, or --hostname-bin.
_RG_OPTIONS = _Options(
    flags="inNlcowFSsvxPUqHIp",
    values="eABCmtTg",
    long_flags=frozenset(
        {
            "--files",
            "--ignore-case",
            "--line-number",
            "--files-with-matches",
            "--count",
            "--fixed-strings",
            "--no-heading",
            "--heading",
            "--stats",
            "--json",
            "--multiline",
        }
    ),
    long_values=frozenset({"--color", "--context", "--max-count", "--type", "--glob", "--sort"}),
)
# A glob or type makes rg search hidden files too, so only plain source files pass.
_RG_TYPES = frozenset(
    {"py", "ts", "js", "css", "html", "md", "markdown", "rust", "go", "swift", "kotlin"}
)
_RG_GLOB_RE = re.compile(
    r"^(?:\*\*/)?\*\.(?:py|pyi|ts|tsx|js|jsx|mjs|css|html|md|rst|rs|go|swift|kt)$"
)
_FIND_TESTS_WITH_VALUE = frozenset(
    {"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth"}
    | {"-size", "-mtime", "-mmin"}
)
_FIND_WORDS = frozenset(
    {"-not", "!", "-o", "-or", "-a", "-and", "(", ")", "-empty", "-prune", "-print", "-print0"}
)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_SHELL_FLAG_LETTERS = frozenset("lcexu")
_SHELL_LONG_FLAGS = frozenset({"--login", "--noprofile", "--norc"})
_INTERPRETERS = frozenset({"python", "python3", "node", "deno", "bun", "ruby", "perl", "php"})
# Interpreter options that run code given on the command line.
_INLINE_CODE_LETTERS = frozenset("ceEpr")
_INLINE_CODE_LONG_FLAGS = frozenset({"--eval", "--print", "--command"})
_VERSIONED_PROGRAM_RE = re.compile(r"^(python|node|ruby|perl|php)[\d.]+$")
# curl options that neither send data, follow redirects, nor read a config file.
_CURL_SHORT_FLAGS = frozenset("sSfiIv46")
_CURL_LONG_FLAGS = frozenset(
    {
        "--silent",
        "--show-error",
        "--fail",
        "--fail-with-body",
        "--include",
        "--head",
        "--verbose",
        "--ipv4",
        "--ipv6",
    }
)
_CURL_OPTIONS_WITH_VALUE = {
    "-m": "--max-time",
    "-o": "--output",
    "-w": "--write-out",
    "-X": "--request",
    "--connect-timeout": "--connect-timeout",
}
_LOOPBACK_URL_RE = re.compile(
    r"^(?:https?://)?(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:[/?#][^\s\\{}\[\]]*)?$"
)
# The server policy knows fewer programs than this file; these verdicts mean
# "not on my list", and the guards below decide such a command instead.
_SERVER_POLICY_UNKNOWN = frozenset({"r2.unknown_command", "r2.git_other"})
_SERVER_POLICY_NETWORK = frozenset({"r2.network_command", "r3.protected_port"})

_SAFE_ENV_NAME_RE = re.compile(
    r"^(?:CI|TERM|NO_COLOR|FORCE_COLOR|COLUMNS|LINES|LANG|LC_[A-Z]+|TZ)$"
)

# Read-only git inspection. Every other subcommand and option reports. Values
# are accepted only where git itself always consumes the next word.
_GIT_HISTORY_OPTIONS = _Options(
    flags="pswbuzicmMCU0123456789",
    values="nSG",
    long_flags=frozenset(
        {
            "--abbrev-commit",
            "--all",
            "--cached",
            "--check",
            "--cherry-pick",
            "--count",
            "--decorate",
            "--exit-code",
            "--first-parent",
            "--follow",
            "--graph",
            "--left-right",
            "--merges",
            "--name-only",
            "--name-status",
            "--no-color",
            "--no-ext-diff",
            "--no-merges",
            "--no-patch",
            "--no-renames",
            "--numstat",
            "--oneline",
            "--patch",
            "--quiet",
            "--reverse",
            "--shortstat",
            "--staged",
            "--stat",
            "--summary",
            "--text",
        }
    ),
    long_values=frozenset(
        {
            "--abbrev",
            "--after",
            "--author",
            "--before",
            "--color",
            "--date",
            "--decorate",
            "--diff-filter",
            "--format",
            "--grep",
            "--max-count",
            "--pretty",
            "--since",
            "--skip",
            "--stat",
            "--unified",
            "--until",
        }
    ),
)
_GIT_SUBCOMMAND_OPTIONS = {
    "diff": _GIT_HISTORY_OPTIONS,
    "log": _GIT_HISTORY_OPTIONS,
    "show": _GIT_HISTORY_OPTIONS,
    "rev-list": _GIT_HISTORY_OPTIONS,
    "status": _Options(
        flags="sb",
        long_flags=frozenset({"--short", "--branch", "--porcelain", "--ignored"}),
        long_values=frozenset({"--porcelain", "--untracked-files"}),
    ),
    "rev-parse": _Options(
        long_flags=frozenset(
            {
                "--abbrev-ref",
                "--git-common-dir",
                "--git-dir",
                "--is-inside-work-tree",
                "--short",
                "--show-prefix",
                "--show-toplevel",
                "--verify",
            }
        ),
        long_values=frozenset({"--short"}),
    ),
    "ls-files": _Options(
        flags="comdstu",
        long_flags=frozenset(
            {"--cached", "--deleted", "--exclude-standard", "--modified", "--others", "--stage"}
        ),
    ),
    "ls-tree": _Options(
        flags="rdtl", long_flags=frozenset({"--name-only", "--full-tree", "--long"})
    ),
    "blame": _Options(flags="wlesc", values="L"),
    "describe": _Options(
        long_flags=frozenset(
            {"--all", "--always", "--dirty", "--exact-match", "--long", "--tags"}
        ),
        long_values=frozenset({"--abbrev"}),
    ),
    "merge-base": _Options(long_flags=frozenset({"--all", "--fork-point", "--is-ancestor"})),
    "shortlog": _Options(flags="sne"),
    # No -e: the first plain word must be the pattern, every later one a path.
    "grep": _Options(
        flags="niwlLcEFGPhHIoqv",
        values="ABCm",
        long_flags=frozenset({"--cached", "--count", "--ignore-case", "--line-number"}),
    ),
}
_GIT_GLOBAL_OPTIONS_WITH_VALUE = frozenset({"-C"})
_GIT_GLOBAL_FLAGS = frozenset({"--no-pager", "-P"})
_GIT_GLOBAL_PATH_PREFIXES = ("--git-dir=", "--work-tree=")

_UV_FLAGS = frozenset({"-q", "--quiet", "--frozen", "--locked", "--offline", "--no-sync"})
_UV_OPTIONS_WITH_VALUE = frozenset({"--project", "--directory", "--package"})
# npm ignores an option it does not know and takes the next word as its
# subcommand, so each program accepts only its own options.
_NODE_PM_FLAGS = {
    "npm": frozenset({"-s", "--silent", "--if-present"}),
    "pnpm": frozenset({"-r", "--recursive", "-s", "--silent", "--if-present"}),
}
_NODE_PM_OPTIONS_WITH_VALUE = {
    "npm": frozenset({"-C", "--prefix"}),
    "pnpm": frozenset({"--filter", "-F", "-C", "--dir", "--prefix"}),
}
_NODE_PM_DIRECTORY_OPTIONS = frozenset({"-C", "--dir", "--prefix"})
_PYTEST_PATH_OPTIONS = frozenset({"-c", "--config-file", "--rootdir", "--confcutdir"})
_PYTEST_LONG_OPTIONS_WITH_VALUE = frozenset(
    {
        "--config-file",
        "--rootdir",
        "--confcutdir",
        "--override-ini",
        "--maxfail",
        "--tb",
        "--durations",
        "--deselect",
        "--ignore",
        "--ignore-glob",
        "--junitxml",
        "--junit-xml",
        "--log-file",
        "--import-mode",
        "--capture",
        "--color",
        "--log-level",
        "--log-cli-level",
        "--durations-min",
    }
)
# Long flags without a value. Any other long option is reported.
_PYTEST_LONG_FLAGS = frozenset(
    {
        "--lf",
        "--last-failed",
        "--ff",
        "--failed-first",
        "--nf",
        "--new-first",
        "--sw",
        "--stepwise",
        "--co",
        "--collect-only",
        "--exitfirst",
        "--verbose",
        "--quiet",
        "--no-header",
        "--no-summary",
        "--showlocals",
        "--strict-markers",
        "--strict-config",
        "--disable-warnings",
        "--setup-show",
        "--runxfail",
        "--doctest-modules",
    }
)
# pytest writes these report files; the target must be /tmp or /dev/null.
_PYTEST_OUTPUT_FILE_OPTIONS = frozenset({"--junitxml", "--junit-xml", "--log-file"})
# Short options: no-value flags may cluster (-qx); value options may attach (-ra, -pno:x).
_PYTEST_SHORT_FLAGS = frozenset("qvxslh")
_PYTEST_SHORT_WITH_VALUE = frozenset("ckmnoprW")
# ini keys that move imports, collection, or config outside the command line.
_PYTEST_RISKY_INI_KEYS = frozenset(
    {
        "pythonpath",
        "testpaths",
        "rootdir",
        "confcutdir",
        "addopts",
        "required_plugins",
        "cache_dir",
        "log_file",
    }
)
# Programs that run project code or config from the cwd; a cd out of the
# workspace reports them. git counts: a foreign repo's config runs programs.
_PROJECT_TOOLS = frozenset({"npm", "pnpm", "uv", "just", "pytest", "ruff", "git"})
_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Grouping, globs and braces outside quotes; a lone "[" is the test program.
# zsh runs code from a trailing "(...)" qualifier, so no parenthesis passes.
_QUOTED_RE = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*\"""", re.DOTALL)
_SHELL_PATTERN_RE = re.compile(r"[(){}*?]|\[(?!\s)|(?<=[^\s;|&])\[")
# zsh reads "echo<1-2>/tmp/x" as one glob word, not as two redirects.
_ZSH_NUMERIC_GLOB_RE = re.compile(r"<[0-9]*-[0-9]*>")
# Shell parameter expansion: ${...}, $NAME, $1, $?, $'...', $"...", $[...].
_EXPANSION_RE = re.compile(r"\$(?![\s|)]|$)")
_NODE_PM_SUBCOMMANDS = frozenset({"test", "t", "run", "run-script", "ls", "list", "why"})
_NODE_PM_SCRIPTS = frozenset({"test", "lint", "typecheck", "type-check", "check", "format:check"})
_JUST_LISTING_FLAGS = frozenset({"-l", "--list", "--summary"})
_RUFF_FLAGS = frozenset(
    {
        "-q",
        "--quiet",
        "-v",
        "--verbose",
        "-e",
        "--exit-zero",
        "--check",
        "--diff",
        "--force-exclude",
        "--no-cache",
        "--no-fix",
        "--preview",
        "--show-files",
        "--statistics",
    }
)
_RUFF_OPTIONS_WITH_VALUE = frozenset(
    {"--select", "--extend-select", "--ignore", "--output-format", "--target-version"}
)
_MAX_BASE_DIRS = 32

_TIMEOUT_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")

_SECRET_TOKEN_RE = re.compile(
    r"(?i)"
    r"(?:^|[/\\])\.ssh(?:$|[/\\])"
    r"|id_(?:rsa|dsa|ecdsa|ed25519)"
    r"|(?:^|[/\\=:])\.env(?:rc)?(?![A-Za-z0-9])"
    r"|credential"
    r"|\.netrc|\.npmrc|\.pypirc|\.git-credentials|\.pgpass|(?:^|[/\\=:])auth\.json$"
    r"|(?:^|[/\\])\.(?:aws|gnupg|kube|docker|codex)(?:$|[/\\])"
    r"|(?:^|[/\\])\.config[/\\](?:gh|gcloud)(?:$|[/\\])"
    r"|(?:^|[/\\])\.omnigent(?:$|[/\\])"
    r"|secret|token|passw(?:or)?d|keychain"
    r"|\.(?:pem|p12|pfx|key|keystore|jks)$"
)
_DESTRUCTIVE_SQL_RE = re.compile(
    r"(?i)\b(?:drop|truncate)\s+(?:table|database|schema|index)\b|\bdelete\s+from\b"
)
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"]*")
_SCP_REMOTE_RE = re.compile(r"^[\w.+-]+@[\w.-]+:")
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass(frozen=True)
class Decision:
    """Verdict for one card.

    :param approve: True only when every allow-list rule passed.
    :param reason: Short, secret-free explanation, e.g. ``"git push"``.
    :param command: Extracted command text, or ``None`` when absent.
    """

    approve: bool
    reason: str
    command: str | None = None


def extract_command(data: dict[str, Any]) -> str | None:
    """Return the inspectable shell command on a card, or ``None``.

    Sources, in order: an explicit ``command`` field on ``data`` or
    ``data.request``, then the Codex command-approval message. Other
    cards (Claude ``wants to call **Bash**``, forms, plans) carry no
    command in the webhook payload and yield ``None``.
    """
    request = data.get("request") if isinstance(data.get("request"), dict) else {}
    for source in (data, request):
        explicit = source.get("command")
        if isinstance(explicit, str) and explicit.strip():
            return explicit
        if isinstance(explicit, list) and explicit and all(isinstance(p, str) for p in explicit):
            return shlex.join(explicit)
    phase = request.get("phase") or data.get("phase")
    policy_name = request.get("policy_name") or data.get("policy_name")
    if phase != _CODEX_COMMAND_PHASE and policy_name != _CODEX_COMMAND_POLICY:
        return None
    message = request.get("message") or data.get("message")
    if not isinstance(message, str):
        return None
    match = _CODEX_MESSAGE_RE.match(message)
    return match.group("command") if match else None


def _schema_has_fields(schema: Any) -> bool:
    if not schema:
        return False
    if not isinstance(schema, dict):
        return True
    properties = schema.get("properties")
    return bool(properties) or bool(schema.get("required"))


def evaluate_card(data: dict[str, Any], *, workspace_roots: Sequence[str]) -> Decision:
    """Decide one ``session.awaiting_decision`` ``data`` object."""
    if not isinstance(data, dict):
        return Decision(False, "payload data is not an object")
    request = data.get("request") if isinstance(data.get("request"), dict) else {}
    schema = data.get("requestedSchema", request.get("requestedSchema"))
    if _schema_has_fields(schema):
        return Decision(False, "card asks for form fields; not a command card")
    command = extract_command(data)
    if command is None:
        return Decision(False, "no inspectable command on card")
    # Check every cwd the card carries (data and request); null means absent.
    # Empty or relative values would resolve against the watcher's own cwd.
    cwds = [source.get("cwd") for source in (data, request) if source.get("cwd") is not None]
    for cwd in cwds:
        if not isinstance(cwd, str) or not cwd or not os.path.isabs(cwd):
            return Decision(False, "card cwd outside workspace", command)
        if not _is_under_roots(cwd, workspace_roots):
            return Decision(False, "card cwd outside workspace", command)
    # /tmp is fine for ls/cat, but project tools there would run foreign code.
    cwd_outside_workspace = any(
        not _is_under_roots(cwd, workspace_roots, include_fixed_roots=False) for cwd in cwds
    )
    decision = evaluate_command(
        command,
        workspace_roots=workspace_roots,
        cwd_outside_workspace=cwd_outside_workspace,
        cwds=cwds,
    )
    return Decision(decision.approve, decision.reason, command)


@dataclass
class _WalkState:
    """State shared by every segment of one command, nested ``-c`` scripts included.

    :param cwd_outside_workspace: True once any ``cd`` left the workspace roots
        (``/tmp`` counts as outside here), so later project tools could run
        a foreign project's scripts or config. Never reset: a later ``cd``
        back may sit in a subshell or behind ``||`` and not take effect.
    """

    cwd_outside_workspace: bool = False
    # Resolved candidates for the current directory: the card cwd, else every
    # workspace root (the agent's cwd is not in the payload); each cd adds more.
    base_dirs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Scope:
    """What a project-directory check needs: the roots and the current base dirs."""

    workspace_roots: Sequence[str]
    base_dirs: Sequence[str]


def evaluate_command(
    command: str,
    *,
    workspace_roots: Sequence[str],
    cwd_outside_workspace: bool = False,
    cwds: Sequence[str] = (),
) -> Decision:
    """Apply the allow-list to one shell command string.

    :param cwd_outside_workspace: True when the command starts in a directory
        outside the workspace roots (for example a card ``cwd`` under ``/tmp``).
    :param cwds: Absolute directories the command may start in (the card's
        cwd values). Relative project paths are resolved against each of
        them, else against each workspace root.
    """
    starts = list(cwds) or list(workspace_roots)
    starts = [start for start in starts if start and os.path.isabs(start)]
    state = _WalkState(
        cwd_outside_workspace=cwd_outside_workspace,
        base_dirs=[os.path.realpath(start) for start in starts],
    )
    reason = _command_violation(command, workspace_roots, depth=0, state=state)
    if reason is not None:
        return Decision(False, reason, command if isinstance(command, str) else None)
    return Decision(True, "local command passed allow-list", command)


def _command_violation(
    command: str, workspace_roots: Sequence[str], *, depth: int, state: _WalkState
) -> str | None:
    if not isinstance(command, str) or not command.strip():
        return "empty command"
    if depth > _MAX_SHELL_DEPTH:
        return "shell nesting too deep"
    if "[redacted]" in command:
        return "command contained a credential"
    if "$(" in command or "`" in command or "<(" in command or ">(" in command:
        return "command substitution is not inspectable"
    if _EXPANSION_RE.search(command):
        return "shell variable expansion is not inspectable"
    if _DESTRUCTIVE_SQL_RE.search(command):
        return "destructive SQL"
    if any(
        (char.isspace() and char not in " \t\n") or char < "\t" or "\ud800" <= char <= "\udfff"
        for char in command
    ):
        return "control character in command"
    unquoted = _QUOTED_RE.sub("_", command)
    if _SHELL_PATTERN_RE.search(unquoted) or _ZSH_NUMERIC_GLOB_RE.search(unquoted):
        return "unquoted glob, brace or parenthesis is not inspectable"
    try:
        # Comments, here-documents and line continuations raise here.
        segments = split_command_segments(command)
    except UnsupportedShellSyntax:
        return "shell syntax is not inspectable"
    if not segments:
        return "empty command"
    for segment in segments:
        reason = _segment_violation(segment, workspace_roots, depth, state)
        if reason is not None:
            return reason
    return None


def _segment_violation(
    segment: str, workspace_roots: Sequence[str], depth: int, state: _WalkState
) -> str | None:
    try:
        words = shell_words(segment)
    except ValueError:
        return "command does not parse"
    argv: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word.brace or word.expands:
            return "shell expansion is not inspectable"
        if word.redirect:
            index += 1
            target = words[index] if index < len(words) else None
            # Never part of argv: "< /bin/echo whoami" runs whoami.
            reason = _redirect_violation(word.text, target, workspace_roots, state.base_dirs)
            if reason is not None:
                return reason
        else:
            argv.append(word.text)
        index += 1
    # Quoted, "CI=x/run.sh" is a program path, so a slash is not accepted. After a
    # wrapper or "uv run" the word is always a program; env handles its own.
    while argv and _ENV_ASSIGNMENT_RE.match(argv[0]):
        if not _SAFE_ENV_NAME_RE.match(argv[0].split("=", 1)[0]) or "/" in argv[0]:
            return "environment override"
        argv = argv[1:]
    if not argv:
        return None
    return _argv_violation(argv, workspace_roots, depth, state)


def _redirect_violation(
    operator: str,
    target: ShellWord | None,
    workspace_roots: Sequence[str],
    base_dirs: Sequence[str],
) -> str | None:
    """Check one redirect; an input file gets the same checks as ``cat <file>``."""
    if target is None or target.redirect or target.brace or target.expands:
        return "redirection target is not inspectable"
    if operator.endswith("&") and re.fullmatch(r"[0-9]+|-", target.text):
        return None
    if ">" in operator:
        if is_approvable_output_path(target.text):
            return None
        return "output redirection outside /tmp"
    if operator.endswith("&"):
        return "redirection target is not inspectable"
    return (
        _token_violation(target.text, workspace_roots)
        or _symlink_violation(target.text, workspace_roots, base_dirs)
        or _server_policy_violation("cat", [target.text], workspace_roots)
    )


@functools.cache
def _server_policy() -> ApprovalPolicy:
    return load_global_policy(None)


def _server_policy_violation(
    name: str, args: list[str], workspace_roots: Sequence[str]
) -> str | None:
    """Second opinion from the approval policy the server applies to Claude cards.

    It sees the unwrapped program, so ``uv run git ...`` is judged as ``git ...``.
    """
    roots = [*workspace_roots, *_FIXED_LOCAL_ROOTS]
    verdict = decide(_server_policy(), "Bash", {"command": shlex.join([name, *args])}, roots)
    if verdict.outcome == "allow" or verdict.rule_id in _SERVER_POLICY_UNKNOWN:
        return None
    if name == "curl" and verdict.rule_id in _SERVER_POLICY_NETWORK:
        return None
    return f"approval policy {verdict.rule_id}"


def is_approvable_output_path(target: str) -> bool:
    """True when an approved command may write to *target* (``/tmp`` or a null device)."""
    if target in _FIXED_LOCAL_FILES:
        return True
    return os.path.isabs(target) and _is_under_roots(target, ())


def _argv_violation(
    words: list[str],
    workspace_roots: Sequence[str],
    depth: int,
    state: _WalkState,
) -> str | None:
    """Check one simple command: program on the allow-list, arguments local."""
    program, args = words[0], words[1:]
    if _SECRET_TOKEN_RE.search(program):
        return "secret-looking path or word"
    name = _program_name(program)
    if name is None:
        return "program path is not a trusted system binary"
    if name in _WRAPPERS:
        inner = _WRAPPERS[name](args)
        if isinstance(inner, str):
            return inner
        return _argv_violation(inner, workspace_roots, depth, state)
    if name in _SHELLS:
        script = _shell_script(args)
        if script is None:
            return f"{name} without an inspectable -c script"
        return _command_violation(script, workspace_roots, depth=depth + 1, state=state)
    if name == "gh":
        return "gh talks to a non-local host"
    if name in _INTERPRETERS:
        if _has_inline_code_flag(args):
            return f"inline code via {name}"
        return f"{name} is not on the allow-list"
    if name in _PROJECT_TOOLS and state.cwd_outside_workspace:
        return f"{name} with cwd outside the workspace"
    options = _READ_TOOL_OPTIONS.get(name)
    if options is not None:
        plain_words = _plain_words(name, args, options)
        if isinstance(plain_words, str):
            return plain_words
    guard = _TOOL_GUARDS.get(name)
    workspace_guard = _WORKSPACE_TOOL_GUARDS.get(name)
    if not (guard or workspace_guard or options or name in _PLAIN_TOOLS):
        return f"{name} is not on the allow-list"
    for token in args:
        reason = _token_violation(token, workspace_roots) or _symlink_violation(
            token, workspace_roots, state.base_dirs
        )
        if reason is not None:
            return reason
    reason = _server_policy_violation(name, args, workspace_roots)
    if reason is not None:
        return reason
    if workspace_guard is not None:
        result = workspace_guard(args, _Scope(workspace_roots, tuple(state.base_dirs)))
    elif guard is not None:
        result = guard(args)
    else:
        return None
    if name == "cd" and result is None:
        return _apply_cd(args[0], workspace_roots, state)
    if isinstance(result, list):
        if name == "uv":
            for directory in _uv_directories(args[: len(args) - len(result)]):
                reason = _apply_cd(directory, workspace_roots, state)
                if reason is not None:
                    return reason
        return _argv_violation(result, workspace_roots, depth, state)
    return result


def _apply_cd(target: str, workspace_roots: Sequence[str], state: _WalkState) -> str | None:
    """Add where ``cd target`` may lead to the base dirs, following symlinks.

    The old directories stay candidates, because the ``cd`` may fail, be
    skipped by ``||``, or end with its subshell. The cwd counts as outside
    the workspace when any candidate resolves outside the roots.
    """
    added = _joined_dirs(state.base_dirs, target)
    state.base_dirs = list(dict.fromkeys([*state.base_dirs, *added]))
    if len(state.base_dirs) > _MAX_BASE_DIRS:
        return "too many cd commands to track"
    state.cwd_outside_workspace = state.cwd_outside_workspace or any(
        not _is_under_roots(base, workspace_roots, include_fixed_roots=False)
        for base in state.base_dirs
    )
    return None


def _joined_dirs(base_dirs: Sequence[str], target: str) -> list[str]:
    """Resolved directories *target* may name, seen from each base dir."""
    if target.startswith("~"):
        target = os.path.expanduser(target)
    if os.path.isabs(target):
        return [os.path.realpath(target)]
    return [os.path.realpath(os.path.join(base, target)) for base in base_dirs]


def _program_name(program: str) -> str | None:
    """Basename for a bare or trusted-path program, else ``None``."""
    if "$" in program or "~" in program:
        return None
    if "/" in program:
        # ".." may cross a link, so the file started is not the one named here.
        if ".." in program.split("/"):
            return None
        directory = os.path.dirname(os.path.normpath(program))
        if directory not in _TRUSTED_BIN_DIRS:
            return None
        program = os.path.basename(program)
    return _VERSIONED_PROGRAM_RE.sub(r"\1", program)


def _short_flag_cluster(arg: str) -> frozenset[str] | None:
    """Letters of a ``-abc`` cluster, or ``None`` when *arg* is not one."""
    if re.fullmatch(r"-[A-Za-z]+", arg):
        return frozenset(arg[1:])
    return None


def _has_inline_code_flag(args: list[str]) -> bool:
    """True when an option before the script/module runs inline code.

    A combined cluster counts too, so ``-lc``, ``-Ic``, ``-we`` and ``-pe``
    are all inline code.
    """
    for arg in args:
        if arg in _INLINE_CODE_LONG_FLAGS:
            return True
        letters = _short_flag_cluster(arg)
        if letters is None:
            if arg.startswith("--"):
                continue
            return False
        if letters & _INLINE_CODE_LETTERS:
            return True
        if "m" in letters:
            return False
    return False


def _shell_script(args: list[str]) -> str | None:
    """Return the script of ``<shell> -<flags with c> '<script>'``, else ``None``."""
    has_command_flag = False
    for index, arg in enumerate(args):
        if arg in _SHELL_LONG_FLAGS:
            continue
        letters = _short_flag_cluster(arg)
        if letters is not None:
            if not letters <= _SHELL_FLAG_LETTERS:
                return None
            has_command_flag = has_command_flag or "c" in letters
            continue
        # Extra positional arguments after the script would become $0, $1...
        if not has_command_flag or index != len(args) - 1:
            return None
        return arg
    return None


# Wrappers return the inner argv to evaluate, or a reason to report.
WrapperResult = list[str] | str


def _unwrap_env(args: list[str]) -> WrapperResult:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {"-i", "--ignore-environment", "--"}:
            index += 1
        elif arg == "-u":
            index += 2
        elif arg.startswith("--unset="):
            index += 1
        elif _ENV_ASSIGNMENT_RE.match(arg):
            if not _SAFE_ENV_NAME_RE.match(arg.split("=", 1)[0]):
                return "environment override"
            index += 1
        elif arg.startswith("-"):
            return f"env option {arg} is not on the allow-list"
        else:
            return args[index:]
    return "env without a command prints the environment"


def _unwrap_nohup(args: list[str]) -> WrapperResult:
    return args if args else "nohup without a command"


def _unwrap_timeout(args: list[str]) -> WrapperResult:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        arg = args[index]
        if arg in {"-s", "-k"}:
            index += 2
        elif arg.startswith(("--signal=", "--kill-after=")) or arg in {
            "--foreground",
            "--preserve-status",
            "-v",
            "--verbose",
        }:
            index += 1
        else:
            return f"timeout option {arg} is not on the allow-list"
    if index >= len(args) or not _TIMEOUT_DURATION_RE.match(args[index]):
        return "timeout without a duration"
    inner = args[index + 1 :]
    return inner if inner else "timeout without a command"


def _unwrap_nice(args: list[str]) -> WrapperResult:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        arg = args[index]
        if arg == "-n":
            index += 2
        elif re.fullmatch(r"-\d+", arg) or arg.startswith("--adjustment="):
            index += 1
        else:
            return f"nice option {arg} is not on the allow-list"
    inner = args[index:]
    return inner if inner else "nice without a command"


_WRAPPERS: dict[str, Callable[[list[str]], WrapperResult]] = {
    "env": _unwrap_env,
    "nohup": _unwrap_nohup,
    "timeout": _unwrap_timeout,
    "nice": _unwrap_nice,
}


def _plain_words(name: str, args: list[str], options: _Options) -> list[str] | str:
    """Return the words that are not options, or a reason when an option is unknown."""
    words: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            return [*words, *args[index:]]
        if arg == "-" or not arg.startswith("-"):
            words.append(arg)
        elif arg.startswith("--"):
            long_name, has_value, _value = arg.partition("=")
            if long_name not in (options.long_values if has_value else options.long_flags):
                return f"{name} option {long_name} is not on the allow-list"
        elif not (options.count and arg[1:].isdigit()):
            rest = arg[1:].lstrip(options.flags) if options.flags else arg[1:]
            if rest and rest[0] not in options.values:
                return f"{name} option -{rest[0]} is not on the allow-list"
            if len(rest) == 1:
                if index < len(args) and args[index].startswith("-"):
                    return f"{name} option -{rest} is followed by another option"
                index += 1
    return words


# Tool guards return ``None`` (allowed), a reason, or an inner argv to evaluate.
GuardResult = list[str] | str | None


def _guard_git(args: list[str], scope: _Scope) -> GuardResult:
    # -C / --git-dir / --work-tree pick whose .git/config runs (fsmonitor, diff.external).
    # Options after -C are relative to it, so -C may not be combined with another one.
    directories = [
        arg
        for arg in args
        if arg in _GIT_GLOBAL_OPTIONS_WITH_VALUE or arg.startswith(_GIT_GLOBAL_PATH_PREFIXES)
    ]
    if "-C" in directories[1:] or (len(directories) > 1 and directories[0] == "-C"):
        return "git -C with another directory option is not inspectable"
    index = 0
    base_dirs = scope.base_dirs
    while index < len(args):
        arg = args[index]
        if arg in _GIT_GLOBAL_OPTIONS_WITH_VALUE:
            value = args[index + 1] if index + 1 < len(args) else None
            reason = _workspace_dir_violation(value, scope)
            if value is None or reason is not None:
                return f"git {arg}: {reason}"
            base_dirs = _joined_dirs(scope.base_dirs, value)
            index += 2
        elif arg.startswith(_GIT_GLOBAL_PATH_PREFIXES):
            name, value = arg.split("=", 1)
            reason = _workspace_dir_violation(value, scope)
            if reason is not None:
                return f"git {name}: {reason}"
            index += 1
        elif arg in _GIT_GLOBAL_FLAGS:
            index += 1
        elif arg.startswith("-"):
            return f"git option {arg} is not on the allow-list"
        else:
            break
    if index >= len(args):
        return None
    subcommand, sub_args = args[index], args[index + 1 :]
    options = _GIT_SUBCOMMAND_OPTIONS.get(subcommand)
    if options is None:
        return f"git {subcommand} is not on the allow-list"
    words = _plain_words(f"git {subcommand}", sub_args, options)
    if isinstance(words, str):
        return words
    # git expands globs, escapes and ":(magic)" itself, which could name a secret file.
    pathspecs = words[1:] if subcommand == "grep" else words
    if any(word.startswith(":") or set(word) & set("*?[\\") for word in pathspecs):
        return "git pathspec pattern is not inspectable"
    for word in words:
        reason = _symlink_violation(word, scope.workspace_roots, base_dirs)
        if reason is not None:
            return reason
    if subcommand == "diff":
        return _git_diff_violation(words, base_dirs, bool(set(directories) - {"-C"}))
    return None


def _git_diff_violation(
    words: list[str], base_dirs: Sequence[str], has_repository_option: bool
) -> str | None:
    """Report a ``git diff`` that may compare plain files, untracked ``.env`` included.

    git does that by itself when a path is outside the work tree or when it
    does not run in a repository.
    """
    if any(word.startswith(("/", "~")) for word in words):
        return "git diff of an absolute path may leave the repository"
    if len(words) < 2:
        return None
    if has_repository_option or not all(_is_in_repository(base) for base in base_dirs):
        return "git diff of two paths outside a repository"
    return None


def _is_in_repository(directory: str) -> bool:
    while not os.path.lexists(os.path.join(directory, ".git")):
        parent = os.path.dirname(directory)
        if parent == directory:
            return False
        directory = parent
    return True


def _guard_cd(args: list[str]) -> GuardResult:
    # Bare cd and cd - jump to $HOME / OLDPWD, which later relative paths would hide.
    # A leading + or - picks an entry of the shell's directory stack.
    if len(args) != 1 or not args[0] or args[0][0] in "+-":
        return "cd needs exactly one local directory"
    # The shell drops ".." from the text before it follows links; realpath does not.
    if ".." in args[0].split("/"):
        return "cd target with .. is not inspectable"
    if not _path_is_local(args[0], ()) and not os.path.isabs(args[0]):
        return "cd target outside workspace and /tmp"
    return None


def _guard_find(args: list[str]) -> GuardResult:
    index = 0
    while index < len(args):
        if args[index] in _FIND_TESTS_WITH_VALUE:
            index += 2
        elif args[index].startswith("-") and args[index] not in _FIND_WORDS:
            return f"find {args[index]} is not on the allow-list"
        else:
            index += 1
    return None


def _guard_rg(args: list[str]) -> GuardResult:
    words = _plain_words("rg", args, _RG_OPTIONS)
    if isinstance(words, str):
        return words
    if not all(_RG_GLOB_RE.match(glob) for glob in _rg_values(args, "g", "--glob")):
        return "rg glob is not a plain source suffix"
    if not _RG_TYPES.issuperset(_rg_values(args, "t", "--type")):
        return "rg type is not a plain source type"
    return None


def _rg_values(args: list[str], letter: str, long_name: str) -> list[str]:
    """Every value given to one rg option, attached or as the next word."""
    values: list[str] = []
    for index, arg in enumerate(args):
        if arg.startswith(f"{long_name}="):
            values.append(arg.split("=", 1)[1])
        elif re.match(rf"-[{_RG_OPTIONS.flags}]*{letter}", arg):
            following = args[index + 1] if index + 1 < len(args) else ""
            values.append(arg.split(letter, 1)[1] or following)
    return values


def _guard_curl(args: list[str]) -> GuardResult:
    """Plain GET/HEAD requests to loopback; every option must be known."""
    has_target = False
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if not arg.startswith("-"):
            if not _LOOPBACK_URL_RE.match(arg):
                return "network target outside localhost"
            has_target = True
            continue
        if arg in _CURL_LONG_FLAGS:
            continue
        name, value = arg, None
        if not arg.startswith("--"):
            # -so/dev/null: flags may precede one option that takes the rest as its value.
            rest = arg[1:].lstrip("".join(_CURL_SHORT_FLAGS))
            if not rest and len(arg) > 1:
                continue
            name, value = f"-{rest[:1]}", rest[1:] or None
        option = _CURL_OPTIONS_WITH_VALUE.get(name) or (
            name if name in _CURL_OPTIONS_WITH_VALUE.values() else None
        )
        if option is None:
            return f"curl option {name} is not on the allow-list"
        if value is None:
            value = args[index] if index < len(args) else ""
            index += 1
        if not _is_curl_value_safe(option, value):
            return f"curl {option} value is not on the allow-list"
    return None if has_target else "network tool without an inspectable target"


def _is_curl_value_safe(option: str, value: str) -> bool:
    if option == "--output":
        return is_approvable_output_path(value)
    if option == "--request":
        return value in {"GET", "HEAD"}
    if option == "--write-out":
        # @file reads the format from a file; %output{file} writes one.
        return bool(value) and not value.startswith("@") and "%output" not in value
    return re.fullmatch(r"\d+(?:\.\d+)?", value) is not None


def _option_value(args: list[str], index: int) -> tuple[str, str | None, int]:
    """Split ``--opt value`` / ``--opt=value``: (name, value, next index)."""
    arg = args[index]
    if arg.startswith("--") and "=" in arg:
        name, value = arg.split("=", 1)
        return name, value, index + 1
    value = args[index + 1] if index + 1 < len(args) else None
    return arg, value, index + 2


def _workspace_dir_violation(value: str | None, scope: _Scope) -> str | None:
    """A project directory must resolve inside a workspace root; /tmp does not count.

    Relative values are joined to every base dir and resolved with realpath,
    so a workspace symlink to ``/tmp/x`` is outside. realpath also resolves
    every existing parent of a path that does not exist yet.
    """
    # A value like "-C" is read as the next option by some tools.
    if not value or "$" in value or value.startswith("-"):
        return "project directory is not inspectable"
    if value.startswith("~"):
        value = os.path.expanduser(value)
    if os.path.isabs(value):
        if _is_under_roots(value, scope.workspace_roots, include_fixed_roots=False):
            return None
        return "project directory outside workspace"
    normalized = os.path.normpath(value)
    if normalized == ".." or normalized.startswith("../"):
        return "project directory outside workspace"
    if not scope.base_dirs:
        return "project directory is not inspectable without a workspace"
    for base in scope.base_dirs:
        resolved = os.path.realpath(os.path.join(base, value))
        if not _is_under_roots(resolved, scope.workspace_roots, include_fixed_roots=False):
            return "project directory outside workspace"
    return None


def _guard_uv(args: list[str], scope: _Scope) -> GuardResult:
    index = 0
    seen_run = False
    # uv resolves the other directory options from --directory.
    base_dirs = list(scope.base_dirs)
    for directory in _uv_directories(args):
        base_dirs.extend(_joined_dirs(scope.base_dirs, directory))
    scope = _Scope(scope.workspace_roots, tuple(dict.fromkeys(base_dirs)))
    while index < len(args):
        arg = args[index]
        name = arg.split("=", 1)[0] if arg.startswith("--") else arg
        if arg in _UV_FLAGS:
            index += 1
        elif name in _UV_OPTIONS_WITH_VALUE:
            name, value, index = _option_value(args, index)
            if name == "--package":
                if value is None or not _PACKAGE_NAME_RE.match(value):
                    return "uv --package needs a plain package name"
            else:
                reason = _workspace_dir_violation(value, scope)
                if reason is not None:
                    return reason
        elif arg.startswith("-"):
            return f"uv option {arg} is not on the allow-list"
        elif not seen_run:
            if arg != "run":
                return f"uv {arg} is not on the allow-list"
            seen_run = True
            index += 1
        else:
            return args[index:]
    return "uv without run <command>"


def _uv_directories(args: list[str]) -> list[str]:
    """Values of ``--directory``, where uv starts the inner command."""
    directories: list[str] = []
    for index, arg in enumerate(args):
        if arg.startswith("--directory="):
            directories.append(arg.split("=", 1)[1])
        elif arg == "--directory" and index + 1 < len(args):
            directories.append(args[index + 1])
    return directories


def _guard_node_package_manager(program: str, args: list[str], scope: _Scope) -> GuardResult:
    # npm/pnpm read config options on either side of the subcommand, so scan
    # every argument up to a literal "--" (after which they go to the script).
    index = 0
    subcommand: str | None = None
    # Words that reach the script, which runs in the directory an option names.
    script_args: list[str] = []
    base_dirs = list(scope.base_dirs)
    while index < len(args):
        arg = args[index]
        if arg == "--" and subcommand not in {None, "run", "run-script"}:
            # The script's own options (--fix, --config) are unknown here.
            if any(script_arg.startswith("-") for script_arg in args[index + 1 :]):
                return "package script option is not inspectable"
            script_args.extend(args[index + 1 :])
            break
        name = arg.split("=", 1)[0] if arg.startswith("--") else arg
        if arg in _NODE_PM_FLAGS[program]:
            index += 1
        elif name in _NODE_PM_OPTIONS_WITH_VALUE[program]:
            name, value, index = _option_value(args, index)
            if name in _NODE_PM_DIRECTORY_OPTIONS:
                reason = _workspace_dir_violation(value, scope)
                if reason is None and value is not None:
                    base_dirs.extend(_joined_dirs(scope.base_dirs, value))
            elif value is None or value.startswith(("/", "~", "-")) or ".." in value:
                reason = "package filter must name a workspace package"
            else:
                reason = None
            if reason is not None:
                return reason
        elif arg.startswith("-"):
            return f"package manager option {arg} is not on the allow-list"
        elif subcommand is None:
            if arg not in _NODE_PM_SUBCOMMANDS:
                return f"package manager {arg} is not on the allow-list"
            subcommand = arg
            index += 1
        elif subcommand in {"run", "run-script"}:
            if arg not in _NODE_PM_SCRIPTS:
                return f"package script {arg} is not on the allow-list"
            subcommand = "test"
            index += 1
        else:
            script_args.append(arg)
            index += 1
    if subcommand in {"run", "run-script"}:
        return "package manager run without a script"
    script_scope = _Scope(scope.workspace_roots, tuple(dict.fromkeys(base_dirs)))
    for script_arg in script_args:
        reason = _workspace_dir_violation(script_arg, script_scope)
        if reason is not None:
            return reason
    return None if subcommand is not None else "package manager without a subcommand"


def _guard_pytest(args: list[str], scope: _Scope) -> GuardResult:
    """Test paths, config, rootdir, plugins and import paths stay in the workspace."""
    # pytest expands @file into more arguments (fromfile_prefix_chars); unreadable here.
    if any(arg.startswith("@") for arg in args):
        return "pytest @argfile reads arguments from a file"
    index = 0
    while index < len(args):
        arg = args[index]
        reason: str | None = None
        if arg.startswith("--") and arg != "--":
            name = arg.split("=", 1)[0]
            if name == "--basetemp":
                # pytest rm -rf's the basetemp directory before the run.
                return "pytest --basetemp deletes that directory"
            if name in _PYTEST_LONG_OPTIONS_WITH_VALUE:
                name, value, index = _option_value(args, index)
                reason = _pytest_option_violation(name, value, scope)
            elif arg in _PYTEST_LONG_FLAGS:
                index += 1
            else:
                return f"pytest option {name} is not on the allow-list"
        elif arg.startswith("-") and len(arg) > 1 and arg != "--":
            letter = arg[1]
            if letter in _PYTEST_SHORT_WITH_VALUE:
                # argparse reads -c=x as -c x; strip "=" so the value is checked as given.
                attached = arg[2:].lstrip("=")
                if arg[2:] and not attached:
                    return f"pytest {arg} without a value"
                value = attached or (args[index + 1] if index + 1 < len(args) else None)
                index += 1 if attached else 2
                reason = _pytest_option_violation(f"-{letter}", value, scope)
            elif set(arg[1:]) <= _PYTEST_SHORT_FLAGS:
                index += 1
            else:
                return f"pytest option {arg} is not on the allow-list"
        else:
            if arg != "--":
                reason = _workspace_dir_violation(arg.split("::", 1)[0], scope)
            index += 1
        if reason is not None:
            return reason
    return None


def _pytest_option_violation(name: str, value: str | None, scope: _Scope) -> str | None:
    if value is None:
        return f"pytest {name} without a value"
    if value.startswith("@"):
        return "pytest @argfile reads arguments from a file"
    if name in _PYTEST_PATH_OPTIONS:
        return _workspace_dir_violation(value, scope)
    if name in _PYTEST_OUTPUT_FILE_OPTIONS and not is_approvable_output_path(value):
        return f"pytest {name} writes outside /tmp"
    if name in {"-o", "--override-ini"}:
        key = value.split("=", 1)[0].strip().lower()
        if key in _PYTEST_RISKY_INI_KEYS:
            return f"pytest -o {key} can load code or config from elsewhere"
    if name == "-p" and not value.startswith("no:"):
        return "pytest -p loads a plugin"
    return None


def _guard_just(args: list[str]) -> GuardResult:
    # Recipes run arbitrary project commands, and "path/recipe" picks another justfile.
    if not args or not set(args) <= _JUST_LISTING_FLAGS:
        return "just may only list recipes"
    return None


def _guard_ruff(args: list[str], scope: _Scope) -> GuardResult:
    """``ruff check`` and ``ruff format --check|--diff`` on workspace paths, never writing."""
    subcommand = args[0] if args else ""
    if subcommand not in {"check", "format"}:
        return f"ruff {subcommand} is not on the allow-list"
    if subcommand == "format" and not {"--check", "--diff"} & set(args):
        return "ruff format rewrites files"
    # ruff expands @file into more arguments, such as --fix; unreadable here.
    if any(arg.startswith("@") for arg in args):
        return "ruff @argfile reads arguments from a file"
    index = 1
    while index < len(args):
        arg = args[index]
        if arg in _RUFF_FLAGS:
            index += 1
        elif arg.split("=", 1)[0] in _RUFF_OPTIONS_WITH_VALUE:
            _name, _value, index = _option_value(args, index)
        elif arg.startswith("-"):
            return f"ruff option {arg} is not on the allow-list"
        else:
            reason = _workspace_dir_violation(arg, scope)
            if reason is not None:
                return reason
            index += 1
    return None


def _guard_diff(args: list[str], scope: _Scope) -> GuardResult:
    """Two directories make diff print every file they share, ``.env`` included."""
    for arg in args:
        if any(os.path.isdir(directory) for directory in _joined_dirs(scope.base_dirs, arg)):
            return "diff of a directory reads files the command does not name"
    return None


_TOOL_GUARDS: dict[str, Callable[[list[str]], GuardResult]] = {
    "cd": _guard_cd,
    "find": _guard_find,
    "rg": _guard_rg,
    "curl": _guard_curl,
    "just": _guard_just,
}

# Guards that also need the workspace roots (project-directory options).
_WORKSPACE_TOOL_GUARDS: dict[str, Callable[[list[str], _Scope], GuardResult]] = {
    "uv": _guard_uv,
    "npm": functools.partial(_guard_node_package_manager, "npm"),
    "pnpm": functools.partial(_guard_node_package_manager, "pnpm"),
    "pytest": _guard_pytest,
    "ruff": _guard_ruff,
    "git": _guard_git,
    "diff": _guard_diff,
}


def _token_violation(token: str, workspace_roots: Sequence[str]) -> str | None:
    if _SECRET_TOKEN_RE.search(token):
        return "secret-looking path or word"
    if _SCP_REMOTE_RE.match(token):
        return "remote host target"
    for url in _URL_RE.findall(token):
        reason = _url_violation(url, workspace_roots)
        if reason is not None:
            return reason
    if _URL_RE.search(token):
        return None
    for candidate in _path_candidates(token):
        if "$" in candidate:
            return "unexpanded variable in path"
        if not _path_is_local(candidate, workspace_roots):
            return "path outside workspace and /tmp"
    return None


def _symlink_violation(
    token: str, workspace_roots: Sequence[str], base_dirs: Sequence[str]
) -> str | None:
    """Report a relative argument that names an existing link out of the local roots."""
    if os.path.isabs(token):
        return None
    for base in base_dirs:
        path = os.path.join(base, token)
        if os.path.lexists(path) and not _is_under_roots(path, workspace_roots):
            return "path outside workspace and /tmp"
    return None


def _url_violation(url: str, workspace_roots: Sequence[str]) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "unparseable URL"
    if parts.scheme.lower() == "file":
        if _path_is_local(parts.path, workspace_roots):
            return None
        return "file URL outside workspace"
    if (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
        return "network target outside localhost"
    return None


def _path_candidates(token: str) -> list[str]:
    values = [token]
    if (token.startswith("-") and "=" in token) or _ENV_ASSIGNMENT_RE.match(token):
        values = [token.split("=", 1)[1]]
    return [value for value in values if _looks_like_path(value)]


def _looks_like_path(value: str) -> bool:
    if not value:
        return False
    if value in {".", ".."}:
        return True
    return value.startswith(("/", "~", "./", "../", "$")) or "/" in value


def _path_is_local(path: str, workspace_roots: Sequence[str]) -> bool:
    if path in _FIXED_LOCAL_FILES:
        return True
    if path.startswith("~"):
        return _is_under_roots(os.path.expanduser(path), workspace_roots)
    if os.path.isabs(path):
        return _is_under_roots(path, workspace_roots)
    # Relative to the agent's cwd; escaping it with .. is not inspectable.
    normalized = os.path.normpath(path)
    return normalized != ".." and not normalized.startswith("../")


def _is_under_roots(
    path: str, workspace_roots: Sequence[str], *, include_fixed_roots: bool = True
) -> bool:
    # Never resolve against the watcher's own cwd: relative paths and roots fail.
    if not path or not os.path.isabs(path):
        return False
    fixed_roots = _FIXED_LOCAL_ROOTS if include_fixed_roots else ()
    real_roots = [
        os.path.realpath(root)
        for root in (*workspace_roots, *fixed_roots)
        if root and os.path.isabs(root)
    ]
    # Some tools drop ".." from the text, others follow links first; both must stay inside.
    return all(
        any(
            resolved == root or resolved.startswith(root.rstrip(os.sep) + os.sep)
            for root in real_roots
        )
        for resolved in {os.path.realpath(path), os.path.realpath(os.path.normpath(path))}
    )
