// Store tests for the snapshot-owned bot-escalation list (ADR-0012
// AC-AAP-040): `pendingApprovals` is kept per conversation and REPLACED on
// every snapshot load/refresh, so an escalation answered by a project bot
// disappears on the next refresh (or reload) without any owner interaction.

import type * as IdentityModule from "@/lib/identity";
import { describe, expect, it, vi } from "vitest";
import { handleSessionEvent, useChatStore } from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";
import { fetchMock, seedPendingApprovals, seedSession, tick } from "./chatStore.testHarness";

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
    subscribeIdentity: vi.fn(actual.subscribeIdentity),
  };
});

/** One `approval_gate.escalation_payload` row on the wire. */
function escalationRow(id: string, toolName = "Bash"): Record<string, unknown> {
  return {
    elicitation_id: id,
    session_id: "conv_bot",
    project_id: "proj_1",
    risk_class: "R2",
    rule_id: "r2.network",
    tool_name: toolName,
    args_summary: { command: "curl https://example.com/health" },
    status: "pending_bot",
    created_at: 1765150000,
    deadline_at: 1765150900,
  };
}

describe("chatStore — pendingApprovals (bot escalations)", () => {
  it("hydrates the list from the snapshot on bind", async () => {
    seedSession("conv_bot", []);
    seedPendingApprovals("conv_bot", [
      escalationRow("elicit_a"),
      escalationRow("elicit_b", "WebFetch"),
    ]);
    await useChatStore.getState().switchTo("conv_bot");

    expect(useChatStore.getState().pendingApprovals).toEqual([
      {
        elicitationId: "elicit_a",
        toolName: "Bash",
        riskClass: "R2",
        ruleId: "r2.network",
        createdAt: 1765150000,
        expiresAt: 1765150900,
      },
      {
        elicitationId: "elicit_b",
        toolName: "WebFetch",
        riskClass: "R2",
        ruleId: "r2.network",
        createdAt: 1765150000,
        expiresAt: 1765150900,
      },
    ]);
    // Per-conversation, not app-global: the entry holds it too.
    expect(conversationRegistry.peek("conv_bot")?.getState().pendingApprovals).toHaveLength(2);
  });

  it("defaults to [] when the server omits the field (old server)", async () => {
    seedSession("conv_bot", []);
    await useChatStore.getState().switchTo("conv_bot");
    expect(useChatStore.getState().pendingApprovals).toEqual([]);
  });

  it("replaces the list on a snapshot refresh after the bot answered", async () => {
    seedSession("conv_bot", []);
    seedPendingApprovals("conv_bot", [escalationRow("elicit_a")]);
    await useChatStore.getState().switchTo("conv_bot");
    expect(useChatStore.getState().pendingApprovals).toHaveLength(1);

    // The bot answered: the server's waiting set is empty now.
    seedPendingApprovals("conv_bot", []);
    await useChatStore.getState().refreshSessionState("conv_bot");
    expect(useChatStore.getState().pendingApprovals).toEqual([]);
  });

  it("keeps escalations per session across a switch", async () => {
    seedSession("conv_bot", []);
    seedSession("conv_plain", []);
    seedPendingApprovals("conv_bot", [escalationRow("elicit_a")]);
    await useChatStore.getState().switchTo("conv_bot");
    await useChatStore.getState().switchTo("conv_plain");
    expect(useChatStore.getState().pendingApprovals).toEqual([]);

    await useChatStore.getState().switchTo("conv_bot");
    expect(useChatStore.getState().pendingApprovals.map((a) => a.elicitationId)).toEqual([
      "elicit_a",
    ]);
  });

  it("drops a resolved escalation live and re-adds nothing on a stale refresh", async () => {
    seedSession("conv_bot", []);
    seedPendingApprovals("conv_bot", [escalationRow("elicit_a"), escalationRow("elicit_b")]);
    await useChatStore.getState().switchTo("conv_bot");

    handleSessionEvent({
      type: "elicitation_resolved",
      elicitationId: "elicit_a",
      action: "accept",
    });
    expect(useChatStore.getState().pendingApprovals.map((a) => a.elicitationId)).toEqual([
      "elicit_b",
    ]);

    // The visibility reconcile fetches a fresh snapshot; the answered row
    // stays gone and the still-waiting one survives.
    seedPendingApprovals("conv_bot", [escalationRow("elicit_b")]);
    fetchMock.mockClear();
    document.dispatchEvent(new Event("visibilitychange"));
    await tick();
    await vi.waitFor(() => {
      expect(useChatStore.getState().pendingApprovals.map((a) => a.elicitationId)).toEqual([
        "elicit_b",
      ]);
    });
  });
});
