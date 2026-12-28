# Fork repo workflow

Issue, PR, label and release conventions for the `jholze/omnigent` fork, aligned
with upstream `omnigent-ai/omnigent`. Everything here is fork-owned; upstream
syncs do not touch this directory.

## Labels as code

`labels.json` is the source of truth:

- `labels`: upstream labels that apply to the fork (same name, color and
  description, `"source": "upstream"`) plus the fork-only set (`fork:*`).
- `renames`: GitHub default labels renamed in place, so attached issues keep them
  (`bug` → `Bug`, `documentation` → `Docs`, `enhancement` → `Feature`,
  `accessibility` → `focus: ux`).
- `skipped_upstream`: upstream labels left out on purpose, each with a reason.

| Group | Labels |
|---|---|
| Type | `Bug`, `Feature`, `Docs`, `fork:chore` |
| Priority / severity | `P0-critical` … `P3-low`, `severity:S0` … `severity:S3` |
| Component | `comp:*` (paths in `.github/areas.json`) |
| Size | `size/XS` … `size/XL` (upstream `.github/scripts/pr-size`) |
| Triage / review | `needs-triage`, `triaged`, `needs-info`, `needs-issue`, `needs-demo`, `waiting-for-review`, `waiting-on-author`, `stale`, `duplicate`, `invalid`, `question`, `wontfix`, `good first issue`, `help wanted` |
| Dependencies | `dependencies`, `github_actions`, `javascript`, `python`, `python:uv`, `rust` (used by `dependabot.yml`) |
| CI / compat | `nightly-failure`, `intentional-api-break` |
| Focus | `focus: ux` |
| Fork | `fork:own-feature`, `fork:upstream-sync`, `fork:upstream-candidate`, `fork:deploy`, `fork:chore` |

Skipped upstream groups (full list with reasons in `labels.json`): version labels
(`0.3.0`, `0.5.0`), bot/source markers (`devin`, `databricks-contributor`,
`source:brickroad`, `error-analysis-agent-created`, `openui-trial`), workflows the
fork does not run (`spam-check`, `review-sla-escalated`, `approved`, `automerge`,
`e2e-approved`, `dependency-floor-approved`, `skip-security-scan`,
`skip-e2e-ui-test`, `ui-preview`, `update-ui-snapshot`, `needs-doc-update`,
`no-doc-update`), the repro agent (`validated:*`, `validating`), upstream roadmap
labels (`focus: community/managed/oss`, `area: oss`, `Stack B (post-MVP)`),
undocumented markers (`DNB`, `feature:ready`, `git-credential`), the legacy
`Sandbox` (use `comp:sandbox`) and `ruby` (no Ruby ecosystem here).

Commands (dry run unless `--apply`; labels are never deleted except a mapped
rename whose target already exists):

```bash
python3 .github/fork/scripts/sync_labels.py --repo jholze/omnigent           # plan
python3 .github/fork/scripts/sync_labels.py --repo jholze/omnigent --apply   # write
python3 .github/fork/scripts/sync_labels.py --repo jholze/omnigent --upstream-diff
```

`--upstream-diff` lists upstream labels in neither list (`new_upstream`),
mirrored labels whose color or description changed (`drifted`) and mirrored
labels upstream removed (`gone_upstream`). Add each new one to `labels` or
`skipped_upstream`. The `Fork labels` workflow applies the file on change and
writes the upstream diff to its job summary every Monday.

## Automation (`Fork triage`, `Fork stale`)

Deterministic, no model calls (`.github/fork/scripts/auto_label.py`):

- Pull requests (same-repo only): `comp:*` from changed paths, `size/*` from the
  diff, a type from the conventional-commit title (`feat`/`perf` → `Feature`,
  `fix` → `Bug`, `docs` → `Docs`, `chore`/`refactor`/`test`/`ci`/`build` →
  `fork:chore`) or else the branch prefix, and `fork:upstream-sync` for
  `Upstream-Sync:` / `Sync upstream` titles or `sync/upstream*` branches.
  A type already on the PR is kept, including one set from an earlier title;
  after a retitle, change the type label by hand.
- Issue link: the check fails and `needs-issue` is added when the body has no
  `Closes/Fixes/Resolves/Refs/Part of/Related to #N` (or a full URL to an issue of this
  repo) outside HTML comments and code, unless the PR is `Docs`, `fork:chore`,
  `fork:upstream-sync` or `dependencies`. Dependabot PRs are skipped (their
  token cannot label).
- The workflow runs the scripts from the default branch, so a PR opened before
  a script change reaches `main` is checked with the old rules.
- Issues: `needs-triage` until a priority or `triaged` is set; a type when the
  title says so (`[Bug]`, `E2E:`, `fix:` → `Bug`; `[Feature]`, `feat:`,
  `Epic:`, `[build]`/`[prototyping]`/`[polish]` → `Feature`; `docs:` → `Docs`).
- Stale: label only after 90 days (issues) / 30 days (PRs); nothing is closed.
- Backfill open items: `python3 .github/fork/scripts/auto_label.py backfill --repo jholze/omnigent [--apply]`.

Follow-up: type/priority for free-text issues needs judgment. Planned as a
cheap model (DeepSeek) step; the fork's Actions have no model key, so it is not
wired up. Upstream's `issue-triage.yml` / `issue-prioritization-v2.yml` stay
disabled.

## Templates

`.github/pull_request_template.md` and `.github/ISSUE_TEMPLATE/*` are upstream
files with fork additions: English, ACs with stable IDs (`AC-1` …), AC markers
`[NEW|CHANGED|REMOVED vX YYYY-MM-DD: reason]`, a changelog table
(`Version | Date | AC | Change | Reason | Approved by`), phone-width
evidence for UI changes, and an issue reference. On upstream sync conflicts keep
the fork additions; the PR template must keep the headings and checkboxes that
`.github/scripts/pr-template/validate.py` requires.

## Releases

Version: `v<upstream release>-fork.<n>`, e.g. `v0.25.0-fork.1`. `<upstream>` is
the release the deployed build is based on; `<n>` counts published fork
releases for that base (`.github/fork/scripts/fork_version.py`). Releases are **drafts
only**; publish by hand on GitHub. Notes are grouped by label
(`.github/release.yml` for generated notes, `.github/release-drafter.yml` for
the draft; both use the same categories).

The workflow reads `omnigent/version.py` at the target commit through `gh`,
falling back to the newest versioned `Upstream-Sync:` subject if unavailable.
Both the workflow and installed CLI use release versions unchanged. A development
version `X.Y.0.devN` maps to `X.(Y-1).0`, so `0.27.0.dev0` gives `0.26.0`.
A zero minor or nonzero patch on a development version requires an explicit
release base. `--base` accepts release versions only.

- After `scripts/fork/deploy-local.sh` deployed a commit, run
  `scripts/fork/release-draft.sh`. It reads version and commit from the
  installed `omnigent --version`, then creates or updates the draft for that
  tag, targeting the deployed commit. Explicit form:
  `scripts/fork/release-draft.sh <sha> 0.25.0`.
- The `Fork release drafter` workflow keeps the same draft current on every push
  to `main` (target: `main`) until `release-draft.sh` pins it to a deployed
  commit; a pinned draft (body starts with `Deployed commit:`) is left alone.
  Re-run `release-draft.sh` after the next deploy to move it.
- With no published fork release yet, the first draft lists every merged PR.

## GitHub Actions outage (since 2026-11-21)

No workflow run was created after 2026-11-21 23:22 UTC: no push, pull request,
schedule or manual run. `actions/permissions` reports `enabled: true, allowed:
all` and both self-hosted runners are online, yet a manual dispatch returns
`422 Actions has been disabled for this repository`. Re-saving the setting does
not clear it, and other repositories of the same account still run. The block
is on GitHub's side for this repository; the owner sees its reason as a banner
on the repository's Actions tab and clears it there or through GitHub Support.

## Ticket quality

`Fork ticket request` runs on PR events without permissions or checkout.
Its completion triggers `Fork ticket quality` via `workflow_run`. Only the
trusted default branch supplies code and the Docker build context. The verifier
matches the triggering repository, branch and SHA to one open PR targeting main.

Follow the [versioned standard](ticket-quality.md). The `Fork ticket quality`
workflow runs trusted base code on a hosted runner for PRs to main. It
resolves one local issue with the triage parser. Closing links take precedence
over references. Multiple closing links are ambiguous. For unlinked PRs, the
live labels, title and branch determine exemptions exactly as in fork triage.
Use `## Acceptance criteria` or the form's level-three heading and one `-
**AC-1:** ...` bullet per active ID. Strike removed IDs.

Configure the Actions secret `TICKET_MODEL_KEY` for OpenAI Chat Completions
and set the Actions variable `TICKET_MODEL` to an accessible JSON-mode model.
Require the `ticket-quality` commit status on main. The verifier reads
contents, issues and pull requests. Only separate status jobs can write commit
statuses. A missing key fails linked runs. Model requests transmit the body,
selected base source and generated evidence to the provider. Limit spend on
the key because PR events trigger paid requests. No credentials enter Docker.

The trusted base archive supplies the Docker build context and both lockfiles.
The solver inspects a read-only archive in disposable offline containers with
Python 3.12, pytest, Node and the web workspace dependencies. It submits exact
text edits and one shell assertion per AC. Checks must work with that image,
using `/tmp` for scratch space. At least one check must exit 1 on base, others
may exit 0. All must exit 0 on the edited archive. A separate stateless model
call evaluates the diff and both sets of results against the body. Any missing
proof fails. The candidate is disposable and never applied to the PR. After
editing a ticket, rerun the workflow for the current head because editing the
issue alone does not trigger a PR event.

Run the same offline replay tests as Linux PR CI without a model key. Build
from a trusted commit only. The build downloads dependencies.

```sh
git archive HEAD | docker build -f .github/fork/ticket.Dockerfile -t ticket-quality:local -
python3 .github/fork/scripts/ticket_quality_test.py
```
