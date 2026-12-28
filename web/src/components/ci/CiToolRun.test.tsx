import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { ToolCard } from "@/components/blocks/ToolCard";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { useCiRunsStore } from "@/store/ciRunsStore";
import { ciRun } from "@/test/ciRunFixtures";

beforeEach(() => useCiRunsStore.setState({ byConversation: {} }));
afterEach(cleanup);

function renderInSession(card: React.ReactElement) {
  return render(
    <ConversationScopeContext.Provider value="c1">{card}</ConversationScopeContext.Provider>,
  );
}

const command = 'omnigent ci run --name "unit" -- pytest -n 8';

describe("ToolCard for omnigent ci run", () => {
  it("titles the row by run name and shows the live run", () => {
    useCiRunsStore.setState({
      byConversation: {
        c1: [ciRun({ failed: 2 })],
        c2: [ciRun({ failed: 99, startedAt: 2000 })],
      },
    });
    renderInSession(
      <ToolCard name="Bash" arguments={{ command }} output={null} state="input-available" />,
    );
    expect(screen.getByText("CI")).toBeInTheDocument();
    expect(screen.getByTestId("ci-run-card")).toHaveTextContent("2failed");
  });

  it("keeps a completed row's summary when another run shares its name", () => {
    useCiRunsStore.setState({ byConversation: { c1: [ciRun({ failed: 2 })] } });
    renderInSession(
      <ToolCard
        name="Bash"
        arguments={{ command }}
        output={"CI unit: passed — 30 passed in 12s · log /tmp/l.log"}
        state="output-available"
      />,
    );
    expect(screen.getByTestId("ci-run-card")).toHaveAttribute("data-status", "passed");
  });

  it("says so instead of spinning when the run cannot reach the session", () => {
    const warning =
      "omnigent ci run: NOT CONNECTED — session s1 on http://a.example (config): HTTP 401. " +
      "The run continues, but the session will not show it.\nStarted CI run ci_ab12 (unit) " +
      "in the background.";
    renderInSession(
      <ToolCard
        name="Bash"
        arguments={{ command: command.replace("run", "run --detach") }}
        output={warning}
        state="output-available"
      />,
    );
    const card = screen.getByTestId("ci-run-card");
    expect(card).toHaveAttribute("data-connected", "false");
    expect(screen.getByTestId("ci-status-tag")).toHaveTextContent("Not connected");
    expect(screen.getByTestId("ci-not-connected")).toHaveTextContent(
      "session s1 on http://a.example (config): HTTP 401",
    );
  });

  it("trusts a report that reached the session over a stale warning", () => {
    useCiRunsStore.setState({ byConversation: { c1: [ciRun({ runId: "ci_ab12" })] } });
    renderInSession(
      <ToolCard
        name="Bash"
        arguments={{ command }}
        output="omnigent ci run: NOT CONNECTED — x. Started CI run ci_ab12 (unit)"
        state="output-available"
      />,
    );
    expect(screen.getByTestId("ci-run-card")).toHaveAttribute("data-connected", "true");
  });

  it("shows a run the agent typed into a terminal", () => {
    useCiRunsStore.setState({ byConversation: { c1: [ciRun({ failed: 1 })] } });
    renderInSession(
      <ToolCard
        name="sys_terminal_send"
        arguments={{ terminal: "zsh", session: "ci", text: command }}
        output="{}"
        state="output-available"
      />,
    );
    expect(screen.getByTestId("ci-run-card")).toHaveTextContent("1failed");
  });

  it("leaves other shell rows alone", () => {
    renderInSession(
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
