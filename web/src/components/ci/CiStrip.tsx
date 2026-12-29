import { ChevronDownIcon } from "lucide-react";
import { memo, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { isCiStale, useCiNow, useSessionCi } from "@/hooks/useCiStatus";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  CI_CHECK_LABEL,
  CI_OVERALL_LABEL,
  type CiWorkflowRun,
  isCiSettled,
  type SessionCi,
  shortSha,
  sortCiChecks,
} from "@/lib/ciStatus";
import { cn } from "@/lib/utils";
import {
  CiFreshnessNote,
  CiLink,
  CiOverallBadge,
  CiStateIcon,
  ciTiming,
  CiWorkflowList,
} from "./CiChecks";

/** Chips one workflow shows before the rest fold into `+N`. */
const MAX_CHIPS = 6;

/** The session's CI when there is a commit with runs to show, else null. */
export function useCiStrip(conversationId: string | null) {
  const { data, dataUpdatedAt } = useSessionCi(conversationId);
  return data !== undefined && data.commits.length > 0
    ? { ci: data, receivedAt: dataUpdatedAt }
    : null;
}

function WorkflowChips({ run, still }: { run: CiWorkflowRun; still: boolean }) {
  const checks = sortCiChecks(run.checks);
  const folded = checks.length - MAX_CHIPS;
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
      {run.url ? (
        <CiLink href={run.url} label={`Run of ${run.name}`} className="font-medium text-xs">
          {run.name}
        </CiLink>
      ) : (
        <span className="font-medium text-xs">{run.name}</span>
      )}
      {checks.slice(0, MAX_CHIPS).map((check, index) => (
        <span
          key={check.id ?? `${check.name}-${index}`}
          data-testid="ci-strip-job"
          title={`${check.name}: ${CI_CHECK_LABEL[check.state]}`}
          className="inline-flex max-w-52 items-center gap-1 rounded-full border border-border px-2 py-0.5 text-foreground text-xs"
        >
          <CiStateIcon state={check.state} still={still} className="size-3" />
          <span className="truncate">{check.name}</span>
          <span className="shrink-0 text-muted-foreground">{CI_CHECK_LABEL[check.state]}</span>
        </span>
      ))}
      {folded > 0 && <span className="text-muted-foreground text-xs">+{folded}</span>}
    </div>
  );
}

/**
 * The newest commit's CI, pinned above the transcript: it takes its own room, so it stays in
 * view while messages scroll and stream and never covers them or the composer.
 */
export const CiStrip = memo(function CiStrip({
  conversationId,
  ci,
  receivedAt,
  className,
}: {
  conversationId: string;
  ci: SessionCi;
  /** When the browser got *ci*, in epoch milliseconds. */
  receivedAt: number;
  className?: string;
}) {
  const commit = ci.commits[0]!;
  const mobile = useIsMobileViewport();
  const [open, setOpen] = useState(false);
  const detailsId = useId();
  const now = useCiNow(ci, receivedAt, commit.active);
  const settled = isCiSettled(ci);
  const stale = !settled && isCiStale(ci, now);
  const timing = ciTiming(commit, now);
  const label = `CI ${CI_OVERALL_LABEL[commit.state]}`;
  return (
    <section
      aria-label="CI status"
      data-testid="ci-strip"
      data-stale={stale}
      className={cn(
        "mx-auto w-[calc(100%-1.5rem)] max-w-(--chat-column-width) shrink-0 rounded-lg border border-border bg-background px-3 py-2 text-sm",
        className,
      )}
    >
      <span role="status" aria-live="polite" className="sr-only">
        {stale ? `${label}, stale` : label}
      </span>
      <div className="flex min-w-0 items-center gap-2">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-1">
          <span className="inline-flex items-center gap-1.5">
            <span className="text-muted-foreground">CI</span>
            <CiOverallBadge state={commit.state} still={stale} />
          </span>
          {commit.required.total > 0 && (
            <span className="text-muted-foreground text-xs tabular-nums">
              {commit.required.passed}/{commit.required.total} required
            </span>
          )}
          {timing && (
            // A stale answer can't say how long a run has been going.
            <span className="text-muted-foreground text-xs tabular-nums">
              {stale && commit.active ? null : timing}
            </span>
          )}
          <span className="text-muted-foreground text-xs">
            {ci.pr && (
              <CiLink href={ci.pr.url} label={`Pull request ${ci.pr.number}`}>
                #{ci.pr.number}
              </CiLink>
            )}{" "}
            <code>{shortSha(commit.sha)}</code>
          </span>
          {commit.superseded_by && (
            <span className="text-foreground text-xs">
              older commit, no run yet for <code>{shortSha(commit.superseded_by)}</code>
            </span>
          )}
          <CiFreshnessNote freshness={ci} now={now} settled={settled} />
        </div>
        <Button
          type="button"
          variant="ghost"
          size="xs"
          aria-expanded={open}
          aria-controls={detailsId}
          aria-label={open ? "Hide CI details" : "Show CI details"}
          onClick={() => setOpen(!open)}
          className="shrink-0 mobile-touch-target"
        >
          <ChevronDownIcon
            aria-hidden
            className={cn("size-4 transition-transform", open && "rotate-180")}
          />
        </Button>
      </div>
      {!mobile && !open && (
        <div className="mt-1.5 flex max-h-24 min-w-0 flex-col gap-1 overflow-y-auto">
          {commit.runs.map((run) => (
            <WorkflowChips key={run.id} run={run} still={stale} />
          ))}
        </div>
      )}
      <div id={detailsId}>
        {open && (
          <div
            data-testid="ci-strip-details"
            className="mt-2 max-h-[40vh] overflow-y-auto border-border border-t pt-2"
          >
            <CiWorkflowList
              summary={commit}
              now={now}
              still={stale}
              conversationId={conversationId}
              prUrl={ci.pr?.url ?? null}
            />
          </div>
        )}
      </div>
    </section>
  );
});
