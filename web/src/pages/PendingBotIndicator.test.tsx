// Render tests for the pending_bot status strip (ADR-0012 AC-AAP-040).
// The owner does not answer bot escalations, so the strip must be passive:
// role=status, no buttons, no approval-card chrome — and it must appear and
// clear with the store's snapshot-owned `pendingApprovals` list.

import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { PendingApproval } from "@/lib/types";
import { bindConversationForTest, handleSessionEvent, useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { PendingBotIndicator } from "./ChatIndicators";

const conversationId = "pending-bot-test-session";

function approval(overrides: Partial<PendingApproval> = {}): PendingApproval {
  return {
    elicitationId: "elicit_claude_a1b2",
    toolName: "Bash",
    riskClass: "R2",
    ruleId: "r2.network",
    createdAt: 1765150000,
    expiresAt: 1765150900,
    ...overrides,
  };
}

beforeEach(() => {
  bindConversationForTest(conversationId, { pendingApprovals: [] });
});

afterEach(() => {
  cleanup();
  conversationRegistry.clear();
  useChatStore.setState({ conversationId: null, pendingApprovals: [] });
});

describe("PendingBotIndicator", () => {
  it("renders nothing when no escalation is pending (empty list / old server)", () => {
    render(<PendingBotIndicator />);
    expect(screen.queryByTestId("pending-bot-indicator")).toBeNull();
    expect(screen.queryByTestId("pending-bot-item")).toBeNull();
  });

  it("shows a passive status strip with count, tool name and rule id per item", () => {
    useChatStore.setState({
      pendingApprovals: [
        approval(),
        approval({
          elicitationId: "elicit_claude_c3d4",
          toolName: "WebFetch",
          ruleId: "r2.unresolved_expansion",
        }),
      ],
    });
    render(<PendingBotIndicator />);

    const strip = screen.getByTestId("pending-bot-indicator");
    expect(strip).toHaveAttribute("role", "status");
    expect(strip).toHaveTextContent("Waiting for project bots");
    expect(strip).toHaveTextContent("2");

    const items = screen.getAllByTestId("pending-bot-item");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("Bash");
    expect(items[0]).toHaveTextContent("r2.network");
    expect(items[1]).toHaveTextContent("WebFetch");
    expect(items[1]).toHaveTextContent("r2.unresolved_expansion");

    // Not an approval card: no approve/deny affordance anywhere in the strip.
    expect(strip.querySelectorAll("button")).toHaveLength(0);
    expect(screen.queryByTestId("approval-card")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("clears when the snapshot refresh replaces the list with none", () => {
    useChatStore.setState({ pendingApprovals: [approval()] });
    render(<PendingBotIndicator />);
    expect(screen.getByTestId("pending-bot-indicator")).toBeInTheDocument();

    // What a snapshot load/refresh does after a bot answered: replace wholesale.
    act(() => {
      useChatStore.setState({ pendingApprovals: [] });
    });
    expect(screen.queryByTestId("pending-bot-indicator")).toBeNull();
    expect(screen.queryByTestId("pending-bot-item")).toBeNull();
  });

  it("drops the answered row live on elicitation_resolved, keeping the rest", () => {
    useChatStore.setState({
      pendingApprovals: [
        approval(),
        approval({ elicitationId: "elicit_claude_c3d4", toolName: "WebFetch" }),
      ],
    });
    render(<PendingBotIndicator />);
    expect(screen.getAllByTestId("pending-bot-item")).toHaveLength(2);

    act(() => {
      handleSessionEvent({
        type: "elicitation_resolved",
        elicitationId: "elicit_claude_a1b2",
        action: "decline",
      });
    });
    const items = screen.getAllByTestId("pending-bot-item");
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent("WebFetch");
    expect(screen.getByTestId("pending-bot-indicator")).toHaveTextContent("1");

    // A resolve for an id that is not a bot escalation (an ordinary owner
    // card) must leave the strip untouched.
    act(() => {
      handleSessionEvent({
        type: "elicitation_resolved",
        elicitationId: "elicit_owner_card",
        action: "accept",
      });
    });
    expect(screen.getAllByTestId("pending-bot-item")).toHaveLength(1);
  });
});
