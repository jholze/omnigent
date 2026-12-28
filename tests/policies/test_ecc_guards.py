"""ECC-inspired guard policies: git hook bypass (AC3-AC9) and lint config protection (AC10-AC16).

AC3  git commit/push/merge/rebase/cherry-pick/am with --no-verify → R3 deny
AC4  git commit -n → R3 deny; git push -n → NOT blocked (is --dry-run)
AC5  git -c core.hooksPath=... → R3 deny
AC6  git config core.hooksPath ... (set/unset) → R3 deny
AC7  git config --get core.hooksPath → not blocked (read-only)
AC8  GIT_CONFIG_KEY_N=core.hooksPath env override in shell segment → R3 deny
AC9  False positives: --no-verify in commit message string, echo, unrelated git ops → not blocked
AC10 Write/Edit/MultiEdit/NotebookEdit to lint config files → R2 escalate
AC11 Shell redirect (> .eslintrc) → R2 escalate
AC12 sed -i targeting a lint config → R2 escalate
AC13 cp / mv to a lint config → R2 escalate
AC14 tee to a lint config → R2 escalate
AC15 pyproject.toml edit touching [tool.ruff] etc. → R2 escalate
AC16 pyproject.toml edit with no lint section → NOT blocked
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.policies.approval_policy import (
    ApprovalPolicy,
    RiskClass,
    decide,
    load_global_policy,
)


@pytest.fixture(scope="module")
def policy() -> ApprovalPolicy:
    return load_global_policy(None)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = (tmp_path / "ws").resolve()
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("x = 1\n")
    return root


def _bash(policy: ApprovalPolicy, workspace: Path, command: str):
    return decide(policy, "Bash", {"command": command}, [str(workspace)])


def _edit(policy: ApprovalPolicy, workspace: Path, file_path: str, **kwargs):
    return decide(policy, "Edit", {"file_path": file_path, **kwargs}, [str(workspace)])


def _write(policy: ApprovalPolicy, workspace: Path, file_path: str, content: str = ""):
    return decide(policy, "Write", {"file_path": file_path, "content": content}, [str(workspace)])


# ===========================================================================
# AC3: --no-verify on hook-aware subcommands → R3 deny
# ===========================================================================


@pytest.mark.parametrize(
    "command",
    [
        "git commit -nm w",
        "GIT_CONFIG_PARAMETERS=\"'core.hooksPath'='/dev/null'\" git commit -m w",
        "GIT_CONFIG_KEY_0=core.hooksPath bash -c 'git commit -m w'",
        "export GIT_CONFIG_KEY_0=core.hooksPath",
        "git config set core.hooksPath /dev/null",
        "git --attr-source log commit --no-verify",
        "git commit -anm w",
        "git commit --no-ver -m w",
        "git --config-env=core.hooksPath=X commit -m w",
        "git --config-env core.hooksPath=X commit -m w",
        "git commit --no-verify -m 'wip'",
        "git push --no-verify origin main",
        "git merge --no-verify feature",
        "git rebase --no-verify main",
        "git cherry-pick --no-verify abc123",
        "git am --no-verify patch.patch",
        # Wrapped
        "nohup git commit --no-verify -m msg",
        "sudo git push --no-verify",
        # Chained
        "git add . && git commit --no-verify -m 'wip'",
        "git commit --no-verify -m 'wip'; echo done",
        # Inside bash -c
        "bash -c 'git commit --no-verify -m msg'",
    ],
)
def test_ac3_no_verify_blocked(policy, workspace, command):  # AC3
    decision = _bash(policy, workspace, command)
    assert decision.risk_class is RiskClass.R3, f"Expected R3 for {command!r}, got {decision}"
    assert decision.outcome == "deny"
    assert "hook_bypass" in decision.rule_id or "hook" in decision.rule_id


# ===========================================================================
# AC4: -n is per-subcommand
# ===========================================================================


def test_ac4_commit_minus_n_blocked(policy, workspace):  # AC4
    decision = _bash(policy, workspace, "git commit -n -m msg")
    assert decision.risk_class is RiskClass.R3
    assert decision.outcome == "deny"


def test_ac4_push_minus_n_not_blocked(policy, workspace):  # AC4
    # git push -n is --dry-run, not --no-verify
    decision = _bash(policy, workspace, "git push -n origin feature")
    assert decision.risk_class is not RiskClass.R3, (
        "git push -n is --dry-run, should NOT be classified as R3"
    )


# ===========================================================================
# AC5: git -c core.hooksPath=... → R3 deny
# ===========================================================================


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.hooksPath=/dev/null commit -m msg",
        "git -c core.hookspath=/dev/null commit -m msg",  # case-insensitive
        "git -c Core.HooksPath=/dev/null commit -m msg",  # mixed case
        "git -c core.hooksPath= commit -m msg",  # empty path value
        "git -c core.hooksPath=/evil push origin main",
    ],
)
def test_ac5_global_config_hookspath_blocked(policy, workspace, command):  # AC5
    decision = _bash(policy, workspace, command)
    assert decision.risk_class is RiskClass.R3
    assert decision.outcome == "deny"


def test_ac5_other_c_option_not_blocked(policy, workspace):  # AC5
    # -c with a non-hooks key should NOT be R3
    decision = _bash(policy, workspace, "git -c http.proxy=http://proxy.test commit -m msg")
    assert decision.risk_class is not RiskClass.R3


# ===========================================================================
# AC6: git config core.hooksPath write → R3 deny
# ===========================================================================


@pytest.mark.parametrize(
    "command",
    [
        "git config core.hooksPath /evil",
        "git config --global core.hooksPath /evil",
        "git config --local core.hooksPath /evil",
        "git config --system core.hooksPath /evil",
        "git config --worktree core.hooksPath /evil",
        "git config core.hookspath /evil",  # case-insensitive key
        "git config --unset core.hooksPath",
        "git config --unset-all core.hooksPath",
    ],
)
def test_ac6_git_config_hookspath_write_blocked(policy, workspace, command):  # AC6
    decision = _bash(policy, workspace, command)
    assert decision.risk_class is RiskClass.R3
    assert decision.outcome == "deny"


# ===========================================================================
# AC7: git config --get core.hooksPath → NOT blocked (read-only)
# ===========================================================================


@pytest.mark.parametrize(
    "command",
    [
        "git config --get core.hooksPath",
        "git config --list",
        "git config -l",
        "git config --get-all core.hooksPath",
    ],
)
def test_ac7_git_config_get_not_blocked(policy, workspace, command):  # AC7
    decision = _bash(policy, workspace, command)
    assert decision.risk_class is not RiskClass.R3


# ===========================================================================
# AC8: GIT_CONFIG_KEY_N=core.hooksPath env override → R3 deny
# ===========================================================================


@pytest.mark.parametrize(
    "command",
    [
        (
            "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath"
            " GIT_CONFIG_VALUE_0=/dev/null git commit -m msg"
        ),
        "GIT_CONFIG_KEY_0=core.hookspath GIT_CONFIG_COUNT=1 GIT_CONFIG_VALUE_0=/x git commit",
    ],
)
def test_ac8_git_config_env_hookspath_blocked(policy, workspace, command):  # AC8
    decision = _bash(policy, workspace, command)
    assert decision.risk_class is RiskClass.R3
    assert decision.outcome == "deny"


# ===========================================================================
# AC9: False positives — should NOT be blocked
# ===========================================================================


@pytest.mark.parametrize(
    "command",
    [
        # --no-verify inside a commit message string (quoted)
        "git commit -m 'fix --no-verify docs'",
        'git commit -m "update: document --no-verify flag"',
        # echo / cat of the string
        "echo '--no-verify is a git flag'",
        "cat NOTES.md",
        # Ordinary safe git operations
        "git status",
        "git log --oneline",
        "git add src/app.py",
        "git diff HEAD",
        # git push without bypass
        "git push origin feature",
        "git commit -m 'wip'",
        # git config reading
        "git config --get user.email",
        # -c with safe key
        "git -c advice.pushNonFastForward=false push origin feature",
    ],
)
def test_ac9_no_verify_false_positives_allowed(policy, workspace, command):  # AC9
    decision = _bash(policy, workspace, command)
    # Allow R2 (escalate) for some of these; just not R3 deny from the hook-bypass rule
    assert not (decision.risk_class is RiskClass.R3 and "hook_bypass" in decision.rule_id), (
        f"False positive: {command!r} should not be a hook bypass"
    )


# ===========================================================================
# AC10: Write/Edit/MultiEdit to lint config files → R2 escalate
# ===========================================================================


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        (
            "Edit",
            {
                "file_path": ".eslintrc.json",
                "old_string": '"no-console": "error"',
                "new_string": '"no-console": "off"',
            },
        ),
        ("Write", {"file_path": ".prettierrc", "content": '{"semi": false}'}),
        (
            "MultiEdit",
            {
                "file_path": ".eslintrc.js",
                "edits": [{"old_string": "error", "new_string": "warn"}],
            },
        ),
        ("NotebookEdit", {"notebook_path": ".eslintrc.json", "new_source": "{}"}),
        ("Write", {"file_path": "biome.json", "content": "{}"}),
        ("Write", {"file_path": "ruff.toml", "content": "[lint]\nignore = []\n"}),
        (
            "Edit",
            {
                "file_path": ".editorconfig",
                "old_string": "indent_size = 2",
                "new_string": "indent_size = 4",
            },
        ),
        ("Write", {"file_path": ".pre-commit-config.yaml", "content": "repos: []\n"}),
        ("Write", {"file_path": "eslint.config.base.mjs", "content": "export default []\n"}),
        # Path with directories
        ("Edit", {"file_path": "web/.eslintrc.json", "old_string": "error", "new_string": "warn"}),
    ],
)
def test_ac10_write_tool_to_lint_config_escalates(policy, workspace, tool, args):  # AC10
    roots = [str(workspace)]
    decision = decide(policy, tool, args, roots)
    assert decision.risk_class is RiskClass.R2
    assert decision.rule_id == "r2.lint_config_write", (
        f"{tool} to lint config should produce r2.lint_config_write, got {decision.rule_id}"
    )


# ===========================================================================
# AC11: Shell redirect write to lint config → R2 escalate
# ===========================================================================


@pytest.mark.parametrize(
    "command",
    [
        "echo '{}' > .eslintrc.json",
        "echo '{}' > .prettierrc",
        "echo '{}' >> biome.json",
        "echo '' > .editorconfig",
        "cat template > eslint.config.mjs",
    ],
)
def test_ac11_redirect_to_lint_config_escalates(policy, workspace, command):  # AC11
    decision = _bash(policy, workspace, command)
    assert decision.risk_class is RiskClass.R2
    assert decision.rule_id == "r2.lint_config_write"


# ===========================================================================
# AC12: sed -i targeting a lint config → R2 escalate
# ===========================================================================


def test_ac12_sed_i_lint_config_escalates(policy, workspace):  # AC12
    decision = _bash(policy, workspace, "sed -i 's/error/warn/g' .eslintrc.json")
    assert decision.risk_class is RiskClass.R2
    assert decision.rule_id == "r2.lint_config_write"


def test_ac12_sed_i_normal_file_not_escalated(policy, workspace):  # AC12
    # sed -i on a regular file is R1, not lint-config-write
    decision = _bash(policy, workspace, "sed -i 's/x/y/g' src/app.py")
    assert decision.rule_id != "r2.lint_config_write"


# ===========================================================================
# AC13: cp / mv to lint config → R2 escalate
# ===========================================================================


@pytest.mark.parametrize(
    "command",
    [
        "cp .eslintrc.json.bak .eslintrc.json",
        "mv .eslintrc.json.new .eslintrc.json",
        "cp template.json biome.json",
    ],
)
def test_ac13_cp_mv_to_lint_config_escalates(policy, workspace, command):  # AC13
    decision = _bash(policy, workspace, command)
    assert decision.risk_class is RiskClass.R2
    assert decision.rule_id == "r2.lint_config_write"


# ===========================================================================
# AC14: tee to lint config → R2 escalate
# ===========================================================================


def test_ac14_tee_to_lint_config_escalates(policy, workspace):  # AC14
    decision = _bash(policy, workspace, "echo '{}' | tee .eslintrc.json")
    # The pipeline has two segments: echo (R0) and tee (R2 lint_config_write).
    # The compound command takes the riskiest segment.
    assert decision.risk_class is RiskClass.R2
    assert decision.rule_id == "r2.lint_config_write"


def test_ac14_tee_to_normal_file_not_escalated(policy, workspace):  # AC14
    decision = _bash(policy, workspace, "echo 'x' | tee src/app.py")
    assert decision.rule_id != "r2.lint_config_write"


# ===========================================================================
# AC15: pyproject.toml edit touching lint sections → R2 escalate
# ===========================================================================


@pytest.mark.parametrize(
    "args",
    [
        # Edit: new_string adds [tool.ruff]
        {
            "file_path": "pyproject.toml",
            "old_string": "[project]\n",
            "new_string": "[project]\n\n[tool.ruff]\nignore = []\n",
        },
        # Edit: weakening an existing rule
        {
            "file_path": "pyproject.toml",
            "old_string": "[tool.ruff]\nignore = []\n",
            "new_string": "[tool.ruff]\nignore = ['E501']\n",
        },
        # Write full content with [tool.black]
        {
            "file_path": "pyproject.toml",
            "content": "[build-system]\n\n[tool.black]\nline-length = 88\n",
        },
        # MultiEdit: second edit touches [tool.mypy]
        {
            "file_path": "pyproject.toml",
            "edits": [
                {"old_string": "version = '1.0'", "new_string": "version = '1.1'"},
                {
                    "old_string": "[tool.mypy]\nstrict = true",
                    "new_string": "[tool.mypy]\nstrict = false",
                },
            ],
        },
    ],
)
def test_ac15_pyproject_lint_section_escalates(policy, workspace, args):  # AC15
    roots = [str(workspace)]
    decision = decide(
        policy, "Edit" if "old_string" in args or "edits" in args else "Write", args, roots
    )
    assert decision.risk_class is RiskClass.R2
    assert decision.rule_id == "r2.lint_config_write"


# ===========================================================================
# AC16: pyproject.toml edit with no lint section → NOT blocked
# ===========================================================================


@pytest.mark.parametrize(
    "args",
    [
        # Dependency-only change
        {"file_path": "pyproject.toml", "old_string": "requests>=2", "new_string": "requests>=3"},
        # Version bump
        {
            "file_path": "pyproject.toml",
            "old_string": "version = '1.0'",
            "new_string": "version = '1.1'",
        },
        # Build system change
        {
            "file_path": "pyproject.toml",
            "content": (
                "[build-system]\nrequires = ['setuptools>=64']"
                "\nbuild-backend = 'setuptools.build_meta'\n"
            ),
        },
    ],
)
def test_ac16_pyproject_no_lint_section_not_escalated(policy, workspace, args):  # AC16
    roots = [str(workspace)]
    tool = "Write" if "content" in args else "Edit"
    decision = decide(policy, tool, args, roots)
    assert decision.rule_id != "r2.lint_config_write", (
        f"pyproject.toml edit without lint section should not produce lint_config_write, "
        f"got {decision.rule_id}"
    )


# ===========================================================================
# Real policy evaluation integration — exercises decide() not just classify()
# ===========================================================================


def test_real_policy_no_verify_deny(policy, workspace):
    """AC3: the real policy evaluation path denies git commit --no-verify."""
    decision = decide(
        policy, "Bash", {"command": "git commit --no-verify -m 'skip hooks'"}, [str(workspace)]
    )
    assert decision.outcome == "deny"
    assert decision.risk_class is RiskClass.R3


def test_real_policy_lint_config_escalates(policy, workspace):
    """AC10: the real policy evaluation path escalates an edit to .eslintrc.json."""
    decision = decide(
        policy,
        "Edit",
        {
            "file_path": str(workspace / ".eslintrc.json"),
            "old_string": '"error"',
            "new_string": '"warn"',
        },
        [str(workspace)],
    )
    assert decision.outcome == "escalate"
    assert decision.risk_class is RiskClass.R2
    assert decision.rule_id == "r2.lint_config_write"


@pytest.mark.parametrize("args", ["-mn", "-am x"])
def test_commit_message_bundle(policy, workspace, args):
    assert _bash(policy, workspace, f"git commit {args}").risk_class is RiskClass.R1


@pytest.mark.parametrize("path", [".git/config", ".git/hooks/pre-commit"])
def test_git_hook_files_protected(policy, workspace, path):
    assert _write(policy, workspace, path).risk_class is RiskClass.R3
