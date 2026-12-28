import {
  BanIcon,
  CheckIcon,
  ChevronRightIcon,
  CircleAlertIcon,
  ClockAlertIcon,
  ClockIcon,
  ExternalLinkIcon,
  LoaderCircleIcon,
  type LucideIcon,
  MinusIcon,
  TriangleAlertIcon,
  XIcon,
} from "lucide-react";
import { useId, useState } from "react";
import { isCiStale, useCiJobLog } from "@/hooks/useCiStatus";
import { formatCiDuration } from "@/lib/ciRuns";
import {
  CI_CHECK_LABEL,
  CI_OVERALL_LABEL,
  type CiCheck,
  type CiCheckState,
  type CiFreshness,
  type CiOverallState,
  type CiSummary,
  ciErrorText,
  formatCiClock,
  sortCiChecks,
} from "@/lib/ciStatus";
import { cn } from "@/lib/utils";

interface Look {
  icon: LucideIcon;
  /** Colors the icon only: the text beside it keeps a readable contrast. */
  tint: string;
}

const LOOK: Record<CiCheckState | CiOverallState, Look> = {
  queued: { icon: ClockIcon, tint: "text-muted-foreground" },
  running: { icon: LoaderCircleIcon, tint: "text-info-mark" },
  passed: { icon: CheckIcon, tint: "text-success" },
  failed: { icon: XIcon, tint: "text-destructive" },
  skipped: { icon: MinusIcon, tint: "text-muted-foreground" },
  cancelled: { icon: BanIcon, tint: "text-muted-foreground" },
  missing_required: { icon: CircleAlertIcon, tint: "text-warning-strong" },
  failed_non_blocking: { icon: TriangleAlertIcon, tint: "text-warning-strong" },
};

export function CiStateIcon({
  state,
  still = false,
  className,
}: {
  state: CiCheckState | CiOverallState;
  /** Stops the spinner, for an answer too old to say it still runs. */
  still?: boolean;
  className?: string;
}) {
  const { icon: Icon, tint } = LOOK[state];
  return (
    <Icon
      aria-hidden
      className={cn(
        "size-3.5 shrink-0",
        tint,
        state === "running" && !still && "motion-safe:animate-spin",
        className,
      )}
    />
  );
}

/** A commit's overall state as icon and text. */
export function CiOverallBadge({
  state,
  still,
  className,
}: {
  state: CiOverallState;
  still?: boolean;
  className?: string;
}) {
  return (
    <span
      data-testid="ci-overall"
      data-state-ci={state}
      className={cn(
        "inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap font-medium text-foreground",
        className,
      )}
    >
      <CiStateIcon state={state} still={still} />
      {CI_OVERALL_LABEL[state]}
    </span>
  );
}

/** `6m12s / ~41m00s` while it runs, the total once it is done. */
export function ciTiming(
  summary: Pick<CiSummary, "active" | "started_at" | "completed_at" | "expected_at">,
  now: number,
): string | null {
  if (summary.started_at === null) return null;
  if (!summary.active) {
    return summary.completed_at === null
      ? null
      : formatCiDuration(summary.completed_at - summary.started_at);
  }
  const elapsed = formatCiDuration(now - summary.started_at);
  return summary.expected_at === null
    ? elapsed
    : `${elapsed} / ~${formatCiDuration(summary.expected_at - summary.started_at)}`;
}

export function CiLink({
  href,
  label,
  children,
  className,
}: {
  href: string;
  label: string;
  children?: React.ReactNode;
  className?: string;
}) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noreferrer"
      aria-label={`${label} (opens in a new tab)`}
      className={cn(
        "inline-flex shrink-0 items-center gap-1 rounded text-foreground underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-ring",
        className,
      )}
    >
      {children}
      <ExternalLinkIcon aria-hidden className="size-3 text-muted-foreground" />
    </a>
  );
}

/** How current the answer is, with the reason when a read failed. */
export function CiFreshnessNote({
  freshness,
  now,
  settled = false,
}: {
  freshness: CiFreshness;
  now: number;
  /** Nothing can change any more, so its age doesn't matter. */
  settled?: boolean;
}) {
  const stale = !settled && isCiStale(freshness, now);
  const { error, updated_at: updatedAt } = freshness;
  if (!stale && error === null) return null;
  return (
    <span
      data-testid="ci-freshness"
      data-stale={stale}
      className="inline-flex min-w-0 items-center gap-1.5 text-foreground text-xs"
    >
      <ClockAlertIcon aria-hidden className="size-3.5 shrink-0 text-warning-strong" />
      <span className="min-w-0">
        {[
          stale ? "Stale" : null,
          error ? ciErrorText(error) : null,
          updatedAt === null ? null : `as of ${formatCiClock(updatedAt)}`,
        ]
          .filter(Boolean)
          .join(" · ")}
      </span>
    </span>
  );
}

function CiLogExcerpt({
  conversationId,
  prUrl,
  check,
}: {
  conversationId: string;
  prUrl: string | null;
  check: CiCheck;
}) {
  const { data, isPending, isError } = useCiJobLog(conversationId, check.id!, {
    prUrl,
    enabled: true,
  });
  const lines = data?.lines ?? [];
  const problem = isError
    ? "The log can't be shown here"
    : data?.error
      ? ciErrorText({ reason: data.error.reason, retry_at: data.error.retry_at })
      : null;
  return (
    <div className="mt-1.5 min-w-0">
      {isPending ? (
        <p className="text-muted-foreground text-xs">Loading log…</p>
      ) : problem !== null || lines.length === 0 ? (
        <p className="text-muted-foreground text-xs">{problem ?? "The log is empty"}</p>
      ) : (
        <pre
          data-testid="ci-log-excerpt"
          // Focusable, so the keyboard can scroll it.
          tabIndex={0}
          aria-label={`Last lines of ${data?.step ?? check.name}`}
          className="max-h-64 overflow-auto rounded-md border border-border bg-muted p-2 font-mono text-foreground text-xs leading-relaxed"
        >
          {lines.join("\n")}
        </pre>
      )}
    </div>
  );
}

/** One check: state, name, whether it blocks, runner, duration and log. */
export function CiCheckRow({
  check,
  now,
  still = false,
  conversationId = null,
  prUrl = null,
}: {
  check: CiCheck;
  now: number;
  still?: boolean;
  /** The session to read a failed check's log through; without one, only the link shows. */
  conversationId?: string | null;
  prUrl?: string | null;
}) {
  const [open, setOpen] = useState(false);
  const logId = useId();
  const hasExcerpt = check.state === "failed" && check.id !== null && conversationId !== null;
  const ran =
    check.started_at === null
      ? null
      : check.completed_at !== null
        ? formatCiDuration(check.completed_at - check.started_at)
        : check.state === "running"
          ? formatCiDuration(now - check.started_at)
          : null;
  return (
    <li data-testid="ci-check" data-state-ci={check.state} className="min-w-0 py-1.5 text-sm">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
        <span className="inline-flex shrink-0 items-center gap-1.5">
          <CiStateIcon state={check.state} still={still} />
          <span className="text-xs">{CI_CHECK_LABEL[check.state]}</span>
        </span>
        <span className="min-w-0 break-words font-medium">{check.name}</span>
        <span className="shrink-0 rounded-full border border-border px-1.5 text-foreground text-xs">
          {check.required ? "required" : "non-blocking"}
        </span>
        <span className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-x-2 text-muted-foreground text-xs tabular-nums">
          {check.runner && <span className="break-all">{check.runner}</span>}
          {ran && <span>{ran}</span>}
          {check.state === "queued" && <span>waiting for a runner</span>}
          {check.url && check.state !== "queued" && (
            <CiLink href={check.url} label={`Log of ${check.name}`}>
              Log
            </CiLink>
          )}
        </span>
      </div>
      {hasExcerpt && (
        <>
          <button
            type="button"
            aria-expanded={open}
            aria-controls={logId}
            onClick={() => setOpen(!open)}
            className="mt-1 inline-flex items-center gap-1 rounded text-foreground text-xs hover:underline focus-visible:outline-2 focus-visible:outline-ring mobile-touch-target"
          >
            <ChevronRightIcon
              aria-hidden
              className={cn("size-3 transition-transform", open && "rotate-90")}
            />
            {check.failed_step ? `Failed step: ${check.failed_step}` : "Show the end of the log"}
          </button>
          <div id={logId}>
            {open && <CiLogExcerpt conversationId={conversationId} prUrl={prUrl} check={check} />}
          </div>
        </>
      )}
    </li>
  );
}

/** Every workflow of a commit with its checks, failures first. */
export function CiWorkflowList({
  summary,
  heading: Heading = "h3",
  ...row
}: {
  summary: Pick<CiSummary, "runs" | "missing_required">;
  /** The level below the heading this list sits under. */
  heading?: "h3" | "h5";
  now: number;
  still?: boolean;
  conversationId?: string | null;
  prUrl?: string | null;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-2">
      {summary.missing_required.length > 0 && (
        <p className="text-sm">
          <span className="font-medium">Required but not started:</span>{" "}
          {summary.missing_required.join(", ")}
        </p>
      )}
      {summary.runs.map((run) => (
        <section key={run.id} aria-label={run.name} className="min-w-0">
          <Heading className="flex min-w-0 items-center gap-2 font-medium text-muted-foreground text-xs">
            <span className="min-w-0 truncate">
              {run.name}
              {run.file && <span className="font-normal"> · {run.file}</span>}
              {run.number && <span className="font-normal"> #{run.number}</span>}
            </span>
            {run.url && (
              <CiLink href={run.url} label={`Run of ${run.name}`}>
                Run
              </CiLink>
            )}
          </Heading>
          <ul className="divide-y divide-border/60">
            {sortCiChecks(run.checks).map((check, index) => (
              <CiCheckRow key={check.id ?? `${check.name}-${index}`} check={check} {...row} />
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
