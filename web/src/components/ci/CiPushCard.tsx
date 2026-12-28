import { ChevronRightIcon } from "lucide-react";
import { useId, useMemo, useState } from "react";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import { isCiStale, useCiNow, useCiStatusEnabled, useSessionCi } from "@/hooks/useCiStatus";
import {
  type CiCommit,
  type CiPush,
  ciCommitOfPush,
  ciPushFrom,
  isCiPushWaiting,
  isCiSettled,
  type SessionCi,
  shortSha,
} from "@/lib/ciStatus";
import { cn } from "@/lib/utils";
import { CiFreshnessNote, CiLink, CiOverallBadge, ciTiming, CiWorkflowList } from "./CiChecks";

function CommitCard({
  conversationId,
  ci,
  commit,
  receivedAt,
}: {
  conversationId: string;
  ci: SessionCi;
  commit: CiCommit;
  receivedAt: number;
}) {
  const [open, setOpen] = useState(false);
  const detailsId = useId();
  const now = useCiNow(ci, receivedAt, commit.active);
  // A finished commit's result can't age.
  const settled = !commit.active || isCiSettled(ci);
  const stale = !settled && isCiStale(ci, now);
  const timing = stale && commit.active ? null : ciTiming(commit, now);
  return (
    <div
      data-testid="ci-push-card"
      data-superseded={commit.superseded_by !== null}
      className="mt-1 mb-1.5 min-w-0 rounded-lg border border-border bg-background px-3 py-2 text-sm"
    >
      <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
        <button
          type="button"
          aria-expanded={open}
          aria-controls={detailsId}
          onClick={() => setOpen(!open)}
          className="inline-flex items-center gap-1.5 rounded focus-visible:outline-2 focus-visible:outline-ring mobile-touch-target"
        >
          <ChevronRightIcon
            aria-hidden
            className={cn("size-3.5 transition-transform", open && "rotate-90")}
          />
          <span className="text-muted-foreground">CI</span>
          <code className="text-xs">{shortSha(commit.sha)}</code>
          <CiOverallBadge state={commit.state} still={stale} />
        </button>
        {commit.required.total > 0 && (
          <span className="text-muted-foreground text-xs tabular-nums">
            {commit.required.passed}/{commit.required.total} required
          </span>
        )}
        {timing && <span className="text-muted-foreground text-xs tabular-nums">{timing}</span>}
        {commit.superseded_by && (
          <span className="text-foreground text-xs">
            superseded by <code>{shortSha(commit.superseded_by)}</code>
          </span>
        )}
        <CiFreshnessNote freshness={ci} now={now} settled={settled} />
      </div>
      <div id={detailsId}>
        {open && (
          <div className="mt-2 border-border border-t pt-2">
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
    </div>
  );
}

function PushCi({ conversationId, push }: { conversationId: string; push: CiPush }) {
  const own = useSessionCi(conversationId);
  // The session may lead with another pull request than the one this command opened.
  const elsewhere =
    push.prUrl !== null && own.data !== undefined && own.data.pr?.url !== push.prUrl;
  const other = useSessionCi(conversationId, { prUrl: push.prUrl, enabled: elsewhere });
  const { data: ci, dataUpdatedAt } = elsewhere ? other : own;
  const commit = ci === undefined ? null : ciCommitOfPush(ci, push);
  if (ci !== undefined && commit !== null) {
    return (
      <CommitCard
        conversationId={conversationId}
        ci={ci}
        commit={commit}
        receivedAt={dataUpdatedAt}
      />
    );
  }
  const waiting = ci !== undefined && isCiPushWaiting(ci, push);
  const link = push.checksUrl !== null && push.sha !== null;
  if (!waiting && !link) return null;
  // Its runs haven't started, or the session has moved on by several commits.
  return (
    <p data-testid="ci-push-link" className="mt-1 mb-1.5 text-muted-foreground text-xs">
      {waiting && "No CI run started yet"}
      {waiting && link && " · "}
      {link && (
        <CiLink href={push.checksUrl!} label={`CI of ${shortSha(push.sha!)} on GitHub`}>
          CI of {shortSha(push.sha!)} on GitHub
        </CiLink>
      )}
    </p>
  );
}

/** The CI of the commit a shell command pushed, directly below that command. */
export function CiPushCard({ command, output }: { command: string; output: string | null }) {
  const enabled = useCiStatusEnabled();
  const conversationId = useScopedConversationId();
  const push = useMemo(
    () => (enabled ? ciPushFrom(command, output) : null),
    [enabled, command, output],
  );
  if (push === null || conversationId === null) return null;
  return <PushCi conversationId={conversationId} push={push} />;
}
