import type { CiCheck, CiCommit, CiOverview, CiOverviewEntry, SessionCi } from "@/lib/ciStatus";

/** Server time every fixture is relative to. */
export const CI_NOW = 1_800_000_000;
export const NEW_SHA = "b".repeat(40);
export const OLD_SHA = "a".repeat(40);
export const PR_URL = "https://github.com/example-org/example-repo/pull/7";

export function ciCheck(fields: Partial<CiCheck> = {}): CiCheck {
  return {
    id: 1,
    name: "Lint",
    workflow: "CI",
    state: "passed",
    required: true,
    runner: "runner-1",
    started_at: CI_NOW - 120,
    completed_at: CI_NOW - 60,
    url: "https://github.com/example-org/example-repo/actions/runs/1/job/1",
    ...fields,
  };
}

export function ciCommit(checks: CiCheck[], fields: Partial<CiCommit> = {}): CiCommit {
  const counts = { queued: 0, running: 0, passed: 0, failed: 0, skipped: 0, cancelled: 0 };
  for (const check of checks) counts[check.state] += 1;
  const state = fields.state ?? "passed";
  return {
    sha: NEW_SHA,
    superseded_by: null,
    state,
    active: counts.running + counts.queued > 0,
    counts,
    required: { passed: counts.passed, total: checks.length },
    missing_required: [],
    failing: [],
    started_at: CI_NOW - 372,
    completed_at: counts.running + counts.queued > 0 ? null : CI_NOW - 60,
    expected_at: null,
    runs: [
      {
        id: 1,
        name: "CI",
        url: "https://github.com/example-org/example-repo/actions/runs/1",
        state,
        started_at: CI_NOW - 372,
        completed_at: null,
        checks,
      },
    ],
    ...fields,
  };
}

export function sessionCi(commits: CiCommit[], fields: Partial<SessionCi> = {}): SessionCi {
  return {
    repository: "example-org/example-repo",
    branch: "feature",
    pr: { number: 7, title: "Add a feature", url: PR_URL, state: "OPEN" },
    commits,
    updated_at: CI_NOW - 2,
    server_time: CI_NOW,
    stale: false,
    error: null,
    ...fields,
  };
}

export function ciOverview(
  entries: CiOverviewEntry[],
  fields: Partial<CiOverview> = {},
): CiOverview {
  return {
    loaded: true,
    updated_at: CI_NOW - 2,
    server_time: CI_NOW,
    stale: false,
    error: null,
    active_runs: 3,
    busy_runners: 2,
    queued_jobs: 2,
    offline_runners: 0,
    repositories: [
      {
        repository: "example-org/example-repo",
        updated_at: CI_NOW - 2,
        server_time: CI_NOW,
        stale: false,
        error: null,
        entries,
        pull_requests: [{ url: PR_URL, sha: NEW_SHA, state: "failed" }],
        active_runs: 3,
        busy_runners: 2,
        queued_jobs: 2,
        runners: [{ name: "runner-1", online: true, busy: true }],
        host_load: null,
      },
    ],
    ...fields,
  };
}
