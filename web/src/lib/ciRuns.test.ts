import { describe, expect, it } from "vitest";
import { ciRun } from "@/test/ciRunFixtures";
import {
  ciNotConnectedReason,
  ciRunFromSummary,
  ciRunIdFromOutput,
  ciRunNameFromCommand,
  isDetachedCiCommand,
  parseCiRun,
  summarizeCi,
} from "./ciRuns";

describe("parseCiRun", () => {
  it("maps the wire shape and clamps progress", () => {
    const run = parseCiRun({
      run_id: "ci_1",
      name: "unit",
      status: "failed",
      percent: 140,
      passed: 3,
      failed: 1,
      started_at: 10,
      first_failure: "t.py::a",
    });
    expect(run).toMatchObject({ runId: "ci_1", status: "failed", percent: 100, failed: 1 });
    expect(run?.firstFailure).toBe("t.py::a");
    expect(run?.updatedAt).toBe(10);
  });

  it.each([null, [], { run_id: "x", name: "n", status: "weird", started_at: 1 }, { name: "n" }])(
    "rejects %j",
    (wire) => expect(parseCiRun(wire)).toBeNull(),
  );
});

describe("ciRunNameFromCommand", () => {
  it.each([
    ['omnigent ci run --name "Fork-CI · unit" -- pytest', "Fork-CI · unit"],
    ["cd web && omnigent ci run --detach --name=lint -- just lint", "lint"],
    ["uv run omnigent ci run --name 'DB tests' -- pytest tests/db", "DB tests"],
  ])("reads the label from %s", (command, name) => {
    expect(ciRunNameFromCommand(command)).toBe(name);
  });

  it("ignores a --name that belongs to the wrapped command or other programs", () => {
    expect(ciRunNameFromCommand("omnigent ci run -- tool --name x")).toBeNull();
    expect(ciRunNameFromCommand("git commit --name x")).toBeNull();
  });

  it("detects detached runs and their printed id", () => {
    expect(isDetachedCiCommand("omnigent ci run --detach --name a -- x")).toBe(true);
    expect(isDetachedCiCommand("omnigent ci run --name a -- x --detach")).toBe(false);
    expect(ciRunIdFromOutput("Started CI run ci_ab12 (a) in the background.")).toBe("ci_ab12");
    expect(ciRunIdFromOutput("Started CI run ci_ab12 (a).")).toBe("ci_ab12");
  });
});

describe("ciNotConnectedReason", () => {
  it("reads the start warning and the result line", () => {
    expect(
      ciNotConnectedReason(
        "omnigent ci run: NOT CONNECTED — session s1 on http://a (session): HTTP 404. " +
          "The run continues, but the session will not show it.",
      ),
    ).toBe("session s1 on http://a (session): HTTP 404");
    const result = "CI u: passed — 3 passed in 1s · NOT CONNECTED to http://a (HTTP 404)";
    expect(ciNotConnectedReason(result)).toBe("http://a (HTTP 404)");
    expect(ciRunFromSummary(result)?.status).toBe("passed");
    expect(ciNotConnectedReason("CI u: passed — 3 passed in 1s")).toBeNull();
    expect(ciNotConnectedReason(null)).toBeNull();
    // A test that merely prints the phrase is not a connection report.
    expect(ciNotConnectedReason("assert 'NOT CONNECTED — retry' in banner")).toBeNull();
  });
});

describe("ciRunFromSummary", () => {
  it("rebuilds a finished run from the command's last line", () => {
    const run = ciRunFromSummary(
      "...\nCI unit: failed — 3 failed, 1201 passed, 12 skipped in 41m12s · first failure tests/x.py::test_y · log /tmp/l.log\n",
    );
    expect(run).toMatchObject({
      name: "unit",
      status: "failed",
      failed: 3,
      passed: 1201,
      skipped: 12,
      finishedAt: 2472,
      firstFailure: "tests/x.py::test_y",
      logPath: "/tmp/l.log",
    });
  });

  it("returns null for other output", () => {
    expect(ciRunFromSummary("all good")).toBeNull();
  });
});

describe("summarizeCi", () => {
  it("is null with nothing to show", () => {
    expect(summarizeCi([])).toBeNull();
  });

  it("weights running progress by test count and counts failures", () => {
    const summary = summarizeCi([
      ciRun({ runId: "a", name: "unit", percent: 50, total: 300, failed: 1 }),
      ciRun({ runId: "b", name: "db", percent: 100, total: 100 }),
    ]);
    expect(summary).toEqual({
      state: "running",
      percent: 63,
      failures: 1,
      failingChecks: 0,
      label: "CI 63% · 1 test failed",
    });
  });

  it("lets the latest run of a name replace an earlier failed one", () => {
    const summary = summarizeCi([
      ciRun({ runId: "a", status: "failed", failed: 2, startedAt: 1 }),
      ciRun({ runId: "b", status: "passed", percent: 100, startedAt: 2 }),
    ]);
    expect(summary?.state).toBe("passed");
    expect(summary?.label).toBe("CI passed");
  });

  it("keeps zero-test progress finite", () => {
    expect(summarizeCi([ciRun({ total: 0, percent: 42 })])?.percent).toBe(42);
  });

  it("gives correct labels for cancellation and command errors", () => {
    expect(summarizeCi([ciRun({ status: "cancelled" })])).toMatchObject({
      state: "idle",
      label: "CI cancelled",
    });
    expect(summarizeCi([ciRun({ status: "error" })])).toMatchObject({
      state: "failed",
      label: "CI failed",
    });
  });

  it("turns red on failing PR checks", () => {
    const summary = summarizeCi([ciRun({ status: "passed" })], [{ failing: 2, pending: 0 }]);
    expect(summary).toMatchObject({
      state: "failed",
      failures: 0,
      failingChecks: 2,
      label: "CI 2 checks failing",
    });
  });
});

it.each(["no_tests", "stalled"])("accepts %s on the wire and in transcript summaries", (status) => {
  expect(parseCiRun({ run_id: "x", name: "unit", status, started_at: 1 })?.status).toBe(status);
  expect(ciRunFromSummary(`CI unit: ${status} — no tests reported in 2s`)?.status).toBe(status);
});

it("distinguishes tests and checks even while finishing", () => {
  expect(
    summarizeCi([ciRun({ percent: 100, errors: 1 })], [{ failing: 3, pending: 1 }])?.label,
  ).toBe("CI 99% · 1 test failed · 3 checks failing");
});

it("never declares empty or stalled runs successful", () => {
  expect(summarizeCi([ciRun({ status: "passed", passed: 0, skipped: 0 })])?.label).toBe(
    "CI no tests reported",
  );
  expect(summarizeCi([ciRun({ status: "stalled", percent: 100 })])).toMatchObject({
    state: "failed",
    label: "CI stalled",
    percent: null,
  });
});
