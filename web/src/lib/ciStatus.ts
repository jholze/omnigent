// GitHub Actions status as the server evaluates it (`omnigent/server/ci_status.py`),
// and the words, times and matching the CI views share.

export type CiCheckState = "queued" | "running" | "passed" | "failed" | "skipped" | "cancelled";

export type CiOverallState =
  | "failed"
  | "running"
  | "queued"
  | "missing_required"
  | "cancelled"
  | "failed_non_blocking"
  | "passed";

/** One job of a run, or the run itself while its jobs aren't known. Times are epoch seconds. */
export interface CiCheck {
  id: number | null;
  name: string;
  workflow: string;
  state: CiCheckState;
  required: boolean;
  runner: string | null;
  queued_at?: number | null;
  started_at: number | null;
  completed_at: number | null;
  url: string | null;
  failed_step?: string | null;
}

export interface CiWorkflowRun {
  id: number;
  name: string;
  /** The workflow's file and the run's number, e.g. `ci.yml` and 12. */
  file?: string | null;
  number?: number | null;
  url: string | null;
  state: CiOverallState;
  started_at: number | null;
  completed_at: number | null;
  typical_seconds?: number | null;
  checks: CiCheck[];
}

export interface CiSummary {
  state: CiOverallState;
  /** Whether any check still waits or runs. */
  active: boolean;
  counts: Record<CiCheckState, number>;
  required: { passed: number; total: number };
  missing_required: string[];
  failing: string[];
  started_at: number | null;
  completed_at: number | null;
  /** When the running workflows usually finish. */
  expected_at: number | null;
  runs: CiWorkflowRun[];
}

export interface CiCommit extends CiSummary {
  sha: string;
  superseded_by: string | null;
}

export type CiErrorReason =
  | "rate_limited"
  | "auth_required"
  | "not_found"
  | "github_unreachable"
  | "host_offline"
  | "workspace_missing"
  | "unsupported";

export interface CiFreshness {
  /** When GitHub last answered; null before it did. */
  updated_at: number | null;
  server_time: number;
  stale: boolean;
  error: { reason: CiErrorReason | string; retry_at: number | null } | null;
}

export interface SessionCi extends CiFreshness {
  repository: string | null;
  branch: string | null;
  pr: {
    number: number;
    title: string | null;
    url: string;
    state: string;
    /** The commit it was opened with; null when its first runs aren't listed any more. */
    opened_sha?: string | null;
  } | null;
  commits: CiCommit[];
}

export interface CiOverviewEntry extends CiSummary {
  id: string;
  pr: { number: number; title: string | null; url: string } | null;
  title: string | null;
  branch: string | null;
  sha: string | null;
  session_id: string | null;
  session_title: string | null;
  superseded_by: string | null;
  group: "running" | "queued" | "done";
}

export interface CiRepository extends CiFreshness {
  repository: string;
  entries: CiOverviewEntry[];
  pull_requests: { url: string; sha: string | null; state: CiOverallState }[];
  active_runs: number;
  busy_runners: number;
  queued_jobs: number;
  /** Null when the account may not list them. */
  runners: { name: string; online: boolean; busy: boolean }[] | null;
  /** Null unless the runners work on the session's own host. */
  host_load: { hostname: string; cpu_percent: number; memory_percent: number } | null;
}

export interface CiOverview extends CiFreshness {
  /** False until every repository answered once, so an unknown count is never shown as 0. */
  loaded: boolean;
  repositories: CiRepository[];
  active_runs: number;
  busy_runners: number;
  queued_jobs: number;
  offline_runners: number;
}

export interface CiJobLog {
  step?: string | null;
  url?: string | null;
  lines?: string[];
  error?: { reason: string; retry_at: number | null };
}

export const CI_CHECK_LABEL: Record<CiCheckState, string> = {
  queued: "Queued",
  running: "Running",
  passed: "Passed",
  failed: "Failed",
  skipped: "Skipped",
  cancelled: "Cancelled",
};

export const CI_OVERALL_LABEL: Record<CiOverallState, string> = {
  failed: "Red",
  running: "Running",
  queued: "Queued",
  missing_required: "Required check missing",
  cancelled: "Cancelled",
  failed_non_blocking: "Red · non-blocking",
  passed: "Green",
};

/** An answer older than this many seconds is stale. */
export const CI_STALE_SECONDS = 60;

const CLOCK = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Europe/Berlin",
  hour: "2-digit",
  minute: "2-digit",
});

/** `14:32`, in Berlin time whatever the browser's zone is. */
export function formatCiClock(epochSeconds: number): string {
  return CLOCK.format(new Date(epochSeconds * 1000));
}

export function shortSha(sha: string): string {
  return sha.slice(0, 7);
}

/** Why the shown CI isn't current, for people. */
export function ciErrorText(error: NonNullable<CiFreshness["error"]>): string {
  switch (error.reason) {
    case "rate_limited":
      return error.retry_at === null
        ? "GitHub rate limit reached"
        : `GitHub rate limit until ${formatCiClock(error.retry_at)}`;
    case "auth_required":
      return "GitHub not connected: run gh auth login on the host";
    case "not_found":
      return "GitHub does not show this repository's CI to the host's account";
    case "host_offline":
      return "Host offline";
    case "workspace_missing":
      return "The session's workspace is gone";
    case "unsupported":
      return "Update Omnigent on the host to see CI";
    default:
      return "GitHub unreachable";
  }
}

/** Whether nothing about this commit's pull request can change any more. */
export function isCiSettled(ci: SessionCi): boolean {
  return ci.pr !== null && ci.pr.state !== "OPEN" && !ci.commits.some((commit) => commit.active);
}

/** Checks in the order people look for them: failures first, then what still runs. */
export function sortCiChecks(checks: readonly CiCheck[]): CiCheck[] {
  const rank: Record<CiCheckState, number> = {
    failed: 0,
    running: 1,
    queued: 2,
    cancelled: 3,
    passed: 4,
    skipped: 5,
  };
  return [...checks].sort((a, b) => rank[a.state] - rank[b.state]);
}

export function ciChecks(summary: Pick<CiSummary, "runs">): CiCheck[] {
  return summary.runs.flatMap((run) => run.checks);
}

/** What a finished `git push` or `gh pr create` command says it did. */
export interface CiPush {
  /** The pushed commit, abbreviated as git printed it; null for a new branch. */
  sha: string | null;
  branch: string | null;
  prUrl: string | null;
  /** The commit's checks on GitHub, when the output names the repository. */
  checksUrl: string | null;
}

const PUSH_COMMAND_RE = /\bgit\b[^\n;&|]*\spush\b|\bgh\s+pr\s+create\b/;
const PUSHED_RE = /^\s*[+*]?\s*[0-9a-f]{7,40}\.{2,3}([0-9a-f]{7,40})\s+\S+\s+->\s+(\S+)/m;
const NEW_BRANCH_RE = /^\s*\*\s*\[new branch\]\s+\S+\s+->\s+(\S+)/m;
const REMOTE_RE =
  /^To\s+(?:(?:https?|ssh):\/\/)?(?:[^@/\s]*@)?([\w-]+(?:\.[\w-]+)+)[/:](\S+?)(?:\.git)?\s*$/m;
const PULL_REQUEST_RE = /https:\/\/[\w.-]+\/[\w.-]+\/[\w.-]+\/pull\/\d+/;

/** The push a shell command made, or null when it pushed nothing. */
export function ciPushFrom(command: string, output: string | null): CiPush | null {
  if (output === null || !PUSH_COMMAND_RE.test(command)) return null;
  // Some harnesses hand over the output as JSON.
  const text = output.replace(/(?:\\r)?\\n|\\r/g, "\n");
  const pushed = PUSHED_RE.exec(text);
  const created = pushed ? null : NEW_BRANCH_RE.exec(text);
  const prUrl = /\bgh\s+pr\s+create\b/.test(command)
    ? (PULL_REQUEST_RE.exec(text)?.[0] ?? null)
    : null;
  if (!pushed && !created && prUrl === null) return null;
  const sha = pushed?.[1] ?? null;
  const remote = REMOTE_RE.exec(text);
  return {
    sha,
    branch: pushed?.[2] ?? created?.[1] ?? null,
    prUrl,
    checksUrl: sha && remote ? `https://${remote[1]}/${remote[2]}/commit/${sha}/checks` : null,
  };
}

/** Commits a session's CI goes back; with fewer, the oldest is the branch's first. */
const CI_COMMIT_LIMIT = 6;

/** The commit *push* made, when the session's CI still lists it. */
export function ciCommitOfPush(ci: SessionCi, push: CiPush): CiCommit | null {
  const { sha, branch } = push;
  if (sha !== null) return ci.commits.find((commit) => commit.sha.startsWith(sha)) ?? null;
  if (push.prUrl !== null) {
    const opened = ci.pr?.url === push.prUrl ? ci.pr.opened_sha : null;
    const commit = ci.commits.find((shown) => shown.sha === opened);
    if (commit) return commit;
  }
  // git names no commit for a new branch.
  return branch !== null && branch === ci.branch && ci.commits.length < CI_COMMIT_LIMIT
    ? (ci.commits.at(-1) ?? null)
    : null;
}

/** Whether *push* is on the shown branch, newer than anything GitHub started a run for. */
export function isCiPushWaiting(ci: SessionCi, push: CiPush): boolean {
  if (isCiSettled(ci) || push.branch === null || push.branch !== ci.branch) return false;
  // A full list may have dropped the commit instead.
  return ci.commits.length < CI_COMMIT_LIMIT && ciCommitOfPush(ci, push) === null;
}

export interface CiPullRequestState {
  state: CiOverallState;
  updated_at: number | null;
  server_time: number;
}

/** A pull request's overall state in the overview and how fresh it is, or null. */
export function ciStateOfPullRequest(overview: CiOverview, url: string): CiPullRequestState | null {
  for (const { pull_requests, updated_at, server_time } of overview.repositories) {
    const found = pull_requests.find((pr) => pr.url.toLowerCase() === url.toLowerCase());
    if (found) return { state: found.state, updated_at, server_time };
  }
  return null;
}
