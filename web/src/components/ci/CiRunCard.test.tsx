import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { ciRun } from "@/test/ciRunFixtures";
import { CiRunCard } from "./CiRunCard";

afterEach(cleanup);

const openFile = vi.fn();
const viewer = { openFile, workspaceRoot: "/work", workspaceHome: "/home/me" } as never;

function withViewer(children: ReactNode) {
  return <FileViewerContext.Provider value={viewer}>{children}</FileViewerContext.Provider>;
}

describe("CiRunCard", () => {
  it("shows progress, counts and the remaining time of a running run", () => {
    const now = Date.now() / 1000;
    render(<CiRunCard run={ciRun({ startedAt: now - 60, updatedAt: now })} />);
    expect(screen.getByTestId("ci-status-tag")).toHaveTextContent("42%");
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "42");
    expect(screen.getByTestId("ci-count-passed")).toHaveTextContent("120passed");
    expect(screen.getByText("of 300")).toBeInTheDocument();
    expect(screen.getByText(/^1m0\ds · ~1m[12]\ds left$/)).toBeInTheDocument();
    expect(screen.queryByTestId("ci-first-failure")).toBeNull();
  });

  it("turns red with the first failure and opens the log", () => {
    render(
      withViewer(<CiRunCard run={ciRun({ failed: 1, firstFailure: "tests/a.py::test_b" })} />),
    );
    const card = screen.getByTestId("ci-run-card");
    expect(card).toHaveAttribute("data-status", "running");
    expect(screen.getByTestId("ci-progress-fill").className).toContain("bg-destructive");
    expect(screen.getByTestId("ci-first-failure")).toHaveTextContent("tests/a.py::test_b");
    fireEvent.click(screen.getByRole("button", { name: "Open log" }));
    expect(openFile).toHaveBeenCalledWith("/tmp/omnigent-ci/ci_1.log");
  });

  it("settles with a drawn check and announces the result", () => {
    render(<CiRunCard run={ciRun({ status: "passed", percent: 100, finishedAt: 1100 })} />);
    expect(screen.getByTestId("ci-status-tag")).toHaveAttribute("data-kind", "done");
    expect(screen.getByTestId("ci-status-tag")).toHaveTextContent("Passed");
    expect(screen.getByText("1m40s")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("unit passed");
  });
});
