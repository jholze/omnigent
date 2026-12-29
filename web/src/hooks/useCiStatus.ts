import { type Query, useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { apiErrorFromResponse } from "@/lib/apiError";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  CI_STALE_SECONDS,
  type CiFreshness,
  type CiJobLog,
  type CiOverview,
  type CiPullRequestState,
  ciStateOfPullRequest,
  isCiSettled,
  type SessionCi,
} from "@/lib/ciStatus";
import { authenticatedFetch } from "@/lib/identity";
import { isLastingRefusal, isRetryableRequestError } from "@/lib/queryRetry";
import { isTempConvId } from "@/lib/tempConversationId";

// With the read itself, a result still shows within 30 seconds.
const ACTIVE_POLL_MS = 20_000;
// Below the stale limit, so a healthy idle view never reads as stale.
const IDLE_POLL_MS = 30_000;
// The feature went off, or an older server answered: look again now and then.
const REFUSED_POLL_MS = 300_000;
const OVERVIEW_KEY = ["ci-overview"] as const;

async function fetchCi<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await authenticatedFetch(path, { signal });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as T;
}

export function useCiStatusEnabled(): boolean {
  return isFeatureEnabled(useServerInfo(), "ci_status");
}

function sessionCiPollInterval(query: Query<SessionCi>): number | false {
  if (isLastingRefusal(query.state.error)) return REFUSED_POLL_MS;
  const ci = query.state.data;
  if (ci === undefined) return IDLE_POLL_MS;
  if (isCiSettled(ci)) return false;
  return ci.commits.some((commit) => commit.active) ? ACTIVE_POLL_MS : IDLE_POLL_MS;
}

/** A session's CI, polled while the tab is visible and its pull request can still change. */
export function useSessionCi(
  conversationId: string | null | undefined,
  { prUrl = null, enabled = true }: { prUrl?: string | null; enabled?: boolean } = {},
) {
  const featureOn = useCiStatusEnabled();
  const search = prUrl ? `?pr_url=${encodeURIComponent(prUrl)}` : "";
  const { data, dataUpdatedAt, error } = useQuery({
    queryKey: ["session-ci", conversationId, prUrl],
    queryFn: ({ signal }) =>
      fetchCi<SessionCi>(
        `/v1/sessions/${encodeURIComponent(conversationId!)}/resources/github/ci${search}`,
        signal,
      ),
    enabled: featureOn && enabled && !!conversationId && !isTempConvId(conversationId),
    refetchInterval: sessionCiPollInterval,
    refetchIntervalInBackground: false,
    staleTime: 5_000,
    retry: (failures, failure) => failures < 2 && isRetryableRequestError(failure),
  });
  return { data: isLastingRefusal(error) ? undefined : data, dataUpdatedAt };
}

/** The CI of every repository the caller's sessions work on, polled while mounted. */
export function useCiOverview() {
  const enabled = useCiStatusEnabled();
  const { data, dataUpdatedAt, error, isError } = useQuery({
    queryKey: OVERVIEW_KEY,
    queryFn: ({ signal }) => fetchCi<CiOverview>("/v1/ci/status", signal),
    enabled,
    refetchInterval: (query) =>
      isLastingRefusal(query.state.error) ? REFUSED_POLL_MS : IDLE_POLL_MS,
    refetchIntervalInBackground: false,
    staleTime: 5_000,
    retry: (failures, failure) => failures < 2 && isRetryableRequestError(failure),
  });
  return { data: isLastingRefusal(error) ? undefined : data, dataUpdatedAt, isError };
}

/** A pull request's CI state from the overview already loaded; it never fetches. */
export function useCiStateOfPullRequest(
  url: string | null | undefined,
): (CiPullRequestState & { receivedAt: number }) | null {
  const featureOn = useCiStatusEnabled();
  const { data, dataUpdatedAt, error } = useQuery({
    queryKey: OVERVIEW_KEY,
    queryFn: ({ signal }) => fetchCi<CiOverview>("/v1/ci/status", signal),
    enabled: false,
    select: (overview) => (url ? ciStateOfPullRequest(overview, url) : null),
  });
  return featureOn && data && !isLastingRefusal(error)
    ? { ...data, receivedAt: dataUpdatedAt }
    : null;
}

/** The end of a failed check's log, read once it is asked for. */
export function useCiJobLog(
  conversationId: string,
  jobId: number,
  { prUrl, enabled }: { prUrl: string | null; enabled: boolean },
) {
  const search = prUrl ? `?pr_url=${encodeURIComponent(prUrl)}` : "";
  return useQuery({
    queryKey: ["session-ci-log", conversationId, jobId],
    queryFn: ({ signal }) =>
      fetchCi<CiJobLog>(
        `/v1/sessions/${encodeURIComponent(conversationId)}/resources/github/ci/jobs/${jobId}/log${search}`,
        signal,
      ),
    enabled,
    // A finished job's log never changes; a failed read may be tried again.
    staleTime: (query) => (query.state.data?.lines ? Infinity : 0),
    retry: (failures, failure) => failures < 2 && isRetryableRequestError(failure),
  });
}

/** The server's time in epoch seconds, ticking every second while *live*. */
export function useCiNow(
  freshness: Pick<CiFreshness, "server_time"> | undefined,
  receivedAtMs: number,
  live: boolean,
): number {
  const [, tick] = useState(0);
  useEffect(() => {
    // Without a tick, a view that stopped getting answers would never turn stale.
    const timer = window.setInterval(() => tick((count) => count + 1), live ? 1000 : 10_000);
    return () => window.clearInterval(timer);
  }, [live]);
  const since = Math.max(0, Date.now() - receivedAtMs) / 1000;
  return (freshness?.server_time ?? receivedAtMs / 1000) + since;
}

/** Whether the last answer is older than a view that should be current may show. */
export function isCiStale(freshness: Pick<CiFreshness, "updated_at">, now: number): boolean {
  return freshness.updated_at !== null && now - freshness.updated_at > CI_STALE_SECONDS;
}
