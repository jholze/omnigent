import { beforeEach, describe, expect, it } from "vitest";
import { ciRun } from "@/test/ciRunFixtures";
import { findCiRun, useCiRunsStore } from "./ciRunsStore";

beforeEach(() => useCiRunsStore.setState({ byConversation: {} }));

describe("ciRunsStore", () => {
  it("upserts by run id and never reopens a finished run", () => {
    const { upsert } = useCiRunsStore.getState();
    upsert("c1", ciRun({ percent: 10 }));
    upsert("c1", ciRun({ percent: 20, updatedAt: 1070 }));
    upsert("c1", ciRun({ status: "passed", updatedAt: 1080 }));
    upsert("c1", ciRun({ percent: 30, updatedAt: 1090 }));
    const runs = useCiRunsStore.getState().byConversation.c1;
    expect(runs).toHaveLength(1);
    expect(runs[0].status).toBe("passed");
  });

  it("keeps a newer live update over a stale snapshot", () => {
    const { upsert, seed } = useCiRunsStore.getState();
    upsert("c1", ciRun({ percent: 80, updatedAt: 2000 }));
    seed("c1", [ciRun({ percent: 40, updatedAt: 1500 }), ciRun({ runId: "ci_2" })]);
    const runs = useCiRunsStore.getState().byConversation.c1;
    expect(runs.map((run) => [run.runId, run.percent])).toEqual([
      ["ci_1", 80],
      ["ci_2", 42],
    ]);
  });

  it("finds a run by id first, else the latest with the name", () => {
    const byConversation = {
      c1: [ciRun({ runId: "a", startedAt: 1 }), ciRun({ runId: "b", startedAt: 5 })],
    };
    expect(findCiRun(byConversation, { runId: "a", name: "unit", startedAfter: null })?.runId).toBe(
      "a",
    );
    expect(
      findCiRun(byConversation, { runId: null, name: "unit", startedAfter: null })?.runId,
    ).toBe("b");
    expect(findCiRun(byConversation, { runId: "zz", name: "unit", startedAfter: null })).toBeNull();
  });
});
