import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { ToolCard } from "@/components/blocks/ToolCard";
import { useCiRunsStore } from "@/store/ciRunsStore";
import { ciRun } from "@/test/ciRunFixtures";

beforeEach(() => useCiRunsStore.setState({ byConversation: {} }));
afterEach(cleanup);

const command = 'omnigent ci run --name "unit" -- pytest -n 8';

describe("ToolCard for omnigent ci run", () => {
  it("titles the row by run name and shows the live run", () => {
    useCiRunsStore.setState({ byConversation: { c1: [ciRun({ failed: 2 })] } });
    render(<ToolCard name="Bash" arguments={{ command }} output={null} state="input-available" />);
    expect(screen.getByText("CI")).toBeInTheDocument();
    expect(screen.getByTestId("ci-run-card")).toHaveTextContent("2failed");
  });

  it("falls back to the printed summary when the session forgot the run", () => {
    render(
      <ToolCard
        name="Bash"
        arguments={{ command }}
        output={"CI unit: passed — 30 passed in 12s · log /tmp/l.log"}
        state="output-available"
      />,
    );
    expect(screen.getByTestId("ci-run-card")).toHaveAttribute("data-status", "passed");
  });

  it("leaves other shell rows alone", () => {
    render(
      <ToolCard
        name="Bash"
        arguments={{ command: "pytest -q" }}
        output="ok"
        state="output-available"
      />,
    );
    expect(screen.queryByTestId("ci-run-card")).toBeNull();
  });
});
