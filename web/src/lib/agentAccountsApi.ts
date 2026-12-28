// Typed client for `/v1/agent-accounts`: bot identities that act with their owner's rights,
// optionally limited to a list of the owner's projects.

import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

const BASE = "/v1/agent-accounts";

export interface AgentAccount {
  id: string;
  display_name: string;
  handle: string;
  /** Allowed project ids. `null` is unscoped; an empty list reaches no session. */
  project_ids: string[] | null;
}

/** A new account's credentials, which the server returns only this once. */
export interface AgentAccountIssued {
  account: AgentAccount;
  token: string;
  webhook_secret: string;
}

async function request<Result>(path: string, method: string, body?: unknown): Promise<Result> {
  const response = await authenticatedFetch(path, {
    method,
    ...(body === undefined
      ? {}
      : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as Result;
}

export function listAgentAccounts(): Promise<AgentAccount[]> {
  return request(BASE, "GET");
}

export function createAgentAccount(account: {
  display_name: string;
  handle: string;
  /** Omitted for an unscoped account; the server refuses an empty list. */
  project_ids?: string[];
}): Promise<AgentAccountIssued> {
  return request(BASE, "POST", account);
}

/** Replaces the allow-list; `null` returns the account to its owner's full access. */
export function setAgentAccountProjects(
  accountId: string,
  projectIds: string[] | null,
): Promise<AgentAccount> {
  return request(`${BASE}/${encodeURIComponent(accountId)}`, "PATCH", { project_ids: projectIds });
}
