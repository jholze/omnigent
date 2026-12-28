---
name: canary-watch
description: "Post-deploy monitoring and verification: watch a service after release with automated health checks (HTTP status, console errors, performance, API endpoints, SSE streams, static assets), detect regressions, and trigger rollback decisions. Use after deployments, risky PRs, or dependency upgrades."
---

# Canary Watch: Deployment Verification and Monitoring

A verification protocol for watching a deployed service after release. Establish baselines, run automated health checks, and escalate when thresholds breach.

## When to Use

**Use after:**
- Production or staging deployments
- Merging high-risk PRs (refactors, dependency updates, security patches)
- Upgrading dependencies
- Rolling back a previous deployment (verify the rollback worked)

**Skip if:** deployment has built-in continuous monitoring, or change is low-risk (docs-only, internal tooling).

## Health Checks You Define

Canary Watch monitors signals you care about. Configure thresholds based on your service's SLAs.

**Example checks (customize for your service):**

- **HTTP Availability** — `GET /health` returns 2xx within [SLA threshold: 500ms, 1s, 2s?]
- **API Endpoints** — critical routes answer within [SLA threshold: 500ms, 1s, 2s?]
- **Error Rate** — runner logs contain <[threshold: 1%, 5%, 10%?]> error entries per minute
- **Static Assets** — JS, CSS, images return 2xx/3xx with correct content types
- **SSE Streams** — `GET /v1/sessions/{session_id}/stream` opens for a readable canary session and delivers an event when the session is active
- **Session Health** — Omnigent session-create + sanity round-trip finishes in [threshold: 2s, 5s?]
- **Custom Metric** — your application's key performance indicator stays within bounds

## Baseline: Reference Point for Regression Detection

Capture a baseline before each deployment. For a local Omnigent server:

```bash
/canary-watch http://localhost:6767 --capture-baseline
```

For a staging environment:

```bash
/canary-watch http://staging.internal:8080 --capture-baseline
```

Baseline stores:
- HTTP status code at `/health`
- Response time (median, p95)
- Error counts from application logs
- Asset inventory and content types
- Session creation latency (if running Omnigent)
- Any custom metrics you define

## Watch Modes

### Quick Check (single pass)
```
/canary-watch http://localhost:6767
```
Runs all checks once, compares against latest baseline, reports results.

### Sustained Watch (continuous monitoring)
```
/canary-watch http://localhost:6767 --interval 5m --duration 1h
```
Repeats checks on a configured schedule. Escalates on first critical failure.

### Side-by-Side Diff (two environments)
```
/canary-watch --diff http://staging.internal:8080 http://prod.internal:8080
```
Runs identical checks on both endpoints, shows them side-by-side.

## Critical vs Warning Thresholds

Configure severity based on your deployment risk:

**CRITICAL (immediate escalation):**
- HTTP status at `/health` is not 2xx
- API endpoint latency exceeds [2× baseline]
- Error rate spikes above [configured ceiling]
- Any static asset returns 4xx or 5xx
- SSE handshake fails or times out
- Session creation fails

**WARNING (flag for review; escalate if pattern repeats):**
- Latency increased by [1.5× baseline]
- Error rate is higher than [1.5× baseline]
- New error messages appear in logs not seen before the deploy
- Asset content-type header changed
- Session latency trending upward over multiple checks

**INFO (log only):**
- Minor variance within baseline bounds
- New network requests detected

## Example: Verifying an Omnigent Server Deployment

**Step 1: Pre-deploy baseline**
```bash
/canary-watch http://localhost:6767 --capture-baseline
# Records:
# - GET /health → HTTP 200, 180ms
# - GET /v1/sessions → HTTP 200, 240ms
# - Zero errors in logs for 5 minutes
# - 38 static assets, all 200/304
# - sys_session_create + sys_session_message round-trip: 1200ms
```

**Step 2: Deploy, then run a sustained watch**
```bash
/canary-watch http://localhost:6767 --interval 2m --duration 15m
```

**Healthy result:**
```
## Canary Report — localhost:6767

Status: HEALTHY ✓

| Check                     | Baseline | Current  | Status         |
|---------------------------|----------|----------|----------------|
| GET /health               | 200      | 200      | ✓              |
| Health response time      | 180ms    | 195ms    | ✓ (within bounds) |
| Error count (5m)          | 0        | 0        | ✓              |
| Static assets             | 38/38    | 38/38    | ✓              |
| Session round-trip        | 1200ms   | 1350ms   | ✓              |

No critical threshold breached. Safe to promote.
```

**Problem result:**
```
Status: CRITICAL ⚠

| Check              | Issue                                         |
|--------------------|-----------------------------------------------|
| Health response    | 4800ms (26× baseline)                         |
| Error count (2m)   | 37 errors (threshold breach)                  |
| Static asset       | 1 CSS file → 500 (asset likely missing)       |

Findings:
- CSS asset returns 500: possible build step omitted
- Health slowdown correlates with CSS error
- Logs: "Cannot read stylesheet module"

Recommendation: Roll back and inspect the build pipeline.
```

## Integration with Omnigent

For a two-hour watch at five-minute intervals, record the target, baseline,
and end time. Run the initial check, then call `sys_timer_set` with these arguments:

```json
{
  "seconds": 300,
  "note": "Run the next canary check against the recorded baseline."
}
```

On each timer notification, run the check and record the result. Schedule the
next one-shot timer only while the watch is within its end time and no critical
check has failed. Use `sys_timer_cancel` with the returned `timer_id` if the
watch ends while a timer is pending.

For reuse across sessions, save the baseline as a workspace artifact. If a
published Space already has a collection for baselines, call `sys_space_records`
with `op: create`, the `space_id`, the `collection` name, and the baseline as
`value` matching that collection's schema.

## Escalation and Rollback Decisions

**Automatic escalation triggers:**

| Signal | Action |
|--------|--------|
| `/health` not 2xx | Immediate critical alert; consider rollback |
| New error class in logs | Critical alert; inspect error message for root cause |
| Response time 2× baseline | Critical alert; possible regression or resource exhaustion |
| API endpoint fails | Critical alert; service degradation |
| Asset 4xx | Critical alert; asset missing or path changed |
| Session health fails | Critical alert; Omnigent backend issue |

**Decision framework for rollback:**

- **Any critical threshold breached** → escalate immediately
- **Multiple warnings in one check cycle** → investigate before the next cycle
- **Trends:** warning threshold crossed in 2 or more consecutive checks → escalate
- **Data integrity:** if error pattern points to data corruption → rollback immediately

## Limitations

- Canary Watch detects regressions caused by the deployment; it doesn't prevent bad code from deploying
- It's a smoke test, not comprehensive QA
- Baselines drift over time; refresh after major changes or at least quarterly
- Cannot detect business-logic bugs (wrong calculations, data corruption)

Pair with code review, automated testing, and feature flags for a complete deployment strategy.

---

Adapted from ECC (https://github.com/affaan-m/ECC, MIT License, Copyright per its LICENSE), skill canary-watch, v2.2.3; rewritten with Omnigent-specific monitoring patterns and configurable thresholds.
