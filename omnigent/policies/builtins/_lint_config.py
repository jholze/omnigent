"""Lint/formatter configuration file detection for the approval policy.

Identifies file paths that point to linter, formatter, or type-checker
configuration files so that the approval classifier can flag writes to
those files as requiring human review before they go through.

The rationale: agents under time pressure tend to weaken a lint or
formatter rule rather than fixing the code, quietly degrading code
quality. Flagging those edits for human review — or blocking them
outright in projects that choose to — steers the agent back to the
right fix.

Design inspired by ECC config-protection.js
(https://github.com/affaan-m/ECC, MIT licence,
Copyright (c) 2026 Affaan Mustafa).
Re-implemented from scratch in Python for Omnigent's server-side
classifier; no code is copied from ECC.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# ---------------------------------------------------------------------------
# Protected basenames (exact, case-insensitive)
# ---------------------------------------------------------------------------
# Canonical names used by each tool at its default discovery path.
# Extended-name variants (eslint.config.base.mjs, .prettierrc.shared.yml …)
# are caught by the patterns below.
LINT_CONFIG_BASENAMES: frozenset[str] = frozenset(
    {
        # ESLint – legacy rc and v9 flat config
        ".eslintrc",
        ".eslintrc.js",
        ".eslintrc.cjs",
        ".eslintrc.mjs",
        ".eslintrc.json",
        ".eslintrc.yml",
        ".eslintrc.yaml",
        "eslint.config.js",
        "eslint.config.mjs",
        "eslint.config.cjs",
        "eslint.config.ts",
        "eslint.config.mts",
        "eslint.config.cts",
        ".eslintignore",
        # Prettier
        ".prettierrc",
        ".prettierrc.js",
        ".prettierrc.cjs",
        ".prettierrc.mjs",
        ".prettierrc.json",
        ".prettierrc.json5",
        ".prettierrc.yml",
        ".prettierrc.yaml",
        ".prettierrc.toml",
        ".prettierrc.ts",
        ".prettierrc.mts",
        ".prettierrc.cts",
        "prettier.config.js",
        "prettier.config.cjs",
        "prettier.config.mjs",
        "prettier.config.ts",
        "prettier.config.mts",
        "prettier.config.cts",
        ".prettierignore",
        # Biome
        "biome.json",
        "biome.jsonc",
        ".biome.json",
        ".biome.jsonc",
        # Ruff (Python)
        "ruff.toml",
        ".ruff.toml",
        # Other Python linters / formatters always lint-only
        ".flake8",
        "mypy.ini",
        ".mypy.ini",
        # Editor config
        ".editorconfig",
        # Stylelint
        ".stylelintrc",
        ".stylelintrc.json",
        ".stylelintrc.yml",
        ".stylelintrc.yaml",
        ".stylelintrc.js",
        ".stylelintrc.cjs",
        ".stylelintrc.mjs",
        "stylelint.config.js",
        "stylelint.config.cjs",
        "stylelint.config.mjs",
        "stylelint.config.ts",
        "stylelint.config.mts",
        "stylelint.config.cts",
        ".stylelintignore",
        # Pre-commit hooks config
        ".pre-commit-config.yaml",
        ".pre-commit-hooks.yaml",
        # setup.cfg is multi-purpose; handled via content inspection elsewhere,
        # but block it outright because a [flake8] section is very common there.
        "setup.cfg",
    }
)

# ---------------------------------------------------------------------------
# Extended-name patterns
# ---------------------------------------------------------------------------
# Monorepos split flat configs into shared bases imported by per-workspace
# leaves: eslint.config.base.mjs, .prettierrc.shared.yml …  Exact basename
# matching misses those; these patterns cover the extended forms.
LINT_CONFIG_PATTERNS: tuple[re.Pattern[str], ...] = (
    # eslint.config.<qualifier>.<ext>  /  .eslintrc.<qualifier>.<ext>
    re.compile(
        r"^(eslint\.config|\.eslintrc)(\.[A-Za-z0-9_-]+)*"
        r"\.(js|mjs|cjs|ts|mts|cts|json|jsonc|json5|yml|yaml|toml)$",
        re.IGNORECASE,
    ),
    # prettier.config.<qualifier>.<ext>  /  .prettierrc.<qualifier>.<ext>
    re.compile(
        r"^(prettier\.config|\.prettierrc)(\.[A-Za-z0-9_-]+)*"
        r"\.(js|mjs|cjs|ts|mts|cts|json|jsonc|json5|yml|yaml|toml)$",
        re.IGNORECASE,
    ),
    # stylelint.config.<qualifier>.<ext>  /  .stylelintrc.<qualifier>.<ext>
    re.compile(
        r"^(stylelint\.config|\.stylelintrc)(\.[A-Za-z0-9_-]+)*"
        r"\.(js|mjs|cjs|ts|mts|cts|json|jsonc|yml|yaml)$",
        re.IGNORECASE,
    ),
    # commitlint.config.<ext>
    re.compile(
        r"^commitlint\.config(\.[A-Za-z0-9_-]+)*\.(js|mjs|cjs|ts|mts|cts)$",
        re.IGNORECASE,
    ),
    # oxlint.config.<ext>
    re.compile(
        r"^oxlint\.config(\.[A-Za-z0-9_-]+)*\.(js|mjs|cjs|ts|mts|cts|json|jsonc)$",
        re.IGNORECASE,
    ),
)

# ---------------------------------------------------------------------------
# pyproject.toml lint-section detection
# ---------------------------------------------------------------------------
# [tool.ruff], [tool.ruff.lint], [tool.black], [tool.isort], [tool.mypy],
# [tool.flake8], [tool.pylint], [tool.pylint.*], [tool.bandit],
# [tool.coverage.*], [tool.pydocstyle]
_PYPROJECT_LINT_SECTION_RE = re.compile(
    r"^\s*\[tool\.(ruff|black|isort|mypy|flake8|pylint|bandit|coverage|"
    r"pydocstyle|autopep8|yapf|pep8|pycodestyle|pyflakes)\b",
    re.MULTILINE | re.IGNORECASE,
)


def is_lint_config_path(path: str) -> bool:
    """Return True when *path*'s basename names a lint/formatter config file.

    Checks are case-insensitive so ``ESLINTRC.JS`` is treated the same as
    ``.eslintrc.js`` on case-insensitive filesystems (macOS APFS/HFS+,
    Windows NTFS).

    ``pyproject.toml`` is intentionally *not* matched here because the file
    is multi-purpose; use :func:`pyproject_edit_touches_lint_section` to
    check whether a specific edit touches a lint section.
    """
    basename = path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    lower = basename.lower()
    if lower in LINT_CONFIG_BASENAMES or basename in LINT_CONFIG_BASENAMES:
        return True
    return any(pat.match(basename) for pat in LINT_CONFIG_PATTERNS)


def _text_has_lint_section(text: str) -> bool:
    return bool(_PYPROJECT_LINT_SECTION_RE.search(text))


def pyproject_edit_touches_lint_section(args: Mapping[str, Any]) -> bool:
    """Return True when a tool call writes to a pyproject.toml lint section.

    Covers three write-tool shapes:

    * ``Write`` — ``content`` field.
    * ``Edit`` — ``old_string`` / ``new_string`` fields.
    * ``MultiEdit`` — ``edits`` list whose entries carry ``old_string``
      / ``new_string``.

    Returns False when the tool input carries no recognisable content, so
    the caller can fall back to a safe default. Limits: shell writes
    (``sed -i``, redirects) are not inspected; the classification rule is
    not applied to those.
    """
    # Write tool
    content = args.get("content")
    if isinstance(content, str) and _text_has_lint_section(content):
        return True

    # Edit tool
    for key in ("old_string", "new_string"):
        text = args.get(key)
        if isinstance(text, str) and _text_has_lint_section(text):
            return True

    # MultiEdit tool
    edits = args.get("edits")
    if isinstance(edits, list):
        for edit in edits:
            if isinstance(edit, Mapping):
                for key in ("old_string", "new_string"):
                    text = edit.get(key)
                    if isinstance(text, str) and _text_has_lint_section(text):
                        return True

    return False
