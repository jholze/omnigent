import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentAccount } from "@/lib/agentAccountsApi";
import { authenticatedFetch } from "@/lib/identity";

import { SettingsAgentAccountsSection } from "./SettingsAgentAccountsSection";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

const PROJECTS = [
  { id: "proj_a", name: "Alpha" },
  { id: "proj_b", name: "Beta" },
  { id: "proj_shared", name: "Someone else's", shared: true },
];
const account = (handle: string, project_ids: string[] | null): AgentAccount => ({
  id: `acct_${handle}`,
  display_name: `Bot ${handle}`,
  handle,
  project_ids,
});

let accounts: AgentAccount[];
/** Every write the page sent, as method, path and parsed body. */
let writes: { method: string; path: string; body: unknown }[];
let refusal: { status: number; message: string } | null;

function answer(path: string, init?: RequestInit): Response {
  const method = init?.method ?? "GET";
  if (method === "GET") {
    if (path.startsWith("/v1/agent-accounts")) return Response.json(accounts);
    if (path.startsWith("/v1/projects")) return Response.json({ data: PROJECTS });
    throw new Error(`unexpected GET ${path}`);
  }
  const body = JSON.parse(String(init?.body)) as Partial<AgentAccount>;
  writes.push({ method, path, body });
  if (refusal) {
    return Response.json(
      { error: { code: "invalid_input", message: refusal.message } },
      { status: refusal.status },
    );
  }
  if (method === "PATCH") {
    const id = path.split("/").pop();
    accounts = accounts.map((item) =>
      item.id === id ? { ...item, project_ids: body.project_ids ?? null } : item,
    );
    return Response.json(accounts.find((item) => item.id === id));
  }
  const created = {
    ...account(body.handle!, body.project_ids ?? null),
    display_name: body.display_name!,
  };
  accounts = [...accounts, created];
  return Response.json(
    { account: created, token: "example-token", webhook_secret: "example-secret" },
    { status: 201 },
  );
}

beforeEach(() => {
  accounts = [account("scoped", ["proj_a"]), account("open", null), account("stranded", [])];
  writes = [];
  refusal = null;
  vi.mocked(authenticatedFetch).mockImplementation(async (path, init) =>
    answer(String(path), init),
  );
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

async function renderSection() {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MemoryRouter>
        <SettingsAgentAccountsSection />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByTestId("agent-account-scoped");
  await screen.findByRole("textbox", { name: "Handle" });
  await screen.findByRole("checkbox", { name: "Alpha" });
}
const row = (handle: string) => within(screen.getByTestId(`agent-account-${handle}`));
async function edit(handle: string) {
  await userEvent.click(row(handle).getByRole("button", { name: "Edit projects" }));
  return row(handle);
}

describe("agent account scopes", () => {
  it("shows each account's projects, full access, or no access as chips", async () => {
    await renderSection();
    expect(row("scoped").getByText("Alpha")).toBeVisible();
    expect(row("open").getByText("Full owner access")).toBeVisible();
    expect(row("stranded").getByText(/^No access/)).toBeVisible();
  });

  it("offers only the owner's own projects, in rows at least 44px high", async () => {
    await renderSection();
    const editor = await edit("scoped");
    expect(editor.getAllByRole("checkbox").map((box) => box.getAttribute("aria-label"))).toEqual([
      "Alpha",
      "Beta",
    ]);
    for (const box of editor.getAllByRole("checkbox")) {
      expect(box.closest("label")).toHaveClass("min-h-11");
    }
    expect(editor.getByRole("checkbox", { name: "Alpha" })).toBeChecked();
  });

  it("scrolls the opened picker into view", async () => {
    const scrolled = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
    await renderSection();
    expect(scrolled).not.toHaveBeenCalled();
    const editor = await edit("stranded");
    expect(scrolled).toHaveBeenCalledExactlyOnceWith({ block: "nearest" });
    expect(scrolled.mock.contexts[0]).toContainElement(
      editor.getByRole("button", { name: "Save" }),
    );
  });

  it("saves the selected projects and shows the new scope", async () => {
    await renderSection();
    const editor = await edit("scoped");
    await userEvent.click(editor.getByRole("checkbox", { name: "Beta" }));
    await userEvent.click(editor.getByRole("button", { name: "Save" }));
    expect(await row("scoped").findByText("Beta")).toBeVisible();
    expect(writes).toEqual([
      {
        method: "PATCH",
        path: "/v1/agent-accounts/acct_scoped",
        body: { project_ids: ["proj_a", "proj_b"] },
      },
    ]);
  });

  it("can't save an empty selection, and says how to lift the limit instead", async () => {
    await renderSection();
    const editor = await edit("scoped");
    await userEvent.click(editor.getByRole("checkbox", { name: "Alpha" }));
    expect(editor.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(editor.getByText(/Select at least one project to save/)).toBeVisible();
    expect(writes).toEqual([]);
  });

  it("returns an account to full access only after a separate confirmation", async () => {
    await renderSection();
    const editor = await edit("scoped");
    await userEvent.click(editor.getByRole("button", { name: "Remove scope (full owner access)" }));
    expect(writes).toEqual([]);
    expect(editor.getByRole("alert")).toHaveTextContent("reaches every project");
    await userEvent.click(editor.getByRole("button", { name: "Give full owner access" }));
    expect(await row("scoped").findByText("Full owner access")).toBeVisible();
    expect(writes.map((write) => write.body)).toEqual([{ project_ids: null }]);
  });

  it("offers no scope removal on an account that has none", async () => {
    await renderSection();
    const editor = await edit("open");
    expect(editor.queryByRole("button", { name: /Remove scope/ })).toBeNull();
  });

  it("keeps the selection and shows the server's reason when a save is refused", async () => {
    refusal = { status: 404, message: "project not found" };
    await renderSection();
    const editor = await edit("scoped");
    await userEvent.click(editor.getByRole("checkbox", { name: "Beta" }));
    await userEvent.click(editor.getByRole("button", { name: "Save" }));
    expect(await editor.findByText("project not found")).toBeVisible();
    expect(editor.getByRole("checkbox", { name: "Beta" })).toBeChecked();
  });
});

describe("creating an agent account", () => {
  async function fillForm() {
    await userEvent.type(screen.getByRole("textbox", { name: "Display name" }), "Release bot");
    await userEvent.type(screen.getByRole("textbox", { name: "Handle" }), "release-bot");
  }

  it("sends the chosen projects and shows the credentials until they are dismissed", async () => {
    await renderSection();
    await fillForm();
    await userEvent.click(screen.getByRole("checkbox", { name: "Beta" }));
    await userEvent.click(screen.getByRole("button", { name: "Create account" }));
    expect(await screen.findByRole("textbox", { name: "Token" })).toHaveValue("example-token");
    expect(screen.getByRole("textbox", { name: "Webhook secret" })).toHaveValue("example-secret");
    expect(writes).toEqual([
      {
        method: "POST",
        path: "/v1/agent-accounts",
        body: { display_name: "Release bot", handle: "release-bot", project_ids: ["proj_b"] },
      },
    ]);
    await waitFor(() => expect(row("release-bot").getByText("Beta")).toBeVisible());
    await userEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByDisplayValue("example-token")).toBeNull();
  });

  it("says that no selection means full access, and then sends no project list", async () => {
    await renderSection();
    await fillForm();
    expect(screen.getByText(/the account gets your full access/)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Create account" }));
    await screen.findByRole("textbox", { name: "Token" });
    expect(writes[0]!.body).toEqual({ display_name: "Release bot", handle: "release-bot" });
  });
});
