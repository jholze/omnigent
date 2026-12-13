import type { CiRun } from "@/lib/ciRuns";

/** A running unit-test run; override what a test cares about. */
export function ciRun(overrides: Partial<CiRun> = {}): CiRun {
  return {
    runId: "ci_1",
    name: "unit",
    status: "running",
    percent: 42,
    passed: 120,
    failed: 0,
    skipped: 3,
    errors: 0,
    total: 300,
    startedAt: 1000,
    updatedAt: 1060,
    finishedAt: null,
    etaSeconds: 80,
    exitCode: null,
    firstFailure: null,
    logPath: "/tmp/omnigent-ci/ci_1.log",
    command: null,
    ...overrides,
  };
}
