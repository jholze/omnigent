---
name: santa-method
description: "Quality gate using paired, isolated reviewers before high-stakes output ships: both reviewers must approve against the same checklist, issues are pooled and fixed, and the cycle repeats at most N rounds before escalating to a human. Use before production deploys, compliance submissions, or any output where a single review carries unacceptable bias risk."
---

# Santa Method: Paired-Reviewer Gate

A pre-ship quality gate that pairs two completely isolated reviewers against the same checklist. Because each reviewer starts fresh with no knowledge of the other's findings, one reviewer's blind spot gets caught by the other — and both must agree before the output advances.

## When to Apply

Apply this gate when the cost of a defect escaping review exceeds the cost of running it:

- Deploying to production without a human in the loop
- Submitting to a compliance or regulatory checkpoint
- Publishing content where accuracy or brand tone matters
- Generating code that will run without further human inspection
- Any pipeline stage where a single-reviewer bias could propagate downstream

Skip it for internal drafts, exploratory spikes, or anything already verified deterministically (CI, type checks, linters cover those).

## Overview

1. **Produce** — the generator creates the deliverable as normal
2. **Gate** — two isolated reviewers each assess it independently against the same checklist
3. **Decide** — if both approve, advance; otherwise collect all objections and repair
4. **Repair loop** — apply fixes, restart with fresh reviewers; repeat up to the configured round cap
5. **Escalate** — if the cap is reached without approval, hand off to a human with a full audit trail

## The Checkpoint List

The gate lives or dies on how well the checkpoint list is written. Each item must be verifiable: either the output satisfies it or it doesn't, with no room for "it depends".

**Template:**
```
Checkpoint: <what property must hold>
Pass if: <concrete, testable condition>
Fail if: <concrete, testable counter-condition>
```

**Example for a migration script checkpoint list:**
```
Checkpoint: SQL syntax is valid for the target database
Pass if: dry-run parser exits 0 with no errors
Fail if: parser reports any syntax error or unsupported feature

Checkpoint: No irreversible column deletion without documented backup
Pass if: DROP COLUMN only appears after a confirmed pg_dump step
Fail if: DROP COLUMN present and no backup step precedes it in the script

Checkpoint: Rollback procedure covers every forward change
Pass if: each ALTER TABLE has a matching REVERT block
Fail if: any ALTER TABLE lacks a corresponding REVERT
```

Vague checkpoints ("looks clean", "seems reasonable") produce useless reviews. Write each one so a reviewer with no context can answer yes or no.

## Reviewer Setup

Each reviewer session receives:

1. **The original task description** — what the work was supposed to accomplish
2. **The output under assessment** — the deliverable as-is
3. **The checkpoint list** — same list for both, verbatim
4. **A notice of isolation** — each reviewer is told they are assessing alone

Reviewers must not see each other's output before submitting their own. Use separate `sys_session_create` calls, not follow-up messages in the same session.

**Assessment schema each reviewer returns:**
```json
{
  "outcome": "approved" | "rejected",
  "checkpoint_results": [
    {
      "item": "exact checkpoint text",
      "result": "pass" | "fail",
      "evidence": "what I observed that led to this result"
    }
  ],
  "blocking_items": ["item text", "..."],
  "advisory_items": ["item text", "..."]
}
```

**Model selection:** prefer Sonnet or Haiku reviewers for cost efficiency. Reserve Opus for the highest-stakes gates (legal, compliance). Never use the same model session that generated the output — it will carry the same systematic tendencies.

## Decision Logic

After both reviewers return:

```
if reviewer_1.outcome == "approved" AND reviewer_2.outcome == "approved":
    → advance the output

else:
    blocking = deduplicate(reviewer_1.blocking_items + reviewer_2.blocking_items)
    advisory = deduplicate(reviewer_1.advisory_items + reviewer_2.advisory_items)
    → enter repair loop
```

Blocking items from either reviewer — even if only one of the two flagged it — go into the repair set. A single reviewer catching a defect is enough; we do not require both to agree on every issue.

## Repair Loop

```
round = 0
max_rounds = 3  # configure per use case

while round < max_rounds:
    apply repairs to blocking_items only
    start new reviewer sessions (not continuations of previous ones)
    collect verdicts
    
    if both approved:
        record: outcome=passed, rounds=round+1
        advance output
        break
    
    round += 1

if round == max_rounds:
    record: outcome=escalated, rounds=round
    hand off to human with:
      - final output version
      - all repair attempts so far
      - remaining blocking_items
      - full checkpoint results from each round
```

Each repair cycle must start with fresh reviewer sessions. Prior-round context creates anchoring — reviewers who saw the first attempt will unconsciously give the second more benefit of the doubt.

## Working Example in Omnigent

**Scenario:** An agent is about to merge a PR that changes database session handling.

**Checkpoint list:**
```
Checkpoint: No raw SQL outside designated query modules
Checkpoint: Session objects not held across await points
Checkpoint: All new DB-touching functions have a matching test
Checkpoint: Alembic migration paired with schema change
```

**Step 1:** Agent produces the PR diff as a deliverable.

**Step 2:** Call `sys_session_create` separately for each reviewer. Use the
registered reviewer agent's ID and the same message in both calls. Give each
child a distinct title. For example, the first call uses these arguments:

```json
{
  "agent_id": "ag_reviewer_example",
  "title": "Review A",
  "message": "Assess the pinned PR diff against the supplied checkpoints. Return your assessment as JSON."
}
```

Replace the sample agent ID and include the actual pinned diff reference and
checkpoint list in `message`. Use the default child placement. The second call
uses a distinct title such as `Review B`.

**Step 3:** Collect both results with `sys_read_inbox`, then combine the findings.

**Step 4:** If any checkpoints fail → collect blocking items → open a repair session → push fixes → start a new review cycle.

**Step 5:** After passing or exhausting rounds, write the audit record:
```json
{
  "pr": "omnigent#237",
  "outcome": "passed",
  "rounds_used": 2,
  "checkpoint_list": "...",
  "final_verdict": "both reviewers approved on round 2"
}
```

## Pitfalls

| Problem | Sign | Countermeasure |
|---------|------|----------------|
| Vague checkpoints | Both reviewers approve obviously flawed output | Rewrite each checkpoint to have an objective pass/fail test |
| Approval pressure | Reviewers approve after minimal inspection | Add "Your task is to find defects" to the reviewer prompt |
| Repair drift | Fixing one item introduces another | Fresh reviewer sessions for each cycle; they re-examine everything |
| Budget overrun | Many rounds on large outputs | Lower `max_rounds`; use batch sampling (verify 10–15% of items) |
| Shared blind spot | Both reviewers miss the same class of defect | Add a domain-specific third pass, or route to a human spot-check |

## Integration Notes

- **Before CI gates:** run the santa gate on semantic quality; run CI on correctness
- **After CI gates:** if CI passed but output still has semantic risk, the santa gate adds the layer CI cannot provide
- **Record keeping:** store the full audit JSON from each gate run so defect patterns can be tracked over time

---

Adapted from ECC (https://github.com/affaan-m/ECC, MIT License, Copyright per its LICENSE), skill santa-method, v2.2.3; rewritten for Omnigent's session model and checkpoint-based approach.
