---
name: santa-method
description: "Dual-reviewer verification before shipping: spawn two independent reviewers with the same rubric, merge their findings, fix issues in a convergence loop, and escalate if unresolved. Use when gating production deploys, compliance checkpoints, or high-stakes output."
---

# Santa Method: Dual-Reviewer Adversarial Verification

A two-pass quality gate where independent reviewers verify output against explicit criteria before it ships. The core insight: a single reviewer shares biases with the original author. Two independent, isolated reviewers with the same rubric break this failure mode.

## When to Use

Activate Santa Method when:
- Output ships to production without human spot-check
- Compliance, regulatory, or brand standards must hold
- High-stakes technical decisions (architecture, security, data)
- Risk of hallucination or systematic bias (APIs, claims, generated code)
- Batch operations where spot-checking misses patterns
- Policy changes or decision reversals could cause harm

**Skip if:** task is exploratory, deterministic (covered by tests/lint/CI), or human review is already built in.

## The Process

### Phase 1: Set Up Reviewers

Define your **rubric** — explicit, objective pass/fail criteria. The rubric is everything. Vague rubrics produce vague reviews.

Example rubric for a deployment decision:
- ✓ All acceptance criteria met and verified
- ✓ No security vulnerabilities (checked against OWASP top 10)
- ✓ No rollback blockers introduced
- ✓ Change-log entry present and accurate
- ✗ No untested code paths in hot loops
- ✗ No hardcoded secrets or credentials

### Phase 2: Spawn Two Independent Reviewers

Use `sys_session_create` to launch two review agents in parallel, each with:
- **Same rubric** — both use identical evaluation criteria
- **Full context** — both see the original spec AND the output
- **No shared state** — reviewers don't see each other's assessments
- **Fresh agent instances** — new sessions, not continuations

Each reviewer returns a structured verdict:

```json
{
  "verdict": "PASS" | "FAIL",
  "checks": [
    {"criterion": "...", "result": "PASS|FAIL", "detail": "..."}
  ],
  "critical_issues": ["specific issue 1", "specific issue 2"],
  "suggestions": ["optional improvement"]
}
```

### Phase 3: Merge and Gate

Both reviewers must return `"PASS"`. If either flags issues:
- Collect all critical issues from both reviews
- Deduplicate by root cause
- If there's disagreement, the issue goes to the fixer (better to over-fix)

**Gate rule:** no exceptions. Only "both pass" ships.

### Phase 4: Fix and Re-Review Loop

Repeat up to 3 rounds (configurable):

1. Collect all flagged issues
2. Fix only the flagged problems — no refactoring, scope creep, or rewrites
3. Push / commit the changes
4. Spawn fresh reviewers on the new version
5. Gate again

**After round 3 without consensus:** escalate to a human. Report:
- Output version and head SHA
- All findings and dispositions across rounds
- Which issues remain unresolved
- Fixer's attempt history

**Key invariant:** each review round uses fresh agents. Reviewers must not carry memory from previous iterations.

## Example: Reviewing a Production Deployment Script

**Task:** review a database migration script before it runs in production.

**Rubric:**
- SQL syntax is correct and postgres-compatible
- No data-destructive operations on live tables without backups
- Rollback procedure documented and tested
- Change window estimated and within SLA
- Monitoring and rollback triggers in place

**Step 1:** prepare the rubric, migration script, and rollback plan.

**Step 2:** spawn Reviewer A and Reviewer B via `sys_session_create` with identical instructions:

```
You are an independent production safety reviewer. 
You have NOT seen any other review of this migration.

## Migration to Review
[full script]

## Rollback Plan
[plan]

## Evaluation Rubric
1. SQL syntax and postgres compatibility
2. No unprotected destructive operations
3. Documented rollback procedure
4. SLA-compliant change window
5. Monitoring and triggers in place

For each criterion, assess PASS or FAIL with details. 
Return your verdict as JSON.
```

**Step 3:** merge results.
- Reviewer A: PASS on all criteria
- Reviewer B: FAIL on "No unprotected destructive operations" — script drops a column without a backup

**Gate:** FAIL (Reviewer B flagged an issue)

**Step 4:** fix
- Add pre-migration backup step
- Add conditional drop (column already exists check)
- Update rollback to restore from backup

**Step 5:** re-review with fresh agents

**Result:** both pass → ship the migration.

## Implementation in Omnigent

**Model policy:** use Sonnet or Haiku reviewers (avoid Opus in automated gates). Reviewers must assess rigorously, not rubber-stamp.

**Session spawning:**
```python
# Pseudocode for Omnigent agents
reviewer_a = sys_session_create(
    agent_id=REVIEW_AGENT,
    messages=[{
        "role": "user",
        "content": f"Review this output against the rubric...\n\nRUBRIC:\n{rubric}\n\nOUTPUT:\n{output}"
    }],
    model_override="claude-sonnet-5-5"  # or Haiku for cost
)

reviewer_b = sys_session_create(
    agent_id=REVIEW_AGENT,
    messages=[{...same content...}],
    model_override="claude-sonnet-5-5"
)

# Wait for both to complete
# Merge results
```

**Result handling:**
- Store both verdicts with timestamps
- Log all findings to a checkpoint file
- If PASS: proceed to next phase
- If FAIL: collect issues, dispatch to fixer, return with round count

**Escalation:**
If 3 rounds completed without consensus, write a final handoff:

```json
{
  "status": "escalated",
  "iteration": 3,
  "last_findings": [...],
  "unresolved": [...],
  "recommendation": "human review required",
  "head_sha": "abc123..."
}
```

## Failure Modes and Protections

| Failure | Symptom | Protection |
|---------|---------|-----------|
| Rubric too vague | Reviewers disagree on obvious passes/fails | Rewrite rubric with objective criteria only |
| Reviewer rubber-stamps | Both pass obviously bad output | Adversarial phrasing: "Find problems, don't approve" |
| Shared context bias | Both reviewers miss the same issue | Mitigated by independence; for critical work, add a third reviewer or human spot-check |
| Fix regression | Fixing issue A introduces issue B | Fresh reviewers each round catch new issues |
| Infinite loop | Reviewers keep finding new problems | Hard cap at 3 rounds → escalate |
| Cost explosion | Too many tokens per verification | Use Haiku reviewers, batch sampling (verify 10% of a batch, fix patterns) |

## Integration with Omnigent Workflows

Pair Santa Method with:
- **Review loops** (otto-pr-review-loop): gate the review gate itself
- **Deployment workflows**: run Santa before `--force` deploy steps
- **Policy approval**: use as the "both reviewers pass" before legal/compliance publish
- **Batch operations**: sample 10–15% with Santa, classify failures, fix systematically, re-sample

---

**Adapted from ECC (https://github.com/affaan-m/ECC, MIT License, Copyright per its LICENSE), skill santa-method, v2.2.3; rewritten for Omnigent's agent and session capabilities.**
