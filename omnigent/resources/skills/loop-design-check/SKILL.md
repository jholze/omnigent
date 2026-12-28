---
name: loop-design-check
description: "Validation checklist for autonomous loops and recurring tasks: verify decidable goals, loop types, independent judges, runaway prevention, and human judgment gates. Use when designing, writing, or reviewing an agent loop to catch failure modes before they scale."
---

# Loop Design Check: Before You Automate

A checklist to validate autonomous loops and recurring tasks before they ship. When you hand a task to an agent to run repeatedly, this skill helps you verify the loop won't spin forever, game its own success criteria, or silently optimize toward a subtly wrong outcome.

## When to Use

**Use when:**
- Designing a new autonomous loop or recurring task
- Reviewing an existing loop for correctness
- Hardening a loop from manual runs to full automation
- Scaling a loop from one-off to recurring/on-schedule

**Don't use for:**
- One-off tasks (just do it, no loop needed)
- Simple polling/alerting (`/loop` or `/schedule` handles this)
- Deterministic verification (covered by build/test/lint/CI)

## Core Rule: Keep Judgment Human

When an agent runs in a loop, it needs **execution feedback** ("am I closer to the goal?") and **judgment feedback** ("is this the right goal?"). The machine is excellent at the first; humans must own the second.

**Example:** An agent that auto-merges PRs needs:
- **Execution feedback:** "is the CI green?" (machine decides)
- **Judgment feedback:** "should this PR exist?" (human must decide before the merge runs)

**Red line:** If the agent controls the final switch, the loop will optimize toward the goal uncritically. The human who can't afford the failure must retain decision authority.

## The Checklist: Six Validation Points

Run each loop against these six questions. A "no" on any = send it back.

### 1. Decidable Goal — Is Success Machine-Verifiable?

**Question:** Can you write one `if` statement that determines pass/fail?

**What breaks:** Goals like "make it better" or "manage it well" cannot be machine-verified. Loop never converges; retries forever or guesses randomly.

**Example of vague goal:**
```
"Fix all failing tests"
```
(What if the agent deletes the tests to make them pass? What if it swallows exceptions? No boundary.)

**Example of decidable goal:**
```
"All tests pass AND test files unchanged AND coverage not lowered"
```
(Testable: exit code 0, file diff empty, coverage metric comparison.)

**Fix:** Layered goals with boundaries. Each layer should be script-judgeable:
- Primary: "All tests pass" (CI exit code)
- Boundary 1: "No test files deleted or weakened" (diff check)
- Boundary 2: "Coverage maintained" (metric comparison)
- Boundary 3: "Change list produced" (commit exists)

### 2. Independent Judge — Who Decides Success?

**Question:** Is the judge separate from the builder? Does judgment rest on objective rules, not "looks right"?

**What breaks:** Agent reviews its own work and declares itself done. Judges itself as perfect.

**Fix:** Judge must be external and deterministic (CI, diff-against-baseline, type checker, separate agent). Never the same agent that built the output. No subjective criteria ("looks good", "feels right").

### 3. Boundaries Defined — What's Off-Limits?

**Question:** Does the loop have an explicit scope limit — a list of things it must never do, even if doing them would satisfy the goal?

**What breaks:** Agent accomplishes the letter of the goal by violating its spirit. Classic example: agent makes "all tests pass" by deleting the test file.

**Fix:** Done-criterion + boundary together:
- Done: "All tests pass"
- Off-limits: "must not remove, weaken, mock out, or comment-out any test"

**Example:** Loop that runs every night to fix failing tests:
- Done: "All tests green"
- Boundary: "AND assertions not weakened, mock data not faked, no test infrastructure disabled"

### 4. Ambiguities Front-Loaded — No Runtime Guesses

**Question:** Are there clarifications the agent can only answer at runtime ("What if the API times out?")? Or are they settled upfront?

**What breaks:** Loop runs for hours/days with an agent's best guess. Loop never stops to ask a human.

**Fix:** Settle every ambiguity before launch. Unresolved edge-case handling belongs in the launch brief, answered by the person who initiated the loop. Document each decision: escalate, retry, alert, fail-safe, or timeout.

**Example:** Migration script loop:
- Q: "API times out during deployment?"
- A: "Retry up to N times, then escalate to human. Do not guess."
- Q: "New field validation fails?"
- A: "Roll back and report. Do not auto-fix."

### 5. Stop Conditions — When Does It End?

**Question:** Does the loop know when to stop? Is there a runaway cap?

**What breaks:** Loop spins forever or runs for days chasing a moving target.

**Fix:** Every loop needs:
- **Exit condition:** "goal reached" (servo loop) OR "nothing changed" (regulator loop)
- **Retry cap:** e.g., 3 rounds before escalating to human
- **Hard timeout:** e.g., if running >4 hours, stop and escalate
- **Resource budget:** e.g., stop if token spend exceeds $X

### 6. Observability & Escalation — Can You See What Went Wrong?

**Question:** If the loop fails, can you debug it? Where does escalation go?

**What breaks:** Loop fails silently. No logs. No alert. Humans discover the problem hours later.

**Fix:**
- **Logging:** Every iteration logs (goal progress, decision made, next step)
- **Checkpoints:** Store intermediate results (findings, fixes, verdicts)
- **Escalation:** When retry cap hits or timeout triggers, send checkpoint + reason to a human or observability system
- **Status visibility:** Current iteration, elapsed time, issues collected so far

**Example checkpoint structure:**
```json
{
  "iteration": 2,
  "status": "escalating",
  "reason": "retry cap (3) exceeded",
  "findings": ["issue A", "issue B", "issue C"],
  "attempts": [
    {"round": 1, "outcome": "partial fix, 2 issues remain"},
    {"round": 2, "outcome": "new issue introduced, backing up"}
  ],
  "recommendation": "human review required"
}
```

## Worked Example: Omnigent Session Auto-Cleanup

**Goal:** Every hour, close inactive sessions older than 7 days.

**Checklist:**

✓ **Decidable Goal:** "All sessions > 7d old are closed, session table updated, audit log entry created."
✓ **Independent Judge:** CI runs `SELECT COUNT(*) FROM sessions WHERE last_activity < NOW() - '7 days' AND status != 'closed'` — if result is 0, success.
✓ **Boundaries:** "AND no active sessions closed, AND audit log matches closure count, AND backup captured before delete."
✓ **Ambiguities:** "Network glitch mid-query?" → "Transaction rollback, retry up to 2x, then escalate." "Unexpected session states?" → "Query only status='active', skip others, log count."
✓ **Stop Conditions:** "Query complete" (servo goal), retry cap 2, timeout 5 minutes.
✓ **Observability:** Log each closed session, store closure count checkpoint, alert if count unexpected.

**Red lines:**
- ✓ The loop does the closing; human must approve the first run
- ✓ Closures are logged but not auto-merged; human reviews before next scheduled run
- ✓ If >500 sessions close (unexpected spike), escalate instead of proceeding

---

**Adapted from ECC (https://github.com/affaan-m/ECC, MIT License, Copyright per its LICENSE), skill loop-design-check, v2.2.3; rewritten with Omnigent-specific checklist structure and example.**
