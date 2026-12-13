import { create } from "zustand";
import type { CiRun } from "@/lib/ciRuns";

const NO_RUNS: readonly CiRun[] = [];

interface CiRunsState {
  /** Each session's runs, oldest first, as the server last reported them. */
  byConversation: Record<string, readonly CiRun[]>;
  /** Apply one live `session.ci_run` update. */
  upsert: (conversationId: string, run: CiRun) => void;
  /** Replace a session's runs from its snapshot. */
  seed: (conversationId: string, runs: readonly CiRun[]) => void;
}

/** Keep a run that already ended, or a newer report, over a late one. */
function keepExisting(existing: CiRun, incoming: CiRun): boolean {
  return existing.status !== "running" || incoming.updatedAt < existing.updatedAt;
}

export const useCiRunsStore = create<CiRunsState>((set) => ({
  byConversation: {},
  upsert: (conversationId, run) =>
    set((state) => {
      const runs = state.byConversation[conversationId] ?? NO_RUNS;
      const index = runs.findIndex((existing) => existing.runId === run.runId);
      if (index >= 0 && keepExisting(runs[index], run)) return state;
      const next =
        index >= 0 ? runs.map((existing, i) => (i === index ? run : existing)) : [...runs, run];
      return { byConversation: { ...state.byConversation, [conversationId]: next } };
    }),
  seed: (conversationId, runs) =>
    set((state) => {
      const current = state.byConversation[conversationId] ?? NO_RUNS;
      if (current.length === 0 && runs.length === 0) return state;
      // A live update can be newer than the snapshot that raced it.
      const merged = runs.map((run) => {
        const live = current.find((existing) => existing.runId === run.runId);
        return live && keepExisting(live, run) ? live : run;
      });
      return { byConversation: { ...state.byConversation, [conversationId]: merged } };
    }),
}));

/** A session's runs, oldest first. */
export function useConversationCiRuns(conversationId: string | null | undefined): readonly CiRun[] {
  return useCiRunsStore((state) =>
    conversationId ? (state.byConversation[conversationId] ?? NO_RUNS) : NO_RUNS,
  );
}

/** The run a shell row started: by id when known, else the latest with its name. */
export function findCiRun(
  byConversation: Record<string, readonly CiRun[]>,
  {
    runId,
    name,
    startedAfter,
  }: { runId: string | null; name: string; startedAfter: number | null },
): CiRun | null {
  let best: CiRun | null = null;
  for (const runs of Object.values(byConversation)) {
    for (const run of runs) {
      if (runId !== null) {
        if (run.runId === runId) return run;
        continue;
      }
      if (run.name !== name) continue;
      if (startedAfter !== null && run.startedAt < startedAfter) continue;
      if (best === null || run.startedAt > best.startedAt) best = run;
    }
  }
  return best;
}
