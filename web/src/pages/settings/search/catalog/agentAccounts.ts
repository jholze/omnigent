import { settingsEntry } from "./types";

/** The project picker: one checkbox per row, named by its project, which is never searchable. */
const PROJECTS_REGION = { rowActions: { project: { dataName: true } } } as const;

export const AGENT_ACCOUNTS_LIST_ENTRY = settingsEntry({
  id: "agent-accounts-list",
  section: "agent-accounts",
  label: "Your agent accounts",
  description:
    "Bots that act for you over MCP, and which of your projects each one can reach. An account without a project list has your full access.",
  keywords: ["agent account", "bot", "mcp", "token", "scope", "project access", "allow-list"],
  regions: {
    accounts: {
      rowActions: {
        edit: "Edit projects",
        cancel: "Cancel",
        save: "Save",
        removeScope: "Remove scope (full owner access)",
        keepScope: "Keep scope",
        confirmRemoveScope: "Give full owner access",
      },
    },
    // Inside an account's row while its projects are edited.
    projects: PROJECTS_REGION,
  },
});

export const AGENT_ACCOUNT_CREATE_ENTRY = settingsEntry({
  id: "agent-account-create",
  section: "agent-accounts",
  label: "New agent account",
  description:
    "Create a bot's account and choose the projects it can reach. Its token and webhook secret are shown once.",
  keywords: ["create", "bot", "mcp", "token", "webhook secret", "scope", "project"],
  parts: {
    name: "Display name",
    handle: "Handle",
    create: "Create account",
    token: "Token",
    copyToken: "Copy token",
    secret: "Webhook secret",
    copySecret: "Copy webhook secret",
    done: "Done",
  },
  // The form, then the new account's credentials in its place.
  presence: {
    name: { states: ["editing"] },
    handle: { states: ["editing"] },
    create: { states: ["editing"] },
    token: { states: ["account created"] },
    copyToken: { states: ["account created"] },
    secret: { states: ["account created"] },
    copySecret: { states: ["account created"] },
    done: { states: ["account created"] },
  },
  regions: { projects: PROJECTS_REGION },
  focus: "name",
});

export const AGENT_ACCOUNT_SETTINGS = [
  AGENT_ACCOUNTS_LIST_ENTRY,
  AGENT_ACCOUNT_CREATE_ENTRY,
] as const;
