---
name: canary-watch
description: "Post-deploy monitoring and verification: watch a service after release with automated health checks (HTTP status, console errors, performance, API endpoints, SSE streams, static assets), detect regressions, and trigger rollback decisions. Use after deployments, risky PRs, or dependency upgrades."
---

# Canary Watch: Post-Deploy Verification and Monitoring

A lightweight monitoring skill for post-deploy verification. Watch a deployed URL for regressions, establish health baselines, and escalate when critical thresholds breach. Focus on catching deployment issues before users do.

## When to Use

**Use after:**
- Production or staging deployments
- Merging high-risk PRs (refactors, dependency updates, security patches)
- Upgrading dependencies
- Rolling back a previous deployment (verify the rollback worked)

**Skip if:** deployment has built-in continuous monitoring (e.g., production observability stack), or change is low-risk (docs-only, internal tooling).

## Health Checks

Canary Watch monitors these signals:

### Critical (immediate escalation if failed)

- **HTTP Status** — page returns 2xx (not 4xx/5xx)
- **Console Errors** — no new console errors beyond baseline (parse browser console logs)
- **API Endpoints** — critical endpoints respond within SLA (e.g., `/health`, `/api/status`)
- **Static Assets** — JS, CSS, images, fonts return 2xx/3xx with correct content types
- **SSE Streams** — event-stream endpoints connect and receive initial heartbeat
- **Latency Floor** — LCP (Largest Contentful Paint) stays below 4s

### Warning (flag for review, escalate if pattern repeats)

- **Performance Regression** — LCP increased >500ms from baseline
- **Layout Shift** — Cumulative Layout Shift (CLS) > 0.1
- **Response Time** — API responses > 2x baseline
- **New Console Warnings** — warnings (non-errors) not in baseline
- **Asset Content Type Drift** — expected content types changed
- **Heartbeat Latency** — SSE heartbeat increased > 2x baseline

### Info (log only)

- **New Network Requests** — third-party scripts added
- **Minor Performance Variance** — expected variance within bounds
- **Cache Behavior Changes** — cache headers modified

## Basic Usage

### Quick Check (single pass)
```
/canary-watch https://myapp.com
```

Runs all health checks once, compares against baseline, reports results.

### Sustained Watch (continuous monitoring)
```
/canary-watch https://myapp.com --interval 5m --duration 2h
```

Checks every 5 minutes for 2 hours. Escalates on first critical failure or warning pattern.

### Diff Mode (compare two environments)
```
/canary-watch --compare https://staging.myapp.com https://myapp.com
```

Runs the same checks on both URLs, compares results side-by-side. Useful for pre-deploy staging verification.

## Baselines

A baseline is a snapshot of healthy behavior taken before deployment. Baselines include:

- HTTP status code
- Console error count and content
- Performance metrics (LCP, CLS, response times)
- API endpoint response times and payloads
- Asset counts and content types
- SSE heartbeat latency

**Where baselines come from:**

1. **Pre-deploy reference:** run checks before deployment, store results
2. **Historical data:** use metrics from the last 24 hours of production traffic
3. **Specification:** define SLAs in deployment checklist (e.g., "LCP < 2s")

## Example: Monitoring a Deployment

**Scenario:** You deploy a new API endpoint and UI changes to staging.

**Step 1: Establish baseline**
```bash
/canary-watch https://staging.myapp.com --baseline
```

Records baseline health checks (HTTP 200, 0 console errors, LCP 1.8s, API /users 150ms, etc.).

**Step 2: Deploy to staging**
Push code, deploy, run migrations, etc.

**Step 3: Post-deploy watch**
```bash
/canary-watch https://staging.myapp.com --interval 2m --duration 15m
```

Checks every 2 minutes for 15 minutes. If anything critical breaks, escalates immediately.

**Result:**
```
## Canary Report — staging.myapp.com — 2026-03-23 15:30 UTC

### Status: WARNING ⚠️

| Check | Result | Baseline | Delta | Status |
|-------|--------|----------|-------|--------|
| HTTP | 200 ✓ | 200 | — | OK |
| Console errors | 0 ✓ | 0 | — | OK |
| LCP | 2.1s ✓ | 1.8s | +300ms | ACCEPTABLE |
| CLS | 0.05 ✓ | 0.01 | +0.04 | OK |
| API /users | 180ms ✓ | 150ms | +30ms | OK |
| API /posts | 950ms ✗ | 500ms | +450ms | SLOW |
| Static assets | 42/42 ✓ | 42/42 | — | OK |
| SSE /events | connected ✓ | connected | +20ms | OK |

### Findings
- ⚠️ WARNING: `/posts` endpoint 2x baseline (950ms vs 500ms). Investigate query performance or N+1 issues.
- ✓ Performance variance within acceptable range except for `/posts`.

### Recommendation
If `/posts` is a critical path, investigate before promoting to production.
```

## Escalation and Rollback Decisions

**Automatic escalation triggers:**

| Signal | Action |
|--------|--------|
| HTTP != 200 | Immediate critical alert; consider rollback |
| >5 new console errors | Critical alert; check error messages for root cause |
| LCP > 4s | Critical alert; possible deployment regression |
| API endpoint 5xx | Critical alert; service down |
| Static asset 4xx | Critical alert; asset missing or moved |
| SSE cannot connect | Critical alert; event stream broken |

**When to rollback:**
- Any critical threshold breached
- Performance regression >3x baseline
- Availability drop (5xx errors, failed connections)
- Data integrity issues detected (mismatched API responses)

**How to escalate in Omnigent:**

Send a checkpoint to the agent running the canary watch:

```json
{
  "status": "escalation_required",
  "trigger": "LCP regression to 5.2s (baseline 1.8s)",
  "recommendation": "investigate deployment or rollback",
  "baseline": {...},
  "current": {...},
  "run_url": "https://myapp.com/deploy/run-123"
}
```

The agent can then:
1. Notify the on-call team
2. Trigger a rollback job (if configured)
3. Wait for human approval before proceeding

## Implementation in Omnigent

**Use `sys_timer_set` for sustained watches:**

```python
# Start a 2-hour watch with 5-minute intervals
timer_id = sys_timer_set(
    delay_seconds=300,  # 5 minutes
    max_repetitions=24,  # 24 × 5 min = 2 hours
    callback="run_canary_check",
    context={"url": "https://myapp.com", "baseline": baseline_data}
)
```

Each timer tick runs a check, compares against baseline, logs results.

**Store baselines persistently:**

```python
# Before deployment, capture and store baseline
baseline = {
    "timestamp": now(),
    "url": "https://myapp.com",
    "http_status": 200,
    "console_errors": [],
    "lcp_ms": 1800,
    "api_health": {"POST /users": 150, "GET /posts": 500},
    "assets": {"css": 12, "js": 8, "images": 42}
}
save_baseline("myapp-prod", baseline)
```

**Alert on breach:**

```python
def check_canary(url, baseline):
    current = run_health_checks(url)
    
    for check, baseline_value in baseline.items():
        current_value = current[check]
        
        if is_critical_breach(check, baseline_value, current_value):
            escalate(f"CRITICAL: {check} failed — {current_value}")
            return "escalated"
    
    return "healthy"
```

## Metrics to Track

- **Deployment-to-escalation time**: how quickly issues surface
- **False positive rate**: warnings that don't indicate real problems
- **Recovery time**: time from escalation to resolution
- **Coverage**: which services/endpoints have baselines, which don't

## Integration with Omnigent Workflows

Pair Canary Watch with:
- **Deployment workflows**: run canary after `git push` to prod
- **Rollback procedures**: use canary as a gate (if critical breach, trigger rollback)
- **Incident response**: alert on-call; include canary report in incident ticket
- **Post-incident reviews**: canary baselines help triage "did the rollback work?"

## Limitations

- Canary Watch detects regressions from deployment; it doesn't prevent bad code from deploying
- It's a smoke test, not comprehensive QA
- Performance baselines can drift; refresh quarterly or after known changes
- Cannot detect business-logic bugs (wrong calculations, data corruption)

Pair with code review, automated testing, and feature flags for a complete deployment strategy.

---

**Adapted from ECC (https://github.com/affaan-m/ECC, MIT License, Copyright per its LICENSE), skill canary-watch, v2.2.3; rewritten for Omnigent's deployment monitoring and rollback patterns.**
