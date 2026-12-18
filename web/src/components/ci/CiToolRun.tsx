import { useMemo } from "react";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import {
  type CiRun,
  ciNotConnectedReason,
  ciRunFromSummary,
  ciRunIdFromOutput,
  isDetachedCiCommand,
} from "@/lib/ciRuns";
import type { ToolState } from "@/lib/renderItems";
import { findCiRun, useConversationCiRuns } from "@/store/ciRunsStore";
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
  const runs = useConversationCiRuns(useScopedConversationId());
  const summarized = useMemo(() => ciRunFromSummary(output), [output]);
  const reported = findCiRun(runs, { runId, name });
  const detached = isDetachedCiCommand(command);
  // A report that reached the session proves the connection, whatever the output said.
  const notConnected = useMemo(
    () => (reported === null ? ciNotConnectedReason(output) : null),
    [reported, output],
  );
  const run =
    summarized ??
    reported ??
    (state === "input-available" || (detached && runId !== null) || notConnected !== null
      ? startingRun(name)
      : null);
  if (run === null) return null;
  return <CiRunCard run={run} notConnected={notConnected} className="mt-1 mb-1.5" />;
}
