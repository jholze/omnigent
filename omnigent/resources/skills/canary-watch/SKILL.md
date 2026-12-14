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

- **HTTP Availability** — endpoint returns 2xx status (not 4xx/5xx)
- **API Endpoints** — critical endpoints respond within [SLA threshold: 500ms, 1s, 2s?]
- **Error Rate** — runner logs contain <[threshold: 1%, 5%, 10%?]> error entries
- **Static Assets** — JS, CSS, images return 2xx/3xx with correct content types
- **SSE Streams** — event-stream endpoints connect and receive initial message
- **Session Health** — Omnigent session creation + sanity check round-trip completes in [threshold: 2s, 5s?]
- **Custom Metric** — your application's key performance indicator stays within bounds

## Baseline: Reference Point for Regression Detection

Capture a baseline before each deployment:

```bash
/canary-watch https://myapp.com --capture-baseline
```

Baseline stores:
- HTTP status code
- Response time (median, p95)
- Error counts from application logs
- Asset inventory and content types
- Session creation latency (if running Omnigent)
- Any custom metrics you define

## Watch Modes

### Quick Check (single pass)
```
/canary-watch https://myapp.com
```
Runs all checks once, compares against latest baseline, reports results.

### Sustained Watch (continuous monitoring)
```
/canary-watch https://myapp.com --interval [5m|10m|30m] --duration [1h|2h|4h]
```
Checks every N minutes for M hours. Escalates on first critical failure.

### Pre-Deploy Validation (staging vs prod)
```
/canary-watch --compare https://staging.myapp.com https://myapp.com
```
Runs the same checks on both URLs, compares results side-by-side.

## Critical vs Warning Thresholds

Configure severity based on your deployment risk:

**CRITICAL (immediate escalation):**
- HTTP status != 2xx
- API endpoint latency > [2x baseline threshold]
- Error rate spike > [2x baseline or threshold]
- Asset 4xx/5xx response
- SSE cannot connect or timeout
- Session creation fails

**WARNING (flag for review; escalate if pattern repeats):**
- Latency increased [1.5x baseline]
- Error rate > [1.5x baseline]
- New error messages in logs
- Asset content type changed unexpectedly
- Session latency trend upward

**INFO (log only):**
- Minor variance within baseline bounds
- New network requests detected

## Example: Verifying a UI Deployment

**Step 1: Pre-deploy baseline**
```bash
/canary-watch https://staging.myapp.com --capture-baseline
# Records:
# - HTTP 200
# - Homepage load: 1200ms
# - Zero errors in logs for 5 minutes
# - 42 static assets all 200/304
# - Session create + test: 1500ms
```

**Step 2: Deploy to staging, run watch**
```bash
/canary-watch https://staging.myapp.com --interval 2m --duration 15m
```

**Result:**
```
## Canary Report — staging.myapp.com

Status: HEALTHY ✓

| Check | Baseline | Current | Status |
|-------|----------|---------|--------|
| HTTP | 200 | 200 | ✓ |
| Homepage load | 1200ms | 1250ms | ✓ (within bounds) |
| Error count (5m) | 0 | 0 | ✓ |
| Static assets | 42/42 ✓ | 42/42 ✓ | ✓ |
| Session create | 1500ms | 1800ms | ⚠ (+300ms) |

No critical breaches. Ready to promote to production.
```

**Step 3: If there's a problem:**
```
Status: CRITICAL ⚠

| Check | Issue |
|-------|-------|
| Homepage load | 4500ms (3.75x baseline) |
| Error count | 42 errors in 2 min (new threshold breach) |
| Static assets | 1/42 CSS failed (500 error) |

Findings:
- CSS asset returns 500: missing build step or deployment issue
- Homepage slowdown correlates with CSS failure
- Error logs: "Cannot load stylesheet"

Recommendation: Rollback and investigate build/deployment process.
```

## Integration with Omnigent

**Using Omnigent's timer system for sustained watch:**

```python
# Start a 2-hour watch with 5-minute intervals
timer_id = sys_timer_set(
    delay_seconds=300,  # 5 minutes
    max_repetitions=24,  # 24 × 5 min = 2 hours
    callback="run_canary_check",
    context={"url": "https://myapp.com", "baseline": baseline_data}
)

# Each timer tick runs: check service, compare to baseline, log findings
# On critical breach: escalate with checkpoint
```

**Store baselines durably for reuse:**

```python
baseline = {
    "timestamp": now(),
    "url": "https://myapp.com",
    "http_status": 200,
    "response_time_ms": 1200,
    "error_count_5m": 0,
    "assets_200_304": 42,
    "session_create_ms": 1500
}
save_baseline("myapp-prod-" + date.today(), baseline)
```

## Escalation and Rollback Decisions

**Automatic escalation triggers:**

| Signal | Action |
|--------|--------|
| HTTP != 2xx | Immediate critical alert; consider rollback |
| New errors in logs | Critical alert; check error messages for root cause |
| Response time 2x+ baseline | Critical alert; possible regression or resource exhaustion |
| API endpoint fails | Critical alert; service degradation |
| Static asset 4xx | Critical alert; asset missing or moved |
| Session health fails | Critical alert; Omnigent infrastructure issue |

**Decision framework for rollback:**

- **Any critical threshold breached** → escalate immediately
- **Multiple warnings in one check cycle** → investigate before next cycle
- **Trends:** if warning threshold crossed in 2+ consecutive checks → escalate
- **Data integrity:** if error signature suggests data corruption → rollback immediately

## Limitations

- Canary Watch detects regressions from deployment; it doesn't prevent bad code from deploying
- It's a smoke test, not comprehensive QA
- Baselines can drift; refresh quarterly or after known changes
- Cannot detect business-logic bugs (wrong calculations, data corruption)

Pair with code review, automated testing, and feature flags for a complete deployment strategy.

---

**Adapted from ECC (https://github.com/affaan-m/ECC, MIT License, Copyright per its LICENSE), skill canary-watch, v2.2.3; rewritten with Omnigent-specific monitoring patterns and configurable thresholds.**
