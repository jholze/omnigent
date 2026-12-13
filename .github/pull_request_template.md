<!--
For AI-written descriptions:
- Follow this template (Related issue, Summary, Test Plan, Demo, Type of change, Test coverage, Coverage notes, Release notes, Changelog).
- Keep it concise; explain the cause, fix, and proof once, in plain language.
- For non-trivial changes, open the Summary with a 1–2 sentence ELI5; add a diagram when it
  makes a relationship or sequence easier to follow.
- Keep every section and checkbox row in place, except Changelog when instructed below.
- Choose exactly one Release notes checkbox; if Yes, write the entry in Changelog.
- For UI changes (the "UI / frontend change" box below), fill in the Demo
  section: attach a screenshot or screen recording of the new behaviour.
Fork rules (jholze/omnigent, see .github/fork/README.md):
- Write in English.
- Reference the issue (Closes/Fixes/Refs/Related to #N); the Fork triage check fails
  without one, except for docs, chore/CI and upstream-sync PRs.
- List the acceptance criteria this PR covers by their stable IDs (AC-1, ...).
  Mark each new, changed or removed AC: [NEW vX YYYY-MM-DD: reason],
  [CHANGED vX YYYY-MM-DD: reason], [REMOVED vX YYYY-MM-DD: reason].
  Keep the old text struck through below a changed AC; a removed AC keeps its
  ID as struck text. Each new or changed AC needs a passing test on the final head.
- UI changes need a phone-width (390×844) capture as well as desktop.
-->

## Related issue

<!--
Link the issue this PR addresses with a closing keyword so GitHub auto-links it
(and closes it on merge): e.g. `Closes #123`. One issue per PR. Linking also
gives this PR the issue's priority in the review queue. If an older, still-open
community PR already closes the same issue, the newer one may be auto-closed as
a duplicate (maintainer PRs are exempt).

If this is either a `Refactor / chore`, `Docs`, or `Test / CI` *Type of change* 
below, then no issue is required to be associated. 
-->

Closes #

## Summary

<!-- What changed and why, in 1-3 bullets or a short paragraph. -->

## Acceptance criteria

<!--
One line per AC this PR covers, by stable ID from the issue. Keep IDs stable;
never renumber. Example:
- AC-3 Templates: PR template carries the fork rules. [NEW v0.25.0-fork.1 2026-12-13: initial]
-->

## AC changelog

<!-- One row per AC added, changed or removed by this PR; delete unused rows. -->

| Version | Date | AC | Change | Reason | Approved by |
|---|---|---|---|---|---|
| vX.Y.Z-fork.N | YYYY-MM-DD | AC-n | NEW / CHANGED / REMOVED | why | name |

## Test Plan

<!-- How was this change tested? Describe the steps, commands, or scenarios used to verify it. Include a screenshot or recording where helpful. -->

## Demo

<!--
Choose the evidence format that applies. UI / frontend changes require video or
images. For non-visual changes, put reproducible evidence here or in Test Plan.
-->

- [ ] Visual demo attached below
- [ ] Phone-width (390×844) capture attached (required for UI / frontend changes)
- [ ] Non-visual evidence provided below or in Test Plan
- [ ] Not applicable — no behavioral change

## Type of change

- [ ] Bug fix
- [ ] Feature
- [ ] UI / frontend change
- [ ] Refactor / chore
- [ ] Docs
- [ ] Test / CI
- [ ] Breaking change

## Test coverage

<!-- Check all that apply. Be honest: reviewers and agents use this to spot coverage gaps. -->

- [ ] Unit tests added / updated
- [ ] Integration tests added / updated
- [ ] E2E tests added / updated
- [ ] Manual verification completed
- [ ] Existing tests cover this change
- [ ] MCP tool/API change: live test (tools/list + one real call on target instance after deploy) recorded as PR comment, or N/A
- [ ] Not applicable

## UX review

<!--
Required when the diff touches a team-chat surface (web/src/chat, the Chat
entry, or tests/e2e_ui/team_chat). The note is the UX reviewer's report
against docs/ux/chat-review-checklist.md. Leave the box unchecked for a
change that does not touch that surface.
-->

- [ ] UX review note against docs/ux/chat-review-checklist.md

## Coverage notes

<!--
Optional — but required if you checked "Manual verification completed" or
"Not applicable" above. Describe what you verified manually, or why automated
test coverage is not needed for this change.
-->

## Release notes

Should this change be included in the release notes? Choose exactly one.

- [ ] No — no noteworthy user-facing change.
- [ ] Yes — include the entry in the Changelog section.

<!--
Choose Yes only for outstanding user-facing features, bug fixes, UX changes,
and breaking changes. Breaking changes must choose Yes and explain the
compatibility impact in Changelog. Features behind a feature flag are eligible
only once the flag is enabled for users.
Choose No for small fixes or improvements, features behind disabled flags, and
internal changes such as CI, refactors, test-only changes, or dependency bumps
with no user impact. Keep this section and both checkboxes.
This records the author's recommendation; maintainers curate the release notes.
-->

## Changelog

<!--
One line, in the user's voice, describing the user-facing change. The category
is taken from the "Type of change" boxes above (e.g. UI / frontend change renders
as "[UI] <your line>"), so don't repeat it here — just describe the change. The
PR link and author credit are added for you.

If you chose Yes in Release notes, replace the placeholder with your entry.
If you chose No, DELETE THIS WHOLE SECTION. The complete changelog will still
use the PR title and credit the author. A Breaking change must always keep
this section.

Example:  `omnigent run --watch` reruns an agent when files change
-->

<Add a line to describe the change, else delete this section>
