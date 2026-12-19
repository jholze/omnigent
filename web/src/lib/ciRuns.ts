// Test runs `omnigent ci run` reports to a session (`ci_run` events), and
// how the session's shell rows refer to them.

export type CiRunStatus =
  "running" | "passed" | "failed" | "error" | "cancelled" | "no_tests" | "stalled";

export interface CiRun {
  runId: string;
  /** Label the agent gave the run, e.g. `"Fork-CI · unit"`. */
  name: string;
  status: CiRunStatus;
  /** 0-100, when the test runner reports progress. */
  percent: number | null;
  passed: number;
  failed: number;
  skipped: number;
  errors: number;
  total: number | null;
  /** Unix seconds. */
  startedAt: number;
  updatedAt: number;
  finishedAt: number | null;
  etaSeconds: number | null;
  exitCode: number | null;
  /** First failing test id, e.g. `"tests/a.py::test_b"`. */
  firstFailure: string | null;
  /** Absolute log path on the session's host. */
  logPath: string | null;
  command: string | null;
}

const STATUSES: ReadonlySet<string> = new Set([
  "running",
  "passed",
  "failed",
  "error",
  "cancelled",
  "no_tests",
  "stalled",
]);

function count(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? Math.floor(value) : 0;
}

function optionalNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function optionalString(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

/** A run from its wire shape (snake_case), or `null` when it is not one. */
export function parseCiRun(wire: unknown): CiRun | null {
  if (!wire || typeof wire !== "object" || Array.isArray(wire)) return null;
  const record = wire as Record<string, unknown>;
  const { run_id: runId, name, status } = record;
  if (typeof runId !== "string" || !runId || typeof name !== "string" || !name) return null;
  if (typeof status !== "string" || !STATUSES.has(status)) return null;
  const startedAt = optionalNumber(record.started_at);
  if (startedAt === null) return null;
  const percent = optionalNumber(record.percent);
  return {
    runId,
    name,
    status: status as CiRunStatus,
    percent: percent === null ? null : Math.min(100, Math.max(0, Math.round(percent))),
    passed: count(record.passed),
    failed: count(record.failed),
    skipped: count(record.skipped),
    errors: count(record.errors),
    total: optionalNumber(record.total),
    startedAt,
    updatedAt: optionalNumber(record.updated_at) ?? startedAt,
    finishedAt: optionalNumber(record.finished_at),
    etaSeconds: optionalNumber(record.eta_seconds),
    exitCode: optionalNumber(record.exit_code),
    firstFailure: optionalString(record.first_failure),
    logPath: optionalString(record.log_path),
    command: optionalString(record.command),
  };
}

export function parseCiRuns(wire: unknown): CiRun[] {
  if (!Array.isArray(wire)) return [];
  return wire.map(parseCiRun).filter((run): run is CiRun => run !== null);
}

export function isCiRunFinal(run: Pick<CiRun, "status">): boolean {
  return run.status !== "running";
}

/** Failed tests plus errors: everything that makes a run red. */
export function ciRunFailures(run: Pick<CiRun, "failed" | "errors">): number {
  return run.failed + run.errors;
}

/** Older reporters trusted a successful shell exit even with failed or missing tests. */
export function ciDisplayStatus(run: CiRun): CiRunStatus {
  if (run.status !== "passed") return run.status;
  if (ciRunFailures(run)) return "failed";
  return run.passed || run.skipped ? "passed" : "no_tests";
}

// `omnigent ci run ... --name <label> ... -- <command>`, with the label
// quoted, unquoted, or joined by `=`.
const CI_RUN_COMMAND_RE = /(?:^|[\s;&|(])omnigent\s+ci\s+run\b(?<options>.*?)(?:\s--(?:\s|$)|$)/s;
const NAME_OPTION_RE =
  /--name(?:=|\s+)(?:"(?<double>(?:[^"\\]|\\.)*)"|'(?<single>[^']*)'|(?<bare>[^\s"']+))/;

/** The run label when *command* runs `omnigent ci run`, else `null`. */
export function ciRunNameFromCommand(command: string): string | null {
  const options = CI_RUN_COMMAND_RE.exec(command)?.groups?.options;
  if (options === undefined) return null;
  const groups = NAME_OPTION_RE.exec(options)?.groups;
  const name = groups?.double?.replace(/\\(.)/g, "$1") ?? groups?.single ?? groups?.bare;
  return name && name.trim() ? name.trim() : null;
}

/** Whether *command* runs in the background (`--detach`). */
export function isDetachedCiCommand(command: string): boolean {
  const options = CI_RUN_COMMAND_RE.exec(command)?.groups?.options;
  return options !== undefined && /(?:^|\s)--detach(?:\s|$)/.test(options);
}

// `omnigent ci run: NOT CONNECTED — session s on http://x (session): HTTP 401 …`, or the
// result line's `· NOT CONNECTED to http://x (HTTP 401, 3 reports lost)`.
const NOT_CONNECTED_RE = /(?:omnigent ci run: NOT CONNECTED — | · NOT CONNECTED (?:to )?)([^\n]+)/;

/** Why `omnigent ci run` could not report to its session, from its output; else `null`. */
export function ciNotConnectedReason(output: string | null): string | null {
  const reason = output ? NOT_CONNECTED_RE.exec(output)?.[1] : undefined;
  return reason ? reason.replace(/\. The run continues.*$/, "").trim() : null;
}

/** The run id printed by `omnigent ci run`. */
export function ciRunIdFromOutput(output: string | null): string | null {
  return output ? (/Started CI run (ci_[A-Za-z0-9_-]+)/.exec(output)?.[1] ?? null) : null;
}

// `CI <name>: failed — 3 failed, 10 passed in 41m12s · first failure x · log /p`
const SUMMARY_RE =
  /^CI (?<name>.+?): (?<status>running|passed|failed|error|cancelled|no_tests|stalled) — (?<counts>.+?) in (?<duration>[\dhms]+)(?<rest>(?: · .*)?)$/m;

function parseDuration(text: string): number {
  let seconds = 0;
  for (const [, value, unit] of text.matchAll(/(\d+)([hms])/g)) {
    seconds += Number(value) * (unit === "h" ? 3600 : unit === "m" ? 60 : 1);
  }
  return seconds;
}

/**
 * A finished run rebuilt from the summary line `omnigent ci run` prints last,
 * so a transcript still shows the result after the server forgot the run.
 */
export function ciRunFromSummary(output: string | null): CiRun | null {
  const groups = output
    ? SUMMARY_RE.exec(output.trim().split("\n").slice(-3).join("\n"))?.groups
    : undefined;
  if (!groups) return null;
  const counts = { passed: 0, failed: 0, skipped: 0, errors: 0 };
  for (const [, value, label] of groups.counts.matchAll(/(\d+) (passed|failed|skipped|errors)/g)) {
    counts[label as keyof typeof counts] = Number(value);
  }
  const extras = new Map<string, string>();
  for (const part of groups.rest.split(" · ").slice(1)) {
    const match = /^(first failure|log|exit code) (.+)$/.exec(part);
    if (match) extras.set(match[1], match[2]);
  }
  const duration = parseDuration(groups.duration);
  return {
    runId: "",
    name: groups.name,
    status: groups.status as CiRunStatus,
    percent: groups.status === "passed" ? 100 : null,
    ...counts,
    total: null,
    startedAt: 0,
    updatedAt: duration,
    finishedAt: duration,
    etaSeconds: null,
    exitCode: extras.has("exit code") ? Number(extras.get("exit code")) : null,
    firstFailure: extras.get("first failure") ?? null,
    logPath: extras.get("log") ?? null,
    command: null,
  };
}

/** `41m12s`, `1h05m`, `8s`. */
export function formatCiDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours > 0) return `${hours}h${String(minutes).padStart(2, "0")}m`;
  if (minutes > 0) return `${minutes}m${String(secs).padStart(2, "0")}s`;
  return `${secs}s`;
}

export const CI_STATUS_LABEL: Record<CiRunStatus, string> = {
  running: "Running",
  passed: "Passed",
  failed: "Failed",
  error: "Error",
  cancelled: "Cancelled",
  no_tests: "No tests reported",
  stalled: "Stalled",
};

/** What the composer chip shows for a session's runs and its PR checks. */
export interface CiChipSummary {
  state: "running" | "passed" | "failed" | "idle";
  /** Progress of the running runs, weighted by their test counts. */
  percent: number | null;
  failures: number;
  failingChecks: number;
  label: string;
}

export interface PullRequestChecks {
  failing: number;
  pending: number;
  optional_failing?: number;
}

export function summarizeCi(
  runs: readonly CiRun[],
  checks: readonly PullRequestChecks[] = [],
): CiChipSummary | null {
  if (runs.length === 0 && checks.length === 0) return null;
  // The latest run of each name speaks for it; older retries do not.
  const latest = new Map<string, CiRun>();
  for (const run of runs) {
    const current = latest.get(run.name);
    if (!current || run.startedAt >= current.startedAt) latest.set(run.name, run);
  }
  const current = [...latest.values()];
  const failures = current.reduce((sum, run) => sum + ciRunFailures(run), 0);
  const failingChecks = checks.reduce(
    (sum, check) => sum + check.failing - (check.optional_failing ?? 0),
    0,
  );
  const stalled = current.some((run) => run.status === "stalled");
  const empty = current.some((run) => ciDisplayStatus(run) === "no_tests");
  const running = current.filter((run) => run.status === "running");
  const pendingChecks = checks.some((check) => check.pending > 0);
  const broken = current.some((run) => run.status === "failed" || run.status === "error");
  const cancelled = current.some((run) => run.status === "cancelled");
  let percent: number | null = null;
  if (running.length > 0) {
    const known = running.filter((run) => run.percent !== null);
    if (known.length > 0) {
      const weight = (run: CiRun) => Math.max(1, run.total ?? 1);
      const totalWeight = known.reduce((sum, run) => sum + weight(run), 0);
      percent = Math.round(
        known.reduce((sum, run) => sum + (run.percent ?? 0) * weight(run), 0) / totalWeight,
      );
    }
  }
  if (percent !== null) percent = Math.min(99, percent);
  const active = running.length > 0 || pendingChecks;
  const issues = [
    failures && `${failures} test${failures === 1 ? "" : "s"} failed`,
    failingChecks && `${failingChecks} check${failingChecks === 1 ? "" : "s"} failing`,
    stalled && "stalled",
    broken && !failures && "failed",
    empty && "no tests reported",
  ].filter(Boolean);
  const state = active
    ? "running"
    : failures || failingChecks || stalled || broken
      ? "failed"
      : empty || cancelled
        ? "idle"
        : "passed";
  if (active) issues.unshift(percent === null ? "running" : `${percent}%`);
  const label = `CI ${issues.join(" · ") || (cancelled ? "cancelled" : "passed")}`;
  return { state, percent, failures, failingChecks, label };
}
