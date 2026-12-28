import { ActivityIcon, TriangleAlertIcon } from "lucide-react";
import { type MouseEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  isCiStale,
  useCiNow,
  useCiOverview,
  useCiStateOfPullRequest,
  useCiStatusEnabled,
} from "@/hooks/useCiStatus";
import {
  CI_OVERALL_LABEL,
  type CiOverview,
  type CiOverviewEntry,
  type CiRepository,
  ciErrorText,
  formatCiClock,
  shortSha,
} from "@/lib/ciStatus";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { SIDEBAR_HOVER_HIGHLIGHT, SIDEBAR_ROW } from "@/shell/sidebarStyles";
import {
  CiFreshnessNote,
  CiLink,
  CiOverallBadge,
  CiStateIcon,
  ciTiming,
  CiWorkflowList,
} from "./CiChecks";

function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

function OverviewEntry({
  entry,
  now,
  still,
  onNavigate,
}: {
  entry: CiOverviewEntry;
  now: number;
  still: boolean;
  onNavigate: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const [open, setOpen] = useState(false);
  const timing = still && entry.active ? null : ciTiming(entry, now);
  return (
    <li data-testid="ci-overview-entry" className="min-w-0 py-2">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          className="min-w-0 rounded text-left focus-visible:outline-2 focus-visible:outline-ring mobile-touch-target"
        >
          <CiOverallBadge state={entry.state} still={still} />
          <span className="ml-2 break-words font-medium">
            {entry.pr ? `#${entry.pr.number} ${entry.title ?? ""}` : entry.title}
          </span>
        </button>
        {timing && (
          <span className="ml-auto text-muted-foreground text-xs tabular-nums">{timing}</span>
        )}
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 text-muted-foreground text-xs">
        {entry.session_id ? (
          <Link
            to={`/c/${entry.session_id}`}
            onClick={onNavigate}
            className="max-w-full truncate rounded text-foreground hover:underline focus-visible:outline-2 focus-visible:outline-ring"
          >
            {entry.session_title ?? "Session"}
          </Link>
        ) : (
          <span>No session</span>
        )}
        <span className="break-all">
          {entry.branch}
          {entry.pr === null && " · no PR"}
        </span>
        {entry.sha && <code>{shortSha(entry.sha)}</code>}
        {entry.superseded_by && <span>superseded by {shortSha(entry.superseded_by)}</span>}
        {entry.pr && (
          <CiLink href={entry.pr.url} label={`Pull request ${entry.pr.number}`}>
            PR
          </CiLink>
        )}
      </div>
      {open && (
        <div className="mt-2">
          <CiWorkflowList
            summary={entry}
            heading="h5"
            now={now}
            still={still}
            conversationId={entry.session_id}
            prUrl={entry.pr?.url ?? null}
          />
        </div>
      )}
    </li>
  );
}

const GROUPS = [
  { id: "running", title: "Running", empty: "Nothing running" },
  { id: "queued", title: "Queued", empty: "Nothing queued" },
  { id: "done", title: "Done in the last 2 hours", empty: "Nothing finished lately" },
] as const;

function RepositoryCi({
  repository,
  now,
  onNavigate,
}: {
  repository: CiRepository;
  now: number;
  onNavigate: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const still = isCiStale(repository, now);
  const { runners, host_load: load } = repository;
  return (
    <section aria-label={repository.repository} className="min-w-0">
      <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
        <h3 className="min-w-0 break-words font-medium">{repository.repository}</h3>
        <CiFreshnessNote freshness={repository} now={now} />
      </div>
      {repository.updated_at !== null && (
        <>
          <p data-testid="ci-overview-runners" className="mt-1 text-muted-foreground text-xs">
            {plural(repository.queued_jobs, "job")} queued ·{" "}
            {runners === null
              ? "runners not available"
              : runners.length === 0
                ? "no self-hosted runners"
                : runners
                    .map(({ name, online, busy }) => {
                      const state = online ? (busy ? "busy" : "idle") : "offline";
                      return `${name}: ${state}`;
                    })
                    .join(", ")}
            {" · "}
            {load === null
              ? "host load not available"
              : `${load.hostname}: CPU ${load.cpu_percent}%, memory ${load.memory_percent}%`}
          </p>
          {GROUPS.map(({ id, title, empty }) => {
            const entries = repository.entries.filter((entry) => entry.group === id);
            return (
              <section key={id} aria-label={title} className="mt-3 min-w-0">
                <h4 className="font-medium text-muted-foreground text-xs">
                  {title} ({entries.length})
                </h4>
                {entries.length === 0 ? (
                  <p className="py-1 text-muted-foreground text-sm">{empty}</p>
                ) : (
                  <ul className="divide-y divide-border/60">
                    {entries.map((entry) => (
                      <OverviewEntry
                        key={entry.id}
                        entry={entry}
                        now={now}
                        still={still}
                        onNavigate={onNavigate}
                      />
                    ))}
                  </ul>
                )}
              </section>
            );
          })}
        </>
      )}
    </section>
  );
}

function OverviewPanel({
  overview,
  receivedAt,
  onNavigate,
}: {
  overview: CiOverview;
  receivedAt: number;
  onNavigate: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const now = useCiNow(overview, receivedAt, overview.active_runs > 0);
  return (
    <>
      <DialogDescription>
        {overview.updated_at === null
          ? "Waiting for GitHub"
          : `${isCiStale(overview, now) ? "Stale" : "Live"} · as of ${formatCiClock(overview.updated_at)}`}
      </DialogDescription>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-6 overflow-y-auto">
        {overview.repositories.map((repository) => (
          <RepositoryCi
            key={repository.repository}
            repository={repository}
            now={now}
            onNavigate={onNavigate}
          />
        ))}
      </div>
    </>
  );
}

function indicatorText(overview: CiOverview | undefined, failed: boolean): [string, string | null] {
  if (overview === undefined)
    return [failed ? "CI status unavailable" : "CI status loading…", null];
  if (!overview.loaded) {
    return overview.error
      ? ["CI status unavailable", ciErrorText(overview.error)]
      : ["CI status loading…", null];
  }
  return [
    `CI ${overview.active_runs} active`,
    [
      overview.offline_runners > 0 ? `${overview.offline_runners} offline` : null,
      plural(overview.busy_runners, "runner"),
      `${overview.queued_jobs} queued`,
    ]
      .filter(Boolean)
      .join(" · "),
  ];
}

/** The sidebar's CI line; it opens every run of the repositories the viewer's sessions use. */
export function CiSidebarIndicator({
  onNavigate,
}: {
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const enabled = useCiStatusEnabled();
  const { data: overview, dataUpdatedAt, isError } = useCiOverview();
  const [open, setOpen] = useState(false);
  const now = useCiNow(overview, dataUpdatedAt, false);
  // Without a linked pull request there is no repository to report on.
  if (!enabled || overview?.repositories.length === 0) return null;
  const [label, detail] = indicatorText(overview, isError);
  const stale = overview !== undefined && isCiStale(overview, now);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          data-testid="ci-sidebar-indicator"
          className={cn(
            SIDEBAR_ROW,
            "w-full justify-start border-0 font-normal mobile-touch-target",
            SIDEBAR_HOVER_HIGHLIGHT,
          )}
        >
          <ActivityIcon aria-hidden className="ui-icon text-muted-foreground" />
          <span className="shrink-0">{label}</span>
          {(detail || stale) && (
            <span className="ml-auto flex min-w-0 items-center gap-1 text-muted-foreground text-xs">
              {!!overview?.offline_runners && (
                <TriangleAlertIcon aria-hidden className="size-3.5 shrink-0 text-warning-strong" />
              )}
              <span className="truncate">
                {stale ? `Stale · ${formatCiClock(overview.updated_at!)}` : detail}
              </span>
            </span>
          )}
        </Button>
      </DialogTrigger>
      <DialogContent
        data-testid="ci-overview"
        className="top-0 right-0 left-auto flex h-full max-h-none w-full max-w-full translate-x-0 translate-y-0 flex-col rounded-none sm:max-w-xl"
      >
        <DialogTitle>CI status</DialogTitle>
        {overview === undefined ? (
          <DialogDescription>{label}</DialogDescription>
        ) : (
          <OverviewPanel
            overview={overview}
            receivedAt={dataUpdatedAt}
            onNavigate={(event) => {
              setOpen(false);
              onNavigate?.(event);
            }}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

function SessionBadge({
  state,
  receivedAt,
  ...freshness
}: NonNullable<ReturnType<typeof useCiStateOfPullRequest>>) {
  const now = useCiNow(freshness, receivedAt, false);
  const stale = isCiStale(freshness, now);
  const label = [
    `CI ${CI_OVERALL_LABEL[state]}`,
    stale ? `stale, as of ${formatCiClock(freshness.updated_at!)}` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      data-testid="ci-session-badge"
      data-state-ci={state}
      className="ml-1.5 inline-flex shrink-0 items-center gap-0.5 text-foreground text-xs"
    >
      <CiStateIcon
        state={state}
        still={stale}
        // The running blue is too pale on the selected row.
        className={cn("size-3", state === "running" && "text-foreground")}
      />
      {stale ? "CI stale" : "CI"}
    </span>
  );
}

/** The CI state of a session's open pull request, beside its title in the session list. */
export function CiSessionBadge({
  pullRequest,
}: {
  pullRequest: { url: string; state?: string | null } | null | undefined;
}) {
  const closed = pullRequest?.state === "CLOSED" || pullRequest?.state === "MERGED";
  const shown = useCiStateOfPullRequest(closed ? null : pullRequest?.url);
  return shown && <SessionBadge {...shown} />;
}
