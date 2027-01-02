"""Fork repo workflow: labels as code, deterministic triage, fork release tags."""

from __future__ import annotations

import importlib.util
import json
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
GITHUB = ROOT / ".github"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# The scripts import their shared helper as a top-level module.
gh_cli = _load("gh_cli", GITHUB / "fork/scripts/gh_cli.py")
sync_labels = _load("fork_sync_labels", GITHUB / "fork/scripts/sync_labels.py")
auto_label = _load("fork_auto_label", GITHUB / "fork/scripts/auto_label.py")
fork_version = _load("fork_version", GITHUB / "fork/scripts/fork_version.py")
pr_template_validate = _load(
    "fork_pr_template_validate", GITHUB / "scripts/pr-template/validate.py"
)
PR_TEMPLATE = (GITHUB / "pull_request_template.md").read_text()

CONFIG = json.loads((GITHUB / "fork/labels.json").read_text())
LABEL_NAMES = {label["name"] for label in CONFIG["labels"]}


def _label(name: str, color: str = "ededed", description: str = "") -> dict:
    return {"name": name, "color": color, "description": description}


# --- labels.json ---------------------------------------------------------------


def test_labels_file_is_consistent() -> None:
    names = [label["name"].casefold() for label in CONFIG["labels"]]
    assert len(names) == len(set(names))
    for label in CONFIG["labels"]:
        assert re.fullmatch(r"[0-9a-fA-F]{6}", label["color"]), label
        assert label["source"] in {"upstream", "fork"}
        assert (label["source"] == "fork") == label["name"].startswith("fork:")
    assert set(CONFIG["renames"].values()) <= LABEL_NAMES
    assert not {name.casefold() for name in CONFIG["skipped_upstream"]} & set(names)
    assert all(CONFIG["skipped_upstream"].values()), "every skipped label needs a reason"


def test_every_label_the_automation_uses_is_defined() -> None:
    areas = json.loads((GITHUB / "areas.json").read_text())["areas"]
    used = {area["label"] for area in areas}
    used |= set(auto_label.TYPE_LABELS) | set(auto_label.TRIAGE_DONE)
    used |= {auto_label.NEEDS_ISSUE, auto_label.NEEDS_TRIAGE, auto_label.UPSTREAM_SYNC}
    used |= set(auto_label.CONVENTIONAL_TYPES.values())
    used |= {f"size/{name}" for name in ("XS", "S", "M", "L", "XL")}
    for path in (GITHUB / "release.yml", GITHUB / "release-drafter.yml"):
        text = yaml.safe_load(path.read_text())
        categories = text.get("changelog", text)["categories"]
        used |= {name for category in categories for name in category["labels"] if name != "*"}
    assert used <= LABEL_NAMES, used - LABEL_NAMES


def test_release_note_categories_match() -> None:
    generated = yaml.safe_load((GITHUB / "release.yml").read_text())["changelog"]
    drafter = yaml.safe_load((GITHUB / "release-drafter.yml").read_text())
    generated_categories = [
        (category["title"], category["labels"])
        for category in generated["categories"]
        if category["labels"] != ["*"]
    ]
    drafter_categories = [(c["title"], c["labels"]) for c in drafter["categories"]]
    assert generated_categories == drafter_categories
    assert generated["exclude"]["labels"] == drafter["exclude-labels"]


# --- sync_labels ---------------------------------------------------------------


def test_plan_creates_updates_and_never_deletes_unmanaged() -> None:
    desired = [_label("Bug", "EB5757", "broken"), _label("size/S", "ededed", "small")]
    current = [_label("bug", "d73a4a", "old"), _label("custom", "000000")]
    plan = sync_labels.plan_sync(desired, current, {})
    assert [label["name"] for label in plan.create] == ["size/S"]
    assert plan.update == [("bug", desired[0])]
    assert plan.unmanaged == ["custom"]
    assert not plan.merge and not plan.rename


def test_plan_renames_in_place_or_merges_into_an_existing_target() -> None:
    desired = [_label("Feature"), _label("Docs")]
    current = [_label("enhancement"), _label("documentation"), _label("Docs")]
    plan = sync_labels.plan_sync(
        desired, current, {"enhancement": "Feature", "documentation": "Docs"}
    )
    assert plan.rename == [("enhancement", desired[0])]
    assert plan.merge == [("documentation", "Docs")]
    assert not plan.create and not plan.unmanaged


def test_plan_is_empty_when_labels_match() -> None:
    desired = [_label("Bug", "EB5757", "broken")]
    assert sync_labels.plan_sync(desired, [_label("Bug", "eb5757", "broken")], {}).is_empty()


def test_upstream_diff_reports_new_drifted_and_gone_labels() -> None:
    config = {
        "labels": [
            {**_label("Bug", "EB5757", "x"), "source": "upstream"},
            {**_label("P0-critical", "d73a4a", "y"), "source": "upstream"},
            {**_label("fork:deploy"), "source": "fork"},
        ],
        "skipped_upstream": {"devin": "bot"},
    }
    upstream = [_label("Bug", "000000", "x"), _label("devin"), _label("brand-new")]
    assert sync_labels.upstream_diff(config, upstream) == {
        "new_upstream": ["brand-new"],
        "drifted": ["Bug"],
        "gone_upstream": ["P0-critical"],
    }


# --- auto_label ----------------------------------------------------------------

AREAS = [
    {"label": "comp:web-ui", "paths": ["web/"]},
    {"label": "comp:ios", "paths": ["web/ios/"]},
    {"label": "comp:server", "paths": ["omnigent/server/"]},
]


def test_comp_labels_use_the_last_matching_area_per_file() -> None:
    files = ["web/ios/App.swift", "omnigent/server/app.py", "README.md"]
    assert auto_label.comp_labels(files, AREAS) == ["comp:ios", "comp:server"]


@pytest.mark.parametrize(
    "title, branch, expected",
    [
        ("feat(ci): live runs", "feat/x", "Feature"),
        ("fix: crash", "whatever", "Bug"),
        ("docs(mcp): reference", "x", "Docs"),
        ("ci(fork): skip pytest", "cursor/abc", "fork:chore"),
        ("Add a security auditor", "feat/security-auditor", "Feature"),
        ("Pin vitest", "fix/web-vitest", "Bug"),
        ("Something", "cursor/abc", None),
        ("feat!: breaking", "x", "Feature"),
    ],
)
def test_type_label(title: str, branch: str, expected: str | None) -> None:
    assert auto_label.type_label(title, branch) == expected


def test_linked_issues() -> None:
    body = "Closes #12\nrefs #7, Part of #3\nCloses #\nfixes https://github.com/o/r/issues/44"
    assert auto_label.linked_issues(body, "o/r") == [3, 7, 12, 44]
    assert auto_label.linked_issues(None) == []


def test_linked_issues_ignore_other_repos_comments_and_code() -> None:
    body = (
        "fixes https://github.com/upstream/r/issues/5\n"
        "<!-- e.g. `Closes #123` -->\n"
        "Use `Closes #9` to link.\n"
        "```\nCloses #10\n```"
    )
    assert auto_label.linked_issues(body, "o/r") == []
    assert auto_label.linked_issues("Related to #8, does not close it", "o/r") == [8]


def test_unedited_pr_template_links_no_issue() -> None:
    assert auto_label.linked_issues(PR_TEMPLATE, "o/r") == []
    pr = _pr("feat: thing", "feat/thing", PR_TEMPLATE)
    assert auto_label.pr_labels(pr, [], "size/XS", AREAS)["linked"] is False


def _pr(title: str, branch: str, body: str = "", labels: tuple[str, ...] = ()) -> dict:
    return {
        "title": title,
        "head": {"ref": branch},
        "body": body,
        "labels": [{"name": name} for name in labels],
    }


def test_pr_labels_add_type_comp_size_and_require_an_issue() -> None:
    pr = _pr("feat: thing", "feat/thing", labels=("size/XS",))
    change = auto_label.pr_labels(pr, ["web/a.ts"], "size/M", AREAS)
    assert change == {
        "add": ["Feature", "comp:web-ui", "needs-issue", "size/M"],
        "remove": ["size/XS"],
        "linked": False,
    }


def test_pr_labels_clear_needs_issue_once_linked_and_keep_manual_type() -> None:
    pr = _pr("feat: thing", "feat/thing", "Closes #5", labels=("Bug", "needs-issue"))
    change = auto_label.pr_labels(pr, [], "size/XS", AREAS)
    assert change == {"add": ["size/XS"], "remove": ["needs-issue"], "linked": True}


@pytest.mark.parametrize(
    "title, branch",
    [
        ("chore: tidy", "chore/tidy"),
        ("docs: guide", "docs/guide"),
        ("Upstream-Sync: omnigent-ai/omnigent v0.25.0", "sync/upstream-v0.25.0"),
    ],
)
def test_pr_labels_exempt_types_need_no_issue(title: str, branch: str) -> None:
    change = auto_label.pr_labels(_pr(title, branch), [], "size/S", AREAS)
    assert change["linked"] is True
    assert "needs-issue" not in change["add"]


def test_upstream_sync_pr_gets_the_sync_label_instead_of_a_type() -> None:
    change = auto_label.pr_labels(
        _pr("Sync upstream 2026-12-07", "sync/upstream-1"), [], "size/XL", AREAS
    )
    assert "fork:upstream-sync" in change["add"]
    assert not set(change["add"]) & set(auto_label.TYPE_LABELS)


@pytest.mark.parametrize(
    "title, labels, expected",
    [
        ("[Bug] crash", (), ["Bug", "needs-triage"]),
        ("E2E: login times out", (), ["Bug", "needs-triage"]),
        ("T-135 [build]: MCP tools", (), ["Feature", "needs-triage"]),
        ("Epic: CI status", ("Feature",), ["needs-triage"]),
        ("Spike: evaluate routing", (), ["needs-triage"]),
        ("[Bug] crash", ("P1-high",), ["Bug"]),
        ("anything", ("triaged", "Docs"), []),
    ],
)
def test_issue_labels(title: str, labels: tuple[str, ...], expected: list[str]) -> None:
    issue = {"title": title, "labels": [{"name": name} for name in labels]}
    assert auto_label.issue_labels(issue) == expected


# --- fork_version --------------------------------------------------------------


def test_base_from_subjects_takes_the_newest_upstream_sync() -> None:
    subjects = [
        "Merge pull request #216 from x/y",
        "Upstream-Sync: omnigent-ai/omnigent v0.25.0 (19841e2118) + epic (#214)",
        "Upstream-Sync: omnigent-ai/omnigent v0.24.0 (abc)",
    ]
    assert fork_version.base_from_subjects(subjects) == "0.25.0"
    assert fork_version.base_from_subjects(["Sync upstream 2026-12-07"]) is None


def test_next_tag_counts_only_published_releases_of_the_same_base() -> None:
    releases = [
        {"tagName": "v0.25.0-fork.3", "isDraft": True},
        {"tagName": "v0.25.0-fork.2", "isDraft": False},
        {"tagName": "v0.24.0-fork.9", "isDraft": False},
        {"tagName": "v0.25.0", "isDraft": False},
    ]
    assert fork_version.next_tag("0.25.0", releases) == "v0.25.0-fork.3"
    assert fork_version.next_tag("0.26.0", releases) == "v0.26.0-fork.1"
    assert fork_version.previous_tag(releases) == "v0.25.0-fork.2"


@pytest.mark.parametrize("raw, expected", [("0.25.0", "0.25.0"), ("v0.25.0", "0.25.0")])
def test_normalize_base(raw: str, expected: str) -> None:
    assert fork_version.normalize_base(raw) == expected


def test_normalize_base_rejects_dev_versions() -> None:
    with pytest.raises(ValueError):
        fork_version.normalize_base("0.26.0.dev20261212")


def test_parse_installed_version() -> None:
    line = "omnigent 0.25.0 (bece4936, built 2026-12-13T11:12:45Z)"
    assert fork_version.parse_installed_version(line) == ("0.25.0", "bece4936")
    with pytest.raises(ValueError):
        fork_version.parse_installed_version("omnigent unknown")


def test_parse_pages_flattens_paginated_output() -> None:
    assert gh_cli.parse_pages('[{"a": 1}]\n[{"a": 2}, {"a": 3}]\n') == [
        {"a": 1},
        {"a": 2},
        {"a": 3},
    ]
    assert gh_cli.parse_pages("") == []


def test_rename_to_an_undefined_label_fails_clearly() -> None:
    with pytest.raises(ValueError, match="not defined"):
        sync_labels.plan_sync([_label("Bug")], [_label("enhancement")], {"enhancement": "Nope"})


# --- workflows and templates ------------------------------------------------------


def _workflow(name: str) -> dict:
    return yaml.safe_load((GITHUB / "workflows" / name).read_text())


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the bare key `on` as True.
    return workflow.get("on", workflow.get(True))


def test_fork_workflows_keep_their_safety_contract() -> None:
    for name in (
        "fork-labels.yml",
        "fork-triage.yml",
        "fork-stale.yml",
        "fork-release-drafter.yml",
    ):
        workflow = _workflow(name)
        assert "pull_request_target" not in _triggers(workflow), name
        assert workflow["permissions"] == {"contents": "read"}, name
        for job in workflow["jobs"].values():
            assert "github.repository == 'jholze/omnigent'" in job["if"], name

    triage = _workflow("fork-triage.yml")
    assert set(_triggers(triage)) == {"pull_request", "issues"}
    pr_job = triage["jobs"]["pull-request"]
    assert "head.repo.full_name == github.repository" in pr_job["if"]
    assert "dependabot[bot]" in pr_job["if"]
    assert "--require-issue" in pr_job["steps"][-1]["run"]

    labels = _workflow("fork-labels.yml")
    assert _triggers(labels)["push"]["paths"] == [".github/fork/labels.json"]

    stale = _workflow("fork-stale.yml")["jobs"]["stale"]["steps"][0]["with"]
    assert stale["days-before-close"] == -1

    drafter_steps = _workflow("fork-release-drafter.yml")["jobs"]["draft"]["steps"]
    drafter = next(step for step in drafter_steps if "release-drafter" in step.get("uses", ""))
    assert drafter["with"]["publish"] is False
    assert drafter["if"] == "steps.version.outputs.pinned != 'true'"


def test_release_script_only_creates_drafts() -> None:
    script = (ROOT / "scripts/fork/release-draft.sh").read_text()
    commands = [
        line for line in script.splitlines() if re.search(r"gh release (create|edit)", line)
    ]
    assert len(commands) == 2
    assert all("--draft" in line for line in commands)
    assert "--draft=false" not in script and "publish" not in script.split("set -euo")[1]


def test_pr_template_keeps_upstream_sections_and_fork_rules() -> None:
    spans = pr_template_validate._heading_spans(PR_TEMPLATE)
    for heading in (
        *pr_template_validate.REQUIRED_HEADINGS,
        "Related issue",
        "Acceptance criteria",
        "AC changelog",
        "Demo",
    ):
        assert heading.lower() in spans, heading
    for section, labels in (
        ("Type of change", pr_template_validate.TYPE_LABELS),
        ("Test coverage", pr_template_validate.TEST_LABELS),
    ):
        body = pr_template_validate._section(PR_TEMPLATE, spans, section)
        assert pr_template_validate._missing_labels(body, labels) == []
    for rule in (
        "Write in English",
        "[NEW vX YYYY-MM-DD: reason]",
        "390×844",
        "Closes #",
        "| Version | Date | AC | Change | Reason | Approved by |",
    ):
        assert rule in PR_TEMPLATE, rule


def test_agent_guide_points_sessions_at_the_fork_workflow() -> None:
    guide = (ROOT / "AGENTS.md").read_text()
    section = guide.split("## Issues, labels and releases (jholze fork)", 1)[1].split("\n## ", 1)[
        0
    ]
    for rule in (
        ".github/ISSUE_TEMPLATE/",
        ".github/fork/labels.json",
        "fork:own-feature",
        "[CHANGED vX YYYY-MM-DD: reason]",
        "| Version | Date | AC | Change | Reason | Approved by |",
        "release-draft.sh",
        "auto_label.py backfill",
    ):
        assert rule in section, rule


@pytest.mark.parametrize("name", ["bug_report.yml", "feature_request.yml"])
def test_issue_templates_require_acs_and_a_changelog(name: str) -> None:
    template = yaml.safe_load((GITHUB / "ISSUE_TEMPLATE" / name).read_text())
    fields = {field.get("id"): field for field in template["body"]}
    assert "Write in English" in template["body"][0]["attributes"]["value"]
    assert fields["acceptance-criteria"]["validations"]["required"] is True
    assert fields["changelog"]["attributes"]["value"].startswith(
        "| Version | Date | AC | Change | Reason | Approved by |"
    )
    assert "ui-mobile" in fields
    assert "needs-triage" in template["labels"]


def test_fork_ci_limits_repository_and_checkout_credentials() -> None:
    for job in _workflow("fork-ci.yml")["jobs"].values():
        assert job["if"].startswith("${{ github.repository == 'jholze/omnigent' && ")
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False


@pytest.mark.parametrize("name", ["fork-labels.yml", "fork-release-drafter.yml"])
def test_manual_fork_write_workflows_require_main(name: str) -> None:
    for job in _workflow(name)["jobs"].values():
        assert "&& github.ref == 'refs/heads/main'" in job["if"]


def test_fork_e2e_diagnostics_only_reads_logs_from_its_suite(tmp_path: Path) -> None:
    diagnostics = _load("fork_e2e_diagnostics", GITHUB / "scripts/fork_e2e_diagnostics.py")
    suite = tmp_path / "suite"
    suite.mkdir()
    other = tmp_path / "server.log"
    other.write_text("another suite")
    (suite / "server.log").symlink_to(other)
    (suite / "runner.log").write_text("earlier output\n" * 1000 + "current suite\n")
    tail = diagnostics.log_tails(suite)
    assert "current suite" in tail
    assert "another suite" not in tail
    assert tail.count("earlier output") == 79


def test_fork_e2e_diagnostics_uses_the_pytest_temp_root() -> None:
    steps = _workflow("fork-ci.yml")["jobs"]["e2e-ui"]["steps"]
    run = next(step["run"] for step in steps if "-p fork_e2e_diagnostics" in step.get("run", ""))
    assert "export CI_E2E_TEMP_ROOT" in run
    assert '--basetemp="${CI_E2E_TEMP_ROOT}/p"' in run


def test_deploy_restart_requires_a_new_healthy_local_process() -> None:
    script = (ROOT / "scripts/fork/deploy-local.sh").read_text()
    restart = script.split("restart_local_mode() {", 1)[1].split("\n}\n", 1)[0]
    assert restart.count("! alive_old && curl -fsS") == 2
    assert 'if [ "${ok}" != 1 ]; then\n' in restart.split("ok=1; break", 1)[-1]
    assert "return 1" in restart
    assert 'if ! "${restart}"; then' in script


@pytest.mark.parametrize(
    ("version", "expected"), [("0.27.0.dev0", "0.26.0"), ("0.26.2", "0.26.2"), (None, "0.25.0")]
)
def test_release_base_from_package_or_sync(monkeypatch, capsys, version, expected):
    def fake_gh(*args):
        if args[0] == "release":
            return "[]"
        if "contents/omnigent/version.py" in args[1]:
            assert args[1].endswith("?ref=abc1234")
            return f'VERSION = "{version}"' if version else ""
        assert version is None
        return "Upstream-Sync: v0.25.0"

    monkeypatch.setattr(fork_version, "gh", fake_gh)
    fork_version.main(["--repo", "example/project", "--ref", "abc1234"])
    assert capsys.readouterr().out.strip() == f"v{expected}-fork.1"
    if version:
        line = f"omnigent {version} (abc1234)"
        assert fork_version.parse_installed_version(line) == (expected, "abc1234")


@pytest.mark.parametrize("version", ["1.0.0.dev1", "0.27.1.dev2"])
def test_reject_ambiguous_dev_base(version):
    with pytest.raises(ValueError, match="development version"):
        fork_version.parse_installed_version(f"omnigent {version} (abc1234)")


def test_wheel_cache_uses_version_independent_lookup():
    script = (ROOT / "scripts/fork/deploy-local.sh").read_text()
    assert 'elif ! first_omnigent_wheel "${wheels}"' in script


def _run_deploy(
    home: Path, layout: str, *args: str, policies: dict[str, object] | None = None
) -> subprocess.CompletedProcess[str]:
    daemons = home / "daemons"
    daemons.mkdir()
    defaults = {"server": True, "host": {"SuccessfulExit": False}}
    for job, policy in (defaults | (policies or {})).items():
        path = daemons / f"ai.omnigent.{job}.plist"
        if isinstance(policy, bytes):
            path.write_bytes(policy)
            continue
        config = {"Label": f"ai.omnigent.{job}", "RunAtLoad": True, "Source": "daemon-marker"}
        if policy is not None:
            config["KeepAlive"] = policy
        path.write_bytes(plistlib.dumps(config))

    # Missing doubles must fail closed, including Bash's builtin kill.
    tools = home / "tools"
    tools.mkdir()
    for name in [
        "awk",
        "cat",
        "chmod",
        "cp",
        "date",
        "grep",
        "mkdir",
        "seq",
        "sleep",
        "touch",
        "tr",
        "wc",
    ]:
        executable = shutil.which(name)
        assert executable
        (tools / name).symlink_to(executable)
    (tools / "python3").symlink_to(sys.executable)
    script = r"""
enable -n kill || exit 1
source "$1"
export PATH="$HOME/tools"
export layout=$2
shift 2
LAUNCH_DAEMONS="$HOME/daemons"
SERVER_HEALTH_WAIT=0 HOST_PROCESS_WAIT=0 VERIFY_SETTLE=0 POLL_SLEEP=0
BOOTOUT_POLLS=1 LOCAL_RESTART_POLLS=1 LOCAL_KICKSTART_POLLS=1
wheels="$BACKUPS/wheels-abcdef0"
mkdir -p "$wheels" "$LAUNCH_DAEMONS" "$LAUNCH_AGENTS" "$HOME/.local/bin"
touch "$wheels"/{omnigent-1-py3-none-any,client,ui}.whl
for job in server host; do
    case "$layout:$job" in
        system-only*:*|local*:server|orphan:server) continue ;;
    esac
    echo agent-marker > "$LAUNCH_AGENTS/ai.omnigent.$job.plist"
done
cat > "$HOME/.local/bin/omnigent" <<'EOF'
#!/bin/sh
if [ "$1" = server ]; then
    echo stop >> events
    if [ "$layout" = local-wrapper-fallback ]; then : > server; else echo 102 > server; fi
fi
echo abcdef01
EOF
chmod +x "$HOME/.local/bin/omnigent"
TOOL_PY="$HOME/.local/bin/omnigent"
git() { echo abcdef01; }
uv() {
    # KeepAlive can start the old build before uv replaces the wheels.
    case "$layout" in
        system-recover-server) echo 103 > server ;;
        system-recover-host) echo 203 > host ;;
        system-stale-recovery) echo 103 > server ;;
    esac
    echo install >> events
}
sqlite3() { if [[ $* == *alembic* ]]; then echo abcdef01; else echo 1; fi; }
id() { echo 501; }
echo 101 > server
echo 201 > host
case "$layout" in
    system-recover-server|system-stopped|system-stale-recovery|system-invalid|system-running|\
    system-pgrep-error|system-delayed|query-error)
        : > server ;;
    system-recover-host|system-stopped-host) : > host ;;
esac
pgrep() {
    case "$2" in
        *'cli server'*)
            if [[ $layout == system-pgrep-error ]]; then return 2; fi
            [[ -s server ]] && cat server ;;
        *--local*) if [[ $layout == mixed-local ]]; then cat host; fi ;;
        *) if [[ $layout != mixed-local ]]; then cat host; fi ;;
    esac
}
launchctl() {
    local job=${!#}
    job=${job##*.}
    if [[ $1 == print ]]; then
        case "$layout:$2" in
            query-error:system/ai.omnigent.server|gui-error:gui/501/ai.omnigent.host)
                echo private-marker >&2
                return 1 ;;
            system-only:gui/*) echo 'Could not find domain for user gui: 501' >&2; return 125 ;;
            domain-multiline:gui/*)
                printf 'Bad request.\nCould not find domain for user gui: 501\n' >&2
                return 125 ;;
            system-only-two-line:gui/*)
                printf 'Bad request.\nCould not find domain for user gui: 501\n' >&2
                return 112 ;;
            domain-other-uid:gui/*)
                echo 'Could not find domain for user gui: 5010' >&2
                return 112 ;;
            domain-multiline-other-uid:gui/*)
                printf 'Bad request.\nCould not find domain for user gui: 5010\n' >&2
                return 112 ;;
            domain-multiline-extra:gui/*)
                printf '%s\n' 'Bad request.' 'Could not find domain for user gui: 501' \
                    private-marker >&2
                return 112 ;;
            domain-unrelated:gui/*) echo private-marker >&2; return 112 ;;
            domain-error:gui/*) echo private-marker >&2; return 125 ;;
            mixed-local:gui/501/ai.omnigent.host|orphan:gui/501/ai.omnigent.host) ;;
            mixed-local:system/ai.omnigent.host|orphan:*) return 113 ;;
            gui*:gui/501/*|local*:gui/501/ai.omnigent.host|both:*|query-error:gui/501/*) ;;
            gui*:*|local*:*|query-error:*|*:gui/*) return 113 ;;
        esac
        echo private-marker
        if [[ $job == host ]]; then
            if [[ $layout != local-no-block ]]; then echo 'arguments = {'; fi
            case "$layout" in
                local-wrapper*|gui-wrapper)
                    printf '%s\n' /wrapper 'omni cli' --flag
                    if [[ $layout == local-wrapper-prefix ]]; then echo --local; fi
                    echo host-service-entry ;;
                *) echo omnigent.host.service_entry ;;
            esac
            case "$layout" in
                local-wrapper-missing) ;;
                local-wrapper-duplicate) printf '%s\n' --local --local ;;
                local-wrapper-mixed) printf '%s\n' --local "--server=$URL" ;;
                local-wrapper-two-entries) printf '%s\n' omnigent.host.service_entry --local ;;
                mixed-local|local*) echo --local ;;
                gui-empty) echo --server= ;;
                gui-missing) echo --server ;;
                gui-other) printf '%s\n' --server https://example.test ;;
                gui-other-inline) echo --server=https://example.test ;;
                gui-duplicate) printf '%s\n' --server "$URL" --server= ;;
                gui) echo "--server=$URL" ;;
                *) printf '%s\n' --server "$URL" ;;
            esac
            if [[ $layout != local-unterminated ]]; then echo '}'; fi
            if [[ $layout == local-two-blocks ]]; then printf 'arguments = {\n}\n'; fi
        fi
        case "$layout:$job" in
            system-conflict:server|system-stale-recovery:server) echo 'state = not running' ;;
            system-invalid:server) printf 'state = not running\npid = 0\n' ;;
            system-running:server) echo 'state = running' ;;
            invalid:host) echo 'pid = 0' ;;
            stale:server) echo 'pid = 101' ;;
            *)
                if [[ -s $job ]]; then
                    echo "pid = $(cat "$job")"
                else
                    echo 'state = spawn scheduled'
                    if [[ $layout == system-delayed && -s events ]]; then echo 102 > server; fi
                fi ;;
        esac
    else
        echo "$*" >> events
        if [[ $job == server || $layout == local-wrapper-fallback ]]; then
            echo 102 > server
        elif [[ $layout == gui-stopped-host ]]; then
            : > host
        else
            echo 202 > host
        fi
    fi
}
kill() {
    if [[ $1 == -0 ]]; then grep -qx "$2" server host; return; fi
    echo "$*" >> events
    if [[ $2 == 10[13] && $layout != stuck-server ]]; then echo 102 > server; fi
    if [[ $2 == 20[13] && $layout != stuck-host ]]; then echo 202 > host; fi
}
curl() {
    case "${!#}" in
        http://127.0.0.1:6767/health)
            echo health >> events
            if [[ $layout == timeout ]]; then echo 200; return 28; fi
            if [[ $layout == unhealthy ]]; then echo 503; else echo 200; fi ;;
        http://127.0.0.1:6767/v1/info) echo '{"single_user":false}' ;;
        *) return 1 ;;
    esac
}
for mock in launchctl kill pgrep curl git uv sqlite3 id; do
    [[ $(type -t "$mock") == function ]] || exit 1
done
main "$@"
"""
    result = subprocess.run(
        ["bash", "-c", script, "fixture", ROOT / "scripts/fork/deploy-local.sh", layout, *args],
        cwd=home,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    if "marker" in result.stdout + result.stderr:
        pytest.fail("Deployment exposed private fixture data")
    return result


@pytest.mark.parametrize(
    ("layout", "args", "expected"),
    [
        ("system-only", [], ["-TERM 101", "health", "-TERM 201"]),
        ("system-only-two-line", [], ["-TERM 101", "health", "-TERM 201"]),
        ("system", ["--rollback", "abcdef01"], ["-TERM 101", "health", "-TERM 201"]),
        (
            "system-recover-server",
            ["--rollback", "abcdef01"],
            ["-TERM 103", "health", "-TERM 201"],
        ),
        ("system-recover-host", ["--rollback", "abcdef01"], ["-TERM 101", "health", "-TERM 203"]),
        ("system-delayed", ["--rollback", "abcdef01"], ["health", "-TERM 201"]),
        (
            "gui",
            [],
            [
                "kickstart -k gui/501/ai.omnigent.server",
                "health",
                "kickstart -k gui/501/ai.omnigent.host",
            ],
        ),
        ("local", [], ["stop", "health"]),
        ("local-wrapper", [], ["stop", "health"]),
        (
            "local-wrapper-fallback",
            ["--rollback", "abcdef01"],
            ["stop", "kickstart gui/501/ai.omnigent.host", "health"],
        ),
    ],
)
def test_deploy_active_jobs(tmp_path, layout, args, expected):
    result = _run_deploy(tmp_path, layout, *args)
    assert result.returncode == 0, result.stderr
    assert "sudo" not in result.stdout + result.stderr
    assert (tmp_path / "events").read_text().splitlines() == ["install", *expected, "health"]
    backups = list((tmp_path / "omnigent-backups").glob("plist-*/*.plist"))
    jobs = ["host"] if layout.startswith("local") else ["host", "server"]
    assert sorted(path.name for path in backups) == [f"ai.omnigent.{job}.plist" for job in jobs]
    source = tmp_path / ("daemons" if layout.startswith("system") else "Library/LaunchAgents")
    assert all(path.read_bytes() == (source / path.name).read_bytes() for path in backups)


@pytest.mark.parametrize("args", [(), ("--rollback", "abcdef01")], ids=["deploy", "rollback"])
@pytest.mark.parametrize(
    ("job", "policy"),
    [
        ("server", None),
        ("server", False),
        ("server", 1),
        ("server", "true"),
        ("server", b"invalid-marker"),
        ("host", None),
        ("host", True),
        ("host", {}),
        ("host", {"SuccessfulExit": True}),
        ("host", {"SuccessfulExit": 0}),
        ("host", {"SuccessfulExit": "false"}),
        ("host", b"invalid-marker"),
    ],
)
def test_deploy_requires_daemon_keepalive(tmp_path, args, job, policy):
    events = tmp_path / "events"
    events.touch()
    result = _run_deploy(tmp_path, "system", *args, policies={job: policy})
    assert events.read_text().splitlines() == []
    assert result.returncode != 0
    assert f"ai.omnigent.{job}" in result.stderr
    assert "KeepAlive" in result.stderr


@pytest.mark.parametrize(
    ("layout", "expected", "error"),
    [
        ("both", [], "both system and GUI"),
        ("invalid", [], "launchd PID"),
        ("mixed-local", [], "--server"),
        ("gui-empty", [], "--server"),
        ("gui-missing", [], "--server"),
        ("gui-other", [], "--server"),
        ("gui-other-inline", [], "--server"),
        ("gui-duplicate", [], "--server"),
        ("query-error", [], "cannot query"),
        ("gui-error", [], "cannot query"),
        ("domain-error", [], "cannot query"),
        ("domain-multiline", [], "cannot query"),
        ("domain-other-uid", [], "cannot query"),
        ("domain-multiline-other-uid", [], "cannot query"),
        ("domain-multiline-extra", [], "cannot query"),
        ("domain-unrelated", [], "cannot query"),
        ("gui-wrapper", [], "--server"),
        ("local-wrapper-missing", [], "--local"),
        ("local-wrapper-duplicate", [], "--local"),
        ("local-wrapper-mixed", [], "--local"),
        ("local-wrapper-prefix", [], "--local"),
        ("local-wrapper-two-entries", [], "--local"),
        ("local-no-block", [], "--local"),
        ("local-unterminated", [], "--local"),
        ("local-two-blocks", [], "--local"),
        ("orphan", [], "--local"),
        ("timeout", ["install", "-TERM 101", "health"], "server: expected one new PID"),
        ("system-stopped", [], "launchd PID"),
        ("stale", ["install", "-TERM 101"], "server: expected one new PID"),
        ("stuck-server", ["install", "-TERM 101"], "server: expected one new PID"),
        ("unhealthy", ["install", "-TERM 101", "health"], "server: expected one new PID"),
        (
            "stuck-host",
            ["install", "-TERM 101", "health", "-TERM 201"],
            "host: expected one new PID",
        ),
        (
            "gui-stopped-host",
            [
                "install",
                "kickstart -k gui/501/ai.omnigent.server",
                "health",
                "kickstart -k gui/501/ai.omnigent.host",
            ],
            "host: expected one new PID",
        ),
    ],
)
def test_deploy_daemon_failure_stops_without_retry(tmp_path, layout, expected, error):
    events = tmp_path / "events"
    events.touch()
    result = _run_deploy(tmp_path, layout)
    assert result.returncode != 0
    assert error in result.stderr
    assert "sudo" not in result.stdout + result.stderr
    assert events.read_text().splitlines() == expected


def test_deploy_rollback_names_command_for_stopped_system_host(tmp_path):
    result = _run_deploy(tmp_path, "system-stopped-host", "--rollback", "abcdef01")
    assert result.returncode != 0
    assert "sudo launchctl kickstart system/ai.omnigent.host" in result.stderr
    assert "DEPLOY CHECK FAILED" in result.stderr
    assert (tmp_path / "events").read_text().splitlines() == ["install", "-TERM 101", "health"]


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        ("system-conflict", []),
        ("system-invalid", []),
        ("system-pgrep-error", []),
        ("system-running", []),
        ("system-stopped", ["install"]),
        ("system-stale-recovery", ["install"]),
    ],
)
def test_deploy_rollback_requires_consistent_daemon_recovery(tmp_path, layout, expected):
    events = tmp_path / "events"
    events.touch()
    result = _run_deploy(tmp_path, layout, "--rollback", "abcdef01")
    assert result.returncode != 0
    assert "PID" in result.stderr
    assert events.read_text().splitlines() == expected


@pytest.mark.parametrize(
    ("layout", "error"),
    [("system", "cannot replace system jobs"), ("query-error", "cannot query")],
)
def test_deploy_rollback_mode_requires_known_gui_layout(tmp_path, layout, error):
    (tmp_path / ".omnigent").mkdir()
    (tmp_path / "ai.omnigent.host.plist").write_text("service_entry --local")
    result = _run_deploy(tmp_path, layout, "--rollback-mode", str(tmp_path))
    assert result.returncode != 0
    assert error in result.stderr
    assert not (tmp_path / "events").exists()
