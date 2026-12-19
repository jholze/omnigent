import { GitPullRequestIcon } from "lucide-react";
import { memo, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { type CiChipSummary, type PullRequestChecks, summarizeCi } from "@/lib/ciRuns";
import { cn } from "@/lib/utils";
import { useConversationCiRuns } from "@/store/ciRunsStore";
import { useChatStore } from "@/store/chatStore";
import { CiRing, type CiTone } from "./CiMotion";
import { CiRunCard } from "./CiRunCard";

/** The slice of a composer pull request the chip reads. */
export interface CiChipPullRequest {
  number: number;
  repository: string;
  head_sha?: string | null;
  checks?: PullRequestChecks;
}

const NO_PULL_REQUESTS: readonly CiChipPullRequest[] = [];

const CHIP_TONE: Record<CiChipSummary["state"], CiTone> = {
  running: "info",
  passed: "success",
  failed: "destructive",
  idle: "neutral",
};

const CHIP_TINT: Record<CiChipSummary["state"], string> = {
  running: "text-foreground",
  passed: "text-success",
  failed: "text-destructive bg-destructive/8 hover:bg-destructive/12",
  idle: "text-muted-foreground",
};

function PullRequestChecksRow({ pr }: { pr: CiChipPullRequest }) {
  const checks = pr.checks;
  if (!checks) return null;
  const optional = checks.optional_failing ?? 0;
  const failing = checks.failing - optional;
  const state = failing > 0 ? "failed" : checks.pending > 0 ? "running" : "passed";
  const detail = [
    failing > 0 ? `${failing} failing` : null,
    optional > 0 ? `${optional} non-blocking failed` : null,
    checks.pending > 0 ? `${checks.pending} pending` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <li
      data-testid="ci-pr-checks"
      className="flex min-w-0 flex-wrap items-center gap-2 py-1.5 text-sm"
    >
      <GitPullRequestIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
      <span className="min-w-20 flex-1 truncate">
        {pr.repository} #{pr.number}
      </span>
      {pr.head_sha && <code className="text-xs">{pr.head_sha.slice(0, 7)}</code>}
      <span className={cn("flex shrink-0 items-center gap-1.5 text-xs", CHIP_TINT[state])}>
        <CiRing
          value={state === "running" ? null : 100}
          tone={CHIP_TONE[state]}
          spinning={state === "running"}
        />
        {detail || "All checks passed"}
      </span>
    </li>
  );
}

/**
 * Composer status for the session's test runs and its PR checks:
 * `CI 42%`, green when everything passed, red on any failure.
 * Opens a popover with every run. Renders nothing when there is nothing to show.
 */
export const CiStatusChip = memo(function CiStatusChip({
  pullRequests = NO_PULL_REQUESTS,
  compact = false,
  className,
}: {
  pullRequests?: readonly CiChipPullRequest[];
  /** Phone header: the dial and failure count only. */
  compact?: boolean;
  className?: string;
}) {
  const conversationId = useChatStore((state) => state.conversationId);
  const runs = useConversationCiRuns(conversationId);
  const [open, setOpen] = useState(false);
  const checkedPullRequests = useMemo(
    () => pullRequests.filter((pr) => pr.checks !== undefined),
    [pullRequests],
  );
  const summary = useMemo(
    () =>
      summarizeCi(
        runs,
        checkedPullRequests.map((pr) => pr.checks as PullRequestChecks),
      ),
    [runs, checkedPullRequests],
  );
  // PR checks alone stay on the PR chip; the CI chip appears once a run exists.
  if (summary === null || runs.length === 0) return null;
  const newestFirst = [...runs].reverse();
  // Red as soon as anything failed, even while runs continue.
  const hasFailures = summary.failures > 0 || summary.failingChecks > 0;
  const tone = hasFailures ? "destructive" : CHIP_TONE[summary.state];

  return (
    <>
      <span role="status" className="sr-only">
        {summary.state === "running" ? "" : summary.label}
      </span>
      <Popover modal={false} open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="xs"
            data-testid={compact ? "ci-status-chip-compact" : "ci-status-chip"}
            data-state-ci={summary.state}
            aria-label={`${summary.label}. Show test runs`}
            className={cn(
              "shrink-0 gap-1.5 px-1.5 font-normal tabular-nums md:px-2",
              CHIP_TINT[hasFailures ? "failed" : summary.state],
              className,
            )}
          >
            <CiRing
              value={summary.state === "running" ? summary.percent : 100}
              tone={tone}
              spinning={summary.state === "running"}
            />
            {compact ? (
              hasFailures && (
                <span className="font-medium">
                  {[
                    summary.failures || null,
                    summary.failingChecks ? `${summary.failingChecks} GH` : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
              )
            ) : (
              <span key={summary.state} className="ci-roll-in whitespace-nowrap">
                {summary.label}
              </span>
            )}
          </Button>
        </PopoverTrigger>
        <PopoverContent
          side="top"
          align={compact ? "end" : "start"}
          collisionPadding={8}
          aria-label="Test runs"
          data-testid="ci-status-popover"
          className="max-h-[min(28rem,var(--radix-popover-content-available-height))] w-[min(26rem,calc(100vw-1rem))] overflow-y-auto p-0"
        >
          <div className="flex items-center justify-between border-border/60 border-b px-3 py-2">
            <span className="font-medium text-sm">Test runs</span>
            <span className="text-muted-foreground text-xs">{summary.label}</span>
          </div>
          <ul className="flex flex-col divide-y divide-border/60">
            {newestFirst.map((run) => (
              <li key={run.runId} className="px-3 py-2.5">
                <CiRunCard run={run} compact />
              </li>
            ))}
          </ul>
          {checkedPullRequests.length > 0 && (
            <div className="border-border/60 border-t px-3 py-2">
              <div className="pb-1 font-medium text-muted-foreground text-xs">GitHub checks</div>
              <ul className="flex flex-col">
                {checkedPullRequests.map((pr) => (
                  <PullRequestChecksRow key={`${pr.repository}#${pr.number}`} pr={pr} />
                ))}
              </ul>
            </div>
          )}
        </PopoverContent>
      </Popover>
    </>
  );
});
