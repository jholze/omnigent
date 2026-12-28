import { FileTextIcon, UnplugIcon, XIcon } from "lucide-react";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { resolveChatFilePath } from "@/hooks/useWorkspaceChangedFiles";
import {
  CI_STATUS_LABEL,
  type CiRun,
  type CiRunStatus,
  ciDisplayStatus,
  ciRunFailures,
  formatCiDuration,
} from "@/lib/ciRuns";
import { cn } from "@/lib/utils";
import { useFileViewer, useWorkspacePaths } from "@/shell/FileViewerContext";
import { CiCount, CiProgressBar, CiStatusTag, type CiTagKind, type CiTone } from "./CiMotion";

/** Tone of a run: red as soon as anything failed, even while it still runs. */
export function ciRunTone(run: Pick<CiRun, "status" | "failed" | "errors">): CiTone {
  if (ciRunFailures(run) || run.status === "stalled") return "destructive";
  if (run.status === "no_tests") return "neutral";
  if (run.status === "passed") return "success";
  if (run.status === "failed" || run.status === "error") return "destructive";
  if (run.status === "cancelled") return "neutral";
  return "info";
}

const TAG_KIND: Record<CiRunStatus, CiTagKind> = {
  running: "busy",
  passed: "done",
  failed: "failed",
  error: "failed",
  cancelled: "idle",
  no_tests: "idle",
  stalled: "failed",
};

/** Unix seconds, ticking every second while *live*. */
function useNowSeconds(live: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!live) return;
    setNow(Date.now() / 1000);
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [live]);
  return now;
}

function OpenLogButton({ path }: { path: string }) {
  const openFile = useFileViewer();
  const { root, home } = useWorkspacePaths();
  const resolved = resolveChatFilePath(path, root, home)?.path ?? path;
  if (!openFile) return null;
  return (
    <Button
      type="button"
      variant="ghost"
      size="xs"
      data-testid="ci-open-log"
      onClick={(event) => {
        event.stopPropagation();
        openFile(resolved);
      }}
      className="h-7 shrink-0 gap-1 px-2 text-destructive hover:bg-destructive/10 hover:text-destructive mobile-touch-target"
    >
      <FileTextIcon className="size-3.5" aria-hidden />
      Open log
    </Button>
  );
}

/**
 * One test run: status, progress, live counts, timing, and the first failure
 * with a way into the log.
 */
export function CiRunCard({
  run: reported,
  compact = false,
  notConnected = null,
  className,
}: {
  run: CiRun;
  /** Popover rows: no card chrome. */
  compact?: boolean;
  /** Why the run's reports do not reach the session, when they do not. */
  notConnected?: string | null;
  className?: string;
}) {
  const run = {
    ...reported,
    status: ciDisplayStatus(reported),
    percent:
      reported.status === "running" && reported.percent !== null
        ? Math.min(99, reported.percent)
        : reported.percent,
  };
  // A run nobody reports on is not "running" here: it would spin forever.
  const unreported = notConnected !== null && run.status === "running";
  const running = run.status === "running" && !unreported;
  const now = useNowSeconds(running);
  const tone = ciRunTone(run);
  const end = run.finishedAt ?? (running ? Math.max(now, run.updatedAt) : run.updatedAt);
  const elapsed = run.startedAt > 0 ? end - run.startedAt : end;
  // Count the estimate down between reports.
  const eta =
    running && run.etaSeconds !== null
      ? Math.max(0, run.etaSeconds - Math.max(0, now - run.updatedAt))
      : null;
  const failures = ciRunFailures(run);
  const tagLabel = unreported
    ? "Not connected"
    : running && run.percent !== null
      ? `${run.percent}%`
      : CI_STATUS_LABEL[run.status];
  const timing = [
    formatCiDuration(elapsed),
    eta !== null && eta > 0 ? `~${formatCiDuration(eta)} left` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const progressLabel = `${run.name}: ${CI_STATUS_LABEL[run.status].toLowerCase()}${
    run.percent !== null ? `, ${run.percent}%` : ""
  }, ${failures} failed`;

  return (
    <div
      data-testid="ci-run-card"
      data-status={run.status}
      data-connected={notConnected === null ? "true" : "false"}
      className={cn(
        "not-prose flex min-w-0 flex-col gap-2 text-sm",
        !compact && "rounded-lg border border-border/70 bg-card p-3 shadow-xs",
        !compact && tone === "destructive" && "border-destructive/40",
        className,
      )}
    >
      <div className="flex min-w-0 items-center gap-2">
        <CiStatusTag
          label={tagLabel}
          tone={unreported ? "warning" : tone}
          kind={unreported ? "idle" : TAG_KIND[run.status]}
        />
        <span
          className="min-w-0 flex-1 truncate font-medium text-foreground"
          title={run.command ?? run.name}
        >
          {run.name}
        </span>
        <span className="shrink-0 text-muted-foreground text-xs tabular-nums">{timing}</span>
      </div>
      {!unreported && run.status !== "no_tests" && (
        <CiProgressBar
          value={run.status === "passed" ? 100 : running ? run.percent : (run.percent ?? 100)}
          tone={tone}
          label={progressLabel}
        />
      )}
      <div className="-mx-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
        <CiCount value={run.passed} label="passed" tone="success" />
        <CiCount
          value={run.failed}
          label="failed"
          tone={run.failed > 0 ? "destructive" : "neutral"}
        />
        {run.errors > 0 && <CiCount value={run.errors} label="errors" tone="destructive" />}
        <CiCount value={run.skipped} label="skipped" tone="neutral" />
        {run.total !== null && (
          <span className="ml-auto text-muted-foreground tabular-nums">
            of {run.total.toLocaleString()}
          </span>
        )}
      </div>
      {(run.firstFailure !== null || (failures > 0 && run.logPath !== null)) && (
        <div
          data-testid="ci-first-failure"
          className="ci-row-in flex min-w-0 items-center gap-2 rounded-md border border-destructive/30 bg-destructive/8 py-1 pr-1 pl-2 text-destructive"
        >
          <XIcon className="size-3.5 shrink-0" aria-hidden />
          <span
            className="line-clamp-2 min-w-0 flex-1 font-mono text-xs [overflow-wrap:anywhere]"
            title={run.firstFailure ?? undefined}
          >
            {run.firstFailure ?? `${failures} failed — see the log`}
          </span>
          {run.logPath !== null && <OpenLogButton path={run.logPath} />}
        </div>
      )}
      {notConnected !== null && (
        <div
          data-testid="ci-not-connected"
          className="flex min-w-0 items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-2 py-1.5 text-foreground text-xs"
        >
          <UnplugIcon className="mt-0.5 size-3.5 shrink-0 text-warning" aria-hidden />
          <span className="min-w-0 [overflow-wrap:anywhere]">
            <span className="font-medium">Not connected.</span> This session does not receive the
            run&apos;s progress: {notConnected}
          </span>
        </div>
      )}
      <span className="sr-only" role="status" aria-live="polite">
        {running ? "" : `${run.name} ${CI_STATUS_LABEL[run.status].toLowerCase()}`}
      </span>
    </div>
  );
}
