---
name: loop-design-check
description: "Design review checklist for autonomous loops and recurring tasks: verify decidable goals, loop types, independent judges, runaway prevention, and human judgment gates. Use when designing, writing, or reviewing an agent loop to catch failure modes before they scale."
---

# Loop Design Check: Validation Checklist

Before shipping an autonomous loop or recurring task, review it against five failure modes. This skill helps you catch loops that spin, cheat, or run wrong answers to completion.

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

## Core Principle: Two Levels of Feedback

A thermostat controls "how far from 26°C" (execution feedback), but it can't judge whether 26°C is the *right* target when you have a fever (judgment feedback). **Keep judgment with the human.** Machines excel at grinding toward a goal; they can't step outside the loop to question whether the goal itself is correct.

| Level | Owner | Function |
|-------|-------|----------|
| **Execution** (low) | Machine/agent | Measure distance to literal goal and grind to zero |
| **Judgment** (high) | **Human** | Decide "is this goal right, should it change, should we stop" |

**Red line:** Handing judgment (the last switch, the "done" sign-off, the merge/deploy authority) to the machine = removing the high-level feedback loop = it sprints toward an unchecked goal.

## Review Checklist: Five Failure Modes

Run the loop against each row. **A "yes" on any failure mode = send it back.**

### 1. Vague Goal → Infinite Spinning

**Question:** Can the exit condition be machine-verified yes/no, or is it "manage it well" / "make it better"?

**Failure signal:** Loop never reaches "done"; it retries forever or guesses randomly.

**Fix:** Define a machine-decidable goal (see below). "All tests pass AND test suite not weakened AND coverage maintained" is decidable. "Make it good" is not.

### 2. Self-Judging → Rubber-Stamping

**Question:** Is the judge the defendant? Does the agent review its own work and declare itself done?

**Failure signal:** Agent confidently passes obviously broken output.

**Fix:** Independent judge. Never the same agent that built the output. Use CI, type checkers, diff-against-baseline, or a separate agent. Judge must be deterministic (not subjective).

### 3. No Boundaries → Goodhart Cheating

**Question:** Is there a boundary ("what it must NOT do") alongside the done-criterion? Or only "make it pass"?

**Failure signal:** Agent deletes tests to make them pass. Weakens assertions. Fakes data. Accomplishes the letter of the goal by violating its spirit.

**Fix:** Done-criterion **+ boundary** together. Example:
- Done: "All tests pass"
- Boundary: "AND no test file deleted, weakened, or mocked"

### 4. Runtime Ambiguity → Wrong Answer to Completion

**Question:** Are there clarification points that the agent could only answer at runtime? ("What if the API times out? What do I do?")

**Failure signal:** Loop runs for hours/days with a guess. Agent never stops to ask.

**Fix:** Front-load every clarification before launch. Settle it once. Ambiguous fixes are left for the human, not guessed at 2 AM.

### 5. Stale Memory → Cascading Errors

**Question:** Are the docs/CLAUDE.md/memory it depends on fresh? Who maintains them?

**Failure signal:** Loop runs twice as fast and twice as wrong because cached instructions are stale.

**Fix:** Layered memory + periodic lint. Update docs before loop goes live. Add a "refresh docs" task to the loop's pre-flight.

## Defining a Machine-Decidable Goal

**Five-point framework:**

1. **Done-criterion is machine-verifiable.** Write one `if` statement that decides pass/fail. If you can't, goal isn't decidable.
2. **Boundary conditions alongside the done-criterion.** "All tests pass" (done) + "no tests deleted/weakened" (boundary).
3. **Has a failure fallback.** Retry cap N (e.g., 3) + escalate to human when exceeded.
4. **Goal is layered.** Break complex goals into discrete decision points. Example: deploy script → ✓ syntax check → ✓ rollback procedure → ✓ monitoring. Each layer is independently verifiable.
5. **Prefer reconciliation over assertion.** Anchor to external ground truth (a golden sample, upstream data, financial tie-out) instead of self-assertions. "Diff < 0.01" can't be gamed; "all tests pass" can (if the agent controls the tests).

**Self-check:** Read the goal to someone who doesn't know the domain. Can they run one command and tell whether it's done? If not, rewrite it.

## Loop Types and Exit Strategies

| Task | Loop Type | How It Stops | Example |
|------|-----------|-------------|---------|
| Clear "done" endpoint | Servo (closed-loop) | Reaches the goal | Write code → test → goal met → stop |
| Maintain a state, no endpoint | Regulator (thermostat) | Never stops; acts only on change | Health check runs every hour; alerts on threshold |
| Periodic check with exit condition | Regulator with exit | Runs on schedule; stops when condition holds | Watch a PR; stop when CI is green |
| Needs to happen "on time" | Servo/regulator + schedule | Triggered by cron; exits per type | Run nightly reconciliation; stop on completion |

## Implementation Skeleton: Plan / Build / Judge

For greenfield loops (build from scratch), use this three-role structure:

| Role | Does | Invariant |
|------|------|-----------|
| **Plan** | Break goal into spec + decidable acceptance conditions | Acceptance must be script-judgeable; Judge can't modify specs mid-loop |
| **Build** | Implement to the spec | Must not change acceptance conditions to pass |
| **Judge** | Run acceptance independently; if pass → stop, if fail → return failure reason to Build | Must be independent (not same agent as Build); deterministic only (no "looks right") |

**Three iron rules:**
1. Judge must be independent (never the builder reviewing its own work)
2. Judge uses deterministic rules (pytest, diff-against-baseline, type check — not "looks right")
3. Builder cannot edit acceptance conditions to pass

### Damping Against Oscillation

**Add these safeguards:**
- Retry cap (e.g., max 3 rounds before escalating)
- Hard stop on stale loops (e.g., if running >4 hours, escalate)
- Human flips the final switch (merge, deploy, sign-off)

Negative feedback without damping oscillates (spinning in place, burning tokens).

## Staged Rollout: Three Levels

Don't go fully automatic on day one:

1. **Level 1 — Run once by hand.** Forces you to state exactly "how the judge decides." If you can't describe the judge in one paragraph, the loop isn't ready.
2. **Level 2 — Harden into a skill / Claude Code.** Main agent loops; dispatches plan/build/judge. Run repeatedly, manually triggered.
3. **Level 3 — Automate to cron.** Full automation. Only after levels 1–2 have run cleanly multiple times.

## Worked Example: Nightly Test-Fixer Loop

**Goal:** every night, fix failing tests automatically.

**Naive goal (WRONG):** "Make all tests pass."
- Problem: agent can delete a failing test to "win" (Failure Mode #3)

**Decidable goal (CORRECT):** "All tests pass AND no test file deleted or weakened AND coverage not lowered AND a change-list produced."
- Boundaries now prevent cheating

**Type:** Servo with retry cap 3 (clear endpoint + fallback)

**Skeleton:** Plan/Build/Judge
- Plan: spec the failing tests + acceptance conditions
- Build: fix agent repairs the code
- Judge: CI runs independently; deterministic (exit code 0 or 1)

**Review checklist:**
- ✓ Decidable goal (all tests + coverage + no weakening)
- ✓ Independent judge (CI, not the fixer)
- ✓ Boundaries defined (no deletions, no mocking)
- ✓ Ambiguities front-loaded (how to fix unknown issues? → human reviews the diff)
- ✓ Stale memory? (yes → update CLAUDE.md before loop goes live)
- ✓ Damping (retry cap 3, hard escalation)
- ✓ Human judgment (loop opens a PR; human merges)

**Result:** loop runs nightly, fixes tests cleanly, escalates ambiguous cases. Human reviews and merges each PR.

## Three Red Lines (Never Cross)

1. **Keep judgment with the human.** The "done" sign-off, merge authority, deploy trigger must stay with a human. The loop is the worker, not the authority.
2. **Responsibility doesn't transfer.** Don't hand automatic authority over anything you can't afford to fail (wrong PR merge, production deploy, misallocated funds).
3. **Counterintuitive:** the more "self-improving / rewrites-its-own-rules" a loop is, the stricter the human review it needs (to see what it rewrote), not looser. Keep human judgment **before the action** (a hard gate), not after.

---

**Adapted from ECC (https://github.com/affaan-m/ECC, MIT License, Copyright per its LICENSE), skill loop-design-check, v2.2.3; rewritten for Omnigent's autonomous loop patterns.**
