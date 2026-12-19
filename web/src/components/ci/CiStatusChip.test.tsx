import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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
          ciRun({ runId: "a", name: "unit", updatedAt: Date.now() / 1000 }),
          ciRun({ runId: "b", name: "db", updatedAt: Date.now() / 1000, percent: 10, total: 100 }),
        ],
      },
    });
    render(
      <CiStatusChip
        pullRequests={[{ number: 7, repository: "o/r", checks: { failing: 0, pending: 2 } }]}
      />,
    );
    const chip = screen.getByTestId("ci-status-chip");
    expect(chip).toHaveTextContent("CI 34%");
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
    expect(chip).toHaveAccessibleName("CI 3 tests failed. Show test runs");
  });
});

it("separates checks, non-blocking failures and tests at the checked revision", async () => {
  useCiRunsStore.setState({ byConversation: { c1: [ciRun({ status: "passed", failed: 1 })] } });
  render(
    <CiStatusChip
      pullRequests={[
        {
          number: 7,
          repository: "o/r",
          head_sha: "123456789abc",
          checks: { failing: 4, optional_failing: 1, pending: 0 },
        },
      ]}
    />,
  );
  const chip = screen.getByTestId("ci-status-chip");
  expect(chip).toHaveTextContent("CI 1 test failed · 3 checks failing");
  await userEvent.click(chip);
  expect(await screen.findByText("1234567")).toBeInTheDocument();
  expect(screen.getByTestId("ci-pr-checks")).toHaveTextContent("3 failing · 1 non-blocking");
});

it("stalls an open chip after two silent minutes and resets the deadline on a heartbeat", () => {
  vi.useFakeTimers();
  try {
    const { upsert } = useCiRunsStore.getState();
    upsert("c1", ciRun({ updatedAt: Date.now() / 1000, percent: 100 }));
    render(<CiStatusChip />);
    const chip = screen.getByTestId("ci-status-chip");
    act(() => {
      vi.advanceTimersByTime(110000);
    });
    act(() => upsert("c1", ciRun({ updatedAt: Date.now() / 1000, percent: 100 })));
    act(() => {
      vi.advanceTimersByTime(119000);
    });
    expect(chip).toHaveTextContent("CI 99%");
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(chip).toHaveTextContent("CI stalled");
  } finally {
    vi.useRealTimers();
  }
});
