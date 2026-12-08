// Unit tests for the `pending_approvals` wire boundary (ADR-0012 AC-AAP-040):
// tool calls the approval policy escalated to project member bots
// (`pending_bot`). The chat renders them as a passive status strip, never an
// ApprovalCard, so the parse must be exact about ids/tool/rule and tolerant of
// old servers that omit the field entirely.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getSession, getSessionSlim } from "./sessionsApi";

function mockJsonResponse(body: unknown): Response {
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

/** One escalation row as `approval_gate.escalation_payload` builds it. */
function escalationWire(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    elicitation_id: "elicit_claude_a1b2",
    session_id: "conv_abc",
    project_id: "proj_1",
    risk_class: "R2",
    rule_id: "r2.network",
    tool_name: "Bash",
    args_summary: { command: "curl https://example.com/health" },
    status: "pending_bot",
    created_at: 1765150000,
    deadline_at: 1765150900,
    resolve: { method: "POST", path: "/v1/sessions/conv_abc/elicitations/.../resolve" },
    ...overrides,
  };
}

function snapshotWire(extra: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: "conv_abc",
    agent_id: "agent_xyz",
    status: "waiting",
    created_at: 0,
    items: [],
    ...extra,
  };
}

describe("pendingApprovals parsing", () => {
  it("parses escalation rows into camelCase PendingApproval on getSession", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse(
        snapshotWire({
          pending_approvals: [
            escalationWire(),
            escalationWire({
              elicitation_id: "elicit_claude_c3d4",
              tool_name: "WebFetch",
              risk_class: "R2",
              rule_id: "r2.unresolved_expansion",
              created_at: 1765150100,
              deadline_at: 1765151000,
            }),
          ],
        }),
      ),
    );
    const session = await getSession("conv_abc");
    expect(session.pendingApprovals).toEqual([
      {
        elicitationId: "elicit_claude_a1b2",
        toolName: "Bash",
        riskClass: "R2",
        ruleId: "r2.network",
        createdAt: 1765150000,
        expiresAt: 1765150900,
      },
      {
        elicitationId: "elicit_claude_c3d4",
        toolName: "WebFetch",
        riskClass: "R2",
        ruleId: "r2.unresolved_expansion",
        createdAt: 1765150100,
        expiresAt: 1765151000,
      },
    ]);
  });

  it("reads an empty list as no escalations", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse(snapshotWire({ pending_approvals: [] })));
    expect((await getSession("conv_abc")).pendingApprovals).toEqual([]);
  });

  it("defaults to [] on an old server without the field", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse(snapshotWire()));
    expect((await getSession("conv_abc")).pendingApprovals).toEqual([]);
  });

  it("parses the same field on the slim snapshot the chat binds from", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse(snapshotWire({ pending_approvals: [escalationWire()] })),
    );
    const session = await getSessionSlim("conv_abc");
    expect(fetchMock.mock.calls[0][0]).toContain("/v1/sessions/conv_abc?");
    expect(session.pendingApprovals).toEqual([
      {
        elicitationId: "elicit_claude_a1b2",
        toolName: "Bash",
        riskClass: "R2",
        ruleId: "r2.network",
        createdAt: 1765150000,
        expiresAt: 1765150900,
      },
    ]);
  });

  it("skips malformed entries instead of breaking the snapshot", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse(
        snapshotWire({
          pending_approvals: [
            null,
            { tool_name: "Bash", rule_id: "r2.network" }, // no id: cannot be keyed
            escalationWire({ elicitation_id: "" }),
            escalationWire({ elicitation_id: "elicit_ok" }),
          ],
        }),
      ),
    );
    const session = await getSession("conv_abc");
    expect(session.pendingApprovals?.map((a) => a.elicitationId)).toEqual(["elicit_ok"]);
  });
});
