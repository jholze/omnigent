import { useMemo } from "react";
import { type CiRun, ciRunFromSummary, ciRunIdFromOutput, isDetachedCiCommand } from "@/lib/ciRuns";
import type { ToolState } from "@/lib/renderItems";
import { findCiRun, useCiRunsStore } from "@/store/ciRunsStore";
import { CiRunCard } from "./CiRunCard";

/** Stand-in while the run has not reported yet. */
function startingRun(name: string): CiRun {
  const now = Date.now() / 1000;
  return {
    runId: "",
    name,
    status: "running",
    percent: null,
    passed: 0,
    failed: 0,
    skipped: 0,
    errors: 0,
    total: null,
    startedAt: now,
    updatedAt: now,
    finishedAt: null,
    etaSeconds: null,
    exitCode: null,
    firstFailure: null,
    logPath: null,
    command: null,
  };
}

/**
 * The live card under an `omnigent ci run` shell row: the session's report
 * of the run, else the summary the command printed when it ended.
 */
export function CiToolRun({
  name,
  command,
  output,
  state,
}: {
  name: string;
  command: string;
  output: string | null;
  state: ToolState;
}) {
  const runId = useMemo(() => ciRunIdFromOutput(output), [output]);
  const reported = useCiRunsStore((store) =>
    findCiRun(store.byConversation, { runId, name, startedAfter: null }),
  );
  const summarized = useMemo(() => ciRunFromSummary(output), [output]);
  const detached = isDetachedCiCommand(command);
  const run =
    reported ??
    summarized ??
    (state === "input-available" || (detached && runId !== null) ? startingRun(name) : null);
  if (run === null) return null;
  return <CiRunCard run={run} className="mt-1 mb-1.5" />;
}
