"""Unit tests for the lint/formatter config file detection helpers."""

from __future__ import annotations

import pytest

from omnigent.policies.builtins._lint_config import (
    is_lint_config_path,
    pyproject_edit_touches_lint_section,
)

# ---------------------------------------------------------------------------
# is_lint_config_path — exact basenames and patterns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        # ESLint legacy
        ".eslintrc",
        ".eslintrc.js",
        ".eslintrc.cjs",
        ".eslintrc.json",
        ".eslintrc.yml",
        ".eslintrc.yaml",
        # ESLint flat config (v9)
        "eslint.config.js",
        "eslint.config.mjs",
        "eslint.config.ts",
        # Prettier
        ".prettierrc",
        ".prettierrc.json",
        ".prettierrc.yml",
        "prettier.config.js",
        "prettier.config.mjs",
        # Biome
        "biome.json",
        "biome.jsonc",
        # Ruff
        "ruff.toml",
        ".ruff.toml",
        # Other Python linters
        ".flake8",
        "mypy.ini",
        ".mypy.ini",
        # Editor
        ".editorconfig",
        # Stylelint
        ".stylelintrc",
        ".stylelintrc.json",
        "stylelint.config.js",
        # Pre-commit
        ".pre-commit-config.yaml",
        # setup.cfg (flake8 is common there)
        "setup.cfg",
        # Ignore files (cheapest bypass)
        ".eslintignore",
        ".prettierignore",
        # Extended names (monorepo shared configs)
        "eslint.config.base.mjs",
        ".eslintrc.shared.json",
        "prettier.config.shared.cjs",
        "stylelint.config.local.ts",
        # Path with directory prefix
        "web/.eslintrc.json",
        "packages/core/eslint.config.ts",
    ],
)
def test_is_lint_config_path_blocked(path: str) -> None:  # AC1
    assert is_lint_config_path(path), f"expected {path!r} to be a protected lint config"


@pytest.mark.parametrize(
    "path",
    [
        # Regular source files
        "src/app.py",
        "index.ts",
        "README.md",
        # Build / test configs — explicitly NOT protected
        "vite.config.ts",
        "vitest.config.ts",
        "jest.config.js",
        "playwright.config.ts",
        "tsconfig.json",
        "webpack.config.js",
        "rollup.config.js",
        "babel.config.js",
        # pyproject.toml is multi-purpose; handled separately
        "pyproject.toml",
        # Package manifests
        "package.json",
        "setup.py",
        # Misc dotfiles that are not lint configs
        ".gitignore",
        ".gitattributes",
        ".npmrc",
        ".nvmrc",
        ".python-version",
        ".tool-versions",
        # Empty / bare names that might look similar
        "eslint",
        "prettier",
        "config.js",
    ],
)
def test_is_lint_config_path_allowed(path: str) -> None:  # AC1
    assert not is_lint_config_path(path), f"expected {path!r} to NOT be a protected lint config"


def test_is_lint_config_path_case_insensitive() -> None:  # AC1
    """Case-insensitive matching catches filesystem aliases on macOS/Windows."""
    assert is_lint_config_path(".ESLINTRC.JSON")
    assert is_lint_config_path("PRETTIER.CONFIG.MJS")
    assert is_lint_config_path("BIOME.JSON")


# ---------------------------------------------------------------------------
# pyproject_edit_touches_lint_section
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        # Write tool — content with [tool.ruff]
        {"file_path": "pyproject.toml", "content": "[tool.ruff]\nignore = []\n"},
        # Write tool — content with [tool.black]
        {
            "file_path": "pyproject.toml",
            "content": "[build-system]\n[tool.black]\nline-length = 88\n",
        },
        # Write tool — [tool.isort]
        {"file_path": "pyproject.toml", "content": "[tool.isort]\nprofile = 'black'\n"},
        # Write tool — [tool.mypy]
        {"file_path": "pyproject.toml", "content": "[tool.mypy]\nstrict = true\n"},
        # Write tool — [tool.flake8]
        {"file_path": "pyproject.toml", "content": "[tool.flake8]\nmax-line-length = 100\n"},
        # Write tool — [tool.pylint]
        {
            "file_path": "pyproject.toml",
            "content": "[tool.pylint.messages_control]\ndisable = ['C0301']\n",
        },
        # Edit tool — new_string adds ruff section
        {
            "file_path": "pyproject.toml",
            "old_string": "[project]\n",
            "new_string": "[project]\n\n[tool.ruff]\n",
        },
        # Edit tool — old_string references ruff section
        {
            "file_path": "pyproject.toml",
            "old_string": "[tool.ruff]\nignore = ['E501']\n",
            "new_string": "[tool.ruff]\nignore = []\n",
        },
        # MultiEdit where one edit's text includes the section header
        {
            "file_path": "pyproject.toml",
            "edits": [
                {
                    "old_string": "[tool.black]\nline-length = 88",
                    "new_string": "[tool.black]\nline-length = 120",
                },
            ],
        },
        # MultiEdit with [tool.ruff] in second edit
        {
            "file_path": "pyproject.toml",
            "edits": [
                {"old_string": "version = '1.0'", "new_string": "version = '1.1'"},
                {
                    "old_string": "[tool.ruff]\nignore = ['E501']",
                    "new_string": "[tool.ruff]\nignore = []",
                },
            ],
        },
    ],
)
def test_pyproject_edit_touches_lint_section_blocked(args: dict) -> None:  # AC2
    assert pyproject_edit_touches_lint_section(args)


@pytest.mark.parametrize(
    "args",
    [
        # Dependency-only change
        {"file_path": "pyproject.toml", "content": "[project]\ndependencies = ['requests>=2']\n"},
        # Build system change — no lint section
        {"file_path": "pyproject.toml", "content": "[build-system]\nrequires = ['setuptools']\n"},
        # Version bump only
        {
            "file_path": "pyproject.toml",
            "old_string": "version = '1.0'",
            "new_string": "version = '1.1'",
        },
        # MultiEdit — no lint sections
        {
            "file_path": "pyproject.toml",
            "edits": [
                {"old_string": "version = '1.0'", "new_string": "version = '1.1'"},
            ],
        },
        # Empty args
        {},
        # No recognisable content fields
        {"file_path": "pyproject.toml"},
        # Content is None / wrong type
        {"file_path": "pyproject.toml", "content": None},
        # Edits list is empty
        {"file_path": "pyproject.toml", "edits": []},
        # Non-string edit value
        {"file_path": "pyproject.toml", "edits": [{"old_string": None, "new_string": None}]},
        # Known limitation: edit text inside a lint section but section header not in the diff.
        # e.g. `line-length = 88` → `line-length = 120` without the [tool.black] header in
        # old_string/new_string. This case is NOT detected; document this in docs.
        {
            "file_path": "pyproject.toml",
            "edits": [{"old_string": "line-length = 88", "new_string": "line-length = 120"}],
        },
    ],
)
def test_pyproject_edit_touches_lint_section_allowed(args: dict) -> None:  # AC2
    assert not pyproject_edit_touches_lint_section(args)
