# Ticket quality standard v1.0 (2026-12-27)

Write for an agent that has never seen the chat. This supplement yields to
[AGENTS.md](../../AGENTS.md), the [fork workflow](README.md) and the
[issue forms](../ISSUE_TEMPLATE/) on conflict. The [PR template](../pull_request_template.md)
remains the source for PR evidence. The baseline is `85e87a22`. **exists** means
already required, **adapt** strengthens existing guidance, **new** adds a rule.
Keep IDs stable across revisions, including after retirement.

## Functional requirements

| ID | Status and source | Requirement |
|---|---|---|
| FR-1 | exists · both forms and fork workflow | Use the applicable English template, complete required fields and apply fork labels. |
| FR-2 | adapt · Description / Problem or use case | State who encounters the problem, what happens, what should happen and the observable impact. For a feature show the gap in today's workflow. |
| FR-3 | adapt · Steps to reproduce / Version | Give a baseline revision, relevant environment, harness and mode, prerequisites, literal inputs, ordered steps and observable output. Include timing or retry windows when relevant. For intermittent cases give the form's alternative evidence and a controlled way to test it. |
| FR-4 | new | Label evidence as executed, reported or inferred. Separate verified cause and affected paths from hypotheses. Check claims against the cited revision. |
| FR-5 | new | State boundaries, preserved behavior and exclusions. Give a recommendation and safe default for each open decision. Resolve blockers before submission. |
| FR-6 | exists · AGENTS.md and both forms | Assign stable AC-n IDs. Never reuse or renumber. Use `[NEW vX YYYY-MM-DD: reason]`, CHANGED or REMOVED markers, retain struck prior text and end with the fork changelog table. |
| FR-7 | adapt · Acceptance criteria | Give each active AC exactly one observable expected result under explicit conditions. Split independent outcomes, modes and unchanged behaviors. Include regression cases and say how to check each result. |
| FR-8 | exists · PR template and AGENTS.md | Map new or changed ACs to passing final-head tests. Keep Unit, Integration, E2E, Manual and Existing tests in PR test coverage. Neither issue form has that checklist. Keep desktop and 390×844 evidence for UI changes. |
| FR-9 | new · approved by Jens 2026-12-27 | Before merge, normal CI gives a fresh agent only the issue body as task context. It must reproduce the problem and deliver its own fix. Check that fix against repository tests or the acceptance criteria. A pass fulfills this standard automatically. Failure or missing evidence means the ticket is not ready to merge. No human ticket review. |

## Quality constraints

| ID | Status | Requirement |
|---|---|---|
| NFR-1 | new | Make the body self-contained. Links are supporting material only. Use sanitized fixtures and omit credentials. |
| NFR-2 | new | Exclude chat, title, PR description, diff, reviews and prior runs. Allow only fixed tooling instructions, clean base source and the run's own observations. |
| NFR-3 | adapt · fork workflow | Preserve issue-link exemptions. A ticket pass does not replace PR tests or other merge gates. |

## Acceptance criteria

- AC-1 (new) A self-contained ticket with independently verified regression evidence passes CI. [NEW v1.0 2026-12-27: autonomous proof]
- AC-2 (new) An input containing extra context fails isolation. [NEW v1.0 2026-12-27: isolation]
- AC-3 (new) A passing baseline alone fails reproduction. [NEW v1.0 2026-12-27: reproduction]
- AC-4 (new) An unverified active criterion blocks success. [NEW v1.0 2026-12-27: completeness]

## Finding on the rewritten example

Issue #292 illustrates concrete retry inputs and labels code-reading evidence.
Its AC-3 combines AC-1 and AC-2 under waited execution. Split keyed and unkeyed
retries. AC-5 joins accepted-message replay and error-result non-storage with
“and”. Give each preservation guarantee its own ID. This finding leaves the
issue unchanged.

| Version | Date | AC | Change | Reason | Approved by |
|---|---|---|---|---|---|
| v1.0 | 2026-12-27 | AC-1 through AC-4 | Created | Ticket-only verification | Jens (FR-9) |
