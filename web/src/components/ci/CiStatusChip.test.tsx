import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useChatStore } from "@/store/chatStore";
import { useCiRunsStore } from "@/store/ciRunsStore";
import { ciRun } from "@/test/ciRunFixtures";
import { CiStatusChip } from "./CiStatusChip";

beforeEach(() => {
  useChatStore.setState({ conversationId: "c1" });
  useCiRunsStore.setState({ byConversation: {} });
});
afterEach(cleanup);

describe("CiStatusChip", () => {
  it("renders nothing until the session has a run", () => {
    const { container } = render(
      <CiStatusChip
        pullRequests={[{ number: 7, repository: "o/r", checks: { failing: 1, pending: 0 } }]}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("summarizes runs and lists them with the PR checks", async () => {
    useCiRunsStore.setState({
      byConversation: {
        c1: [
          ciRun({ runId: "a", name: "unit" }),
          ciRun({ runId: "b", name: "db", percent: 10, total: 100 }),
        ],
      },
    });
    render(
      <CiStatusChip
        pullRequests={[{ number: 7, repository: "o/r", checks: { failing: 0, pending: 2 } }]}
      />,
    );
    const chip = screen.getByTestId("ci-status-chip");
    expect(chip).toHaveTextContent("CI 34% · 0 failed");
    expect(chip).toHaveAttribute("data-state-ci", "running");
    await userEvent.click(chip);
    expect(await screen.findAllByTestId("ci-run-card")).toHaveLength(2);
    expect(screen.getByTestId("ci-pr-checks")).toHaveTextContent("o/r #72 pending");
  });

  it("shows only the dial and failure count when compact", () => {
    useCiRunsStore.setState({ byConversation: { c1: [ciRun({ status: "failed", failed: 3 })] } });
    render(<CiStatusChip compact />);
    const chip = screen.getByTestId("ci-status-chip-compact");
    expect(chip).toHaveTextContent(/^3$/);
    expect(chip).toHaveAccessibleName("CI 3 failed. Show test runs");
  });
});
