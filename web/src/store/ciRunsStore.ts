import { create } from "zustand";
import type { CiRun } from "@/lib/ciRuns";

const MAX_RUNS_PER_SESSION = 8;
const MAX_SESSIONS = 128;
export const NO_CI_RUNS: readonly CiRun[] = [];

interface CiRunsState {
  /** Each session's runs, oldest first, as the server last reported them. */
  byConversation: Record<string, readonly CiRun[]>;
  /** Apply one live `session.ci_run` update. */
  upsert: (conversationId: string, run: CiRun) => void;
  /** Replace a session's runs, preserving updates that arrived during the read. */
  seed: (conversationId: string, runs: readonly CiRun[], before?: readonly CiRun[]) => void;
}

/** Keep a run that already ended, or a newer report, over a late one. */
function keepExisting(existing: CiRun, incoming: CiRun): boolean {
  return existing.status !== "running" || incoming.updatedAt < existing.updatedAt;
}

function storeRuns(state: CiRunsState, conversationId: string, runs: readonly CiRun[]) {
  const { [conversationId]: _previous, ...byConversation } = state.byConversation;
  if (runs.length > 0) byConversation[conversationId] = runs.slice(-MAX_RUNS_PER_SESSION);
  const ids = Object.keys(byConversation);
  if (ids.length <= MAX_SESSIONS) return { byConversation };
  const { [ids[0]]: _oldest, ...retained } = byConversation;
  return { byConversation: retained };
}

export const useCiRunsStore = create<CiRunsState>((set) => ({
  byConversation: {},
  upsert: (conversationId, run) =>
    set((state) => {
      const runs = state.byConversation[conversationId] ?? NO_CI_RUNS;
      const index = runs.findIndex((existing) => existing.runId === run.runId);
      if (index >= 0 && keepExisting(runs[index], run)) return state;
      const next =
        index >= 0 ? runs.map((existing, i) => (i === index ? run : existing)) : [...runs, run];
      return storeRuns(state, conversationId, next);
    }),
  seed: (conversationId, runs, before) =>
    set((state) => {
      const current = state.byConversation[conversationId] ?? NO_CI_RUNS;
      if (current.length === 0 && runs.length === 0) return state;
      // A live update can be newer than the snapshot that raced it.
      const merged = runs.map((run) => {
        const live = current.find((existing) => existing.runId === run.runId);
        return live && keepExisting(live, run) ? live : run;
      });
      for (const live of current) {
        if (
          before !== undefined &&
          !before.includes(live) &&
          !merged.some((run) => run.runId === live.runId)
        ) {
          merged.push(live);
        }
      }
      return storeRuns(state, conversationId, merged);
    }),
}));

/** A session's runs, oldest first. */
export function useConversationCiRuns(conversationId: string | null | undefined): readonly CiRun[] {
  return useCiRunsStore((state) =>
    conversationId ? (state.byConversation[conversationId] ?? NO_CI_RUNS) : NO_CI_RUNS,
  );
}

/** The run a shell row started: by id when known, else the latest with its name. */
export function findCiRun(
  runs: readonly CiRun[],
  { runId, name }: { runId: string | null; name: string },
): CiRun | null {
  if (runId !== null) return runs.find((run) => run.runId === runId) ?? null;
  let best: CiRun | null = null;
  for (const run of runs) {
    if (run.name === name && (best === null || run.startedAt >= best.startedAt)) best = run;
  }
  return best;
}
