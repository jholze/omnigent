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

  it("keeps new live runs while clearing runs absent before reconnection", () => {
    const { upsert, seed } = useCiRunsStore.getState();
    upsert("c1", ciRun({ runId: "old" }));
    const before = useCiRunsStore.getState().byConversation.c1;
    upsert("c1", ciRun({ runId: "new" }));
    seed("c1", [], before);
    expect(useCiRunsStore.getState().byConversation.c1.map((run) => run.runId)).toEqual(["new"]);
    seed("c1", []);
    expect(useCiRunsStore.getState().byConversation.c1).toBeUndefined();
  });

  it("bounds retained runs and sessions", () => {
    const { upsert } = useCiRunsStore.getState();
    for (let index = 0; index < 17; index++)
      upsert("c1", ciRun({ runId: `run_${index}`, status: "passed" }));
    expect(useCiRunsStore.getState().byConversation.c1.map((run) => run.runId)).toEqual(
      Array.from({ length: 16 }, (_, index) => `run_${index + 1}`),
    );
    for (let index = 2; index <= 129; index++) upsert(`c${index}`, ciRun());
    expect(Object.keys(useCiRunsStore.getState().byConversation)).toHaveLength(128);
    expect(useCiRunsStore.getState().byConversation.c1).toBeUndefined();
  });

  it("finds a run by id first, else the latest with the name", () => {
    const runs = [ciRun({ runId: "a", startedAt: 1 }), ciRun({ runId: "b", startedAt: 5 })];
    expect(findCiRun(runs, { runId: "a", name: "unit" })?.runId).toBe("a");
    expect(findCiRun(runs, { runId: null, name: "unit" })?.runId).toBe("b");
    expect(findCiRun(runs, { runId: "missing", name: "unit" })).toBeNull();
  });
});

it("retains active runs over the cap and recovers after a missed heartbeat", () => {
  const { seed, upsert } = useCiRunsStore.getState();
  seed(
    "c1",
    Array.from({ length: 17 }, (_, index) => ciRun({ runId: String(index) })),
  );
  expect(useCiRunsStore.getState().byConversation.c1).toHaveLength(17);
  upsert("c1", ciRun({ runId: "1", status: "passed" }));
  expect(useCiRunsStore.getState().byConversation.c1.map((run) => run.runId)).not.toContain("1");
  seed("c2", [ciRun({ status: "stalled" })]);
  upsert("c2", ciRun({ updatedAt: 1100 }));
  expect(useCiRunsStore.getState().byConversation.c2[0].status).toBe("running");
});
