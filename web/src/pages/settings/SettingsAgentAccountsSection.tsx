// Settings › Agent accounts: create a bot's account, and choose which of the owner's projects
// it can reach. The token and webhook secret live only in this page's state until dismissed.

import { type FormEvent, useEffect, useId, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckIcon, CopyIcon, TriangleAlertIcon } from "lucide-react";

import { SettingsGroup } from "@/components/SettingsGroup";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  type AgentAccount,
  type AgentAccountIssued,
  createAgentAccount,
  listAgentAccounts,
  setAgentAccountProjects,
} from "@/lib/agentAccountsApi";
import { copyText } from "@/lib/clipboard";
import { listProjects, type Project } from "@/lib/projectsApi";

import {
  AGENT_ACCOUNT_CREATE_ENTRY,
  AGENT_ACCOUNTS_LIST_ENTRY,
} from "./search/catalog/agentAccounts";
import { SettingsItem } from "./search/SettingsItem";
import { settingsControlProps } from "./search/settingsControl";
import { SettingsDataRegion } from "./search/settingsOwnership";

const ACCOUNTS_KEY = ["agent-accounts"] as const;
const PROJECTS_KEY = ["agent-accounts", "projects"] as const;
const HANDLE_PATTERN = "[a-z0-9][a-z0-9-]{1,39}";

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong. Try again.";
}

function ErrorText({ children }: { children: string }) {
  return (
    <p role="alert" className="text-sm text-destructive">
      {children}
    </p>
  );
}

/** Only the owner's own projects: a project shared with them can't be on an allow-list. */
function useOwnProjects() {
  return useQuery({
    queryKey: PROJECTS_KEY,
    queryFn: async () => (await listProjects()).filter((project) => project.shared !== true),
  });
}

/** The account's reach as chips: its projects, everything, or nothing. */
function AccessChips({ account, projects }: { account: AgentAccount; projects: Project[] }) {
  if (account.project_ids === null) return <Badge variant="outline">Full owner access</Badge>;
  if (account.project_ids.length === 0) {
    // Red text on the destructive badge's red tint is too faint in dark themes.
    return (
      <Badge variant="outline" className="border-destructive">
        <TriangleAlertIcon className="text-destructive" />
        No access: its projects were deleted
      </Badge>
    );
  }
  const names = new Map(projects.map((project) => [project.id, project.name]));
  return account.project_ids.map((id) => (
    <Badge key={id} variant="secondary" className="max-w-full">
      <span className="truncate">{names.get(id) ?? "Unknown project"}</span>
    </Badge>
  ));
}

const PROJECT_LIST_CLASS = "max-h-[40dvh] overflow-y-auto rounded-md border border-border";

/** One project of a picker: a checkbox row tall enough to tap. */
function ProjectOption({
  project,
  selected,
  onChange,
  disabled,
}: {
  project: Project;
  selected: ReadonlySet<string>;
  onChange: (selected: ReadonlySet<string>) => void;
  disabled: boolean;
}) {
  const toggle = (checked: boolean) => {
    const next = new Set(selected);
    if (checked) next.add(project.id);
    else next.delete(project.id);
    onChange(next);
  };
  return (
    <label
      data-settings-region-row
      className="flex min-h-11 cursor-pointer items-center gap-3 px-3 hover:bg-muted"
    >
      <Checkbox
        data-settings-row-action="project"
        aria-label={project.name}
        checked={selected.has(project.id)}
        onCheckedChange={(checked) => toggle(checked === true)}
        disabled={disabled}
      />
      <span className="min-w-0 truncate">{project.name}</span>
    </label>
  );
}

function NoProjects() {
  return <p className="text-sm text-muted-foreground">You have no projects yet.</p>;
}

/** An account's allow-list, edited in its row. Lifting the limit takes a second, explicit step. */
function ProjectsEditor({
  account,
  projects,
  onClose,
}: {
  account: AgentAccount;
  projects: Project[];
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<ReadonlySet<string>>(
    // Only ids the picker shows, so no hidden one is saved.
    () => new Set(projects.map(({ id }) => id).filter((id) => account.project_ids?.includes(id))),
  );
  const [confirmingRemoval, setConfirmingRemoval] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const scoped = account.project_ids !== null;

  const editorRef = useRef<HTMLDivElement>(null);
  // Opened from a row low on a phone screen, it would otherwise start below the fold.
  useEffect(() => {
    editorRef.current?.scrollIntoView({ block: "nearest" });
  }, []);

  async function save(projectIds: string[] | null) {
    setPending(true);
    setError(null);
    try {
      const updated = await setAgentAccountProjects(account.id, projectIds);
      queryClient.setQueryData<AgentAccount[]>(ACCOUNTS_KEY, (accounts) =>
        accounts?.map((item) => (item.id === updated.id ? updated : item)),
      );
      onClose();
    } catch (failure) {
      setError(errorText(failure));
      setPending(false);
    }
  }

  if (confirmingRemoval) {
    return (
      <div className="flex w-full flex-col gap-3">
        <p role="alert">
          Without a scope, {account.display_name} reaches every project, session and host you own,
          starting with its next request.
        </p>
        {error && <ErrorText>{error}</ErrorText>}
        <div className="flex flex-wrap justify-end gap-2">
          <Button
            data-settings-row-action="keepScope"
            variant="ghost"
            className="max-md:min-h-11"
            onClick={() => setConfirmingRemoval(false)}
            disabled={pending}
          >
            Keep scope
          </Button>
          <Button
            data-settings-row-action="confirmRemoveScope"
            variant="destructive"
            // The variant's red on its red tint is too faint in dark themes.
            className="text-foreground max-md:min-h-11"
            onClick={() => void save(null)}
            loading={pending}
          >
            Give full owner access
          </Button>
        </div>
      </div>
    );
  }
  return (
    <div ref={editorRef} className="flex w-full scroll-my-4 flex-col gap-3">
      {projects.length === 0 ? (
        <NoProjects />
      ) : (
        <SettingsDataRegion
          entry={AGENT_ACCOUNTS_LIST_ENTRY}
          region="projects"
          className={PROJECT_LIST_CLASS}
        >
          {projects.map((project) => (
            <ProjectOption
              key={project.id}
              project={project}
              selected={selected}
              onChange={setSelected}
              disabled={pending}
            />
          ))}
        </SettingsDataRegion>
      )}
      {selected.size === 0 && (
        <p className="text-sm text-muted-foreground">
          {scoped
            ? "Select at least one project to save. To lift the limit, remove the scope."
            : "This account has your full access. Select at least one project to limit it."}
        </p>
      )}
      {error && <ErrorText>{error}</ErrorText>}
      <div className="flex flex-wrap justify-end gap-2">
        {scoped && (
          <Button
            data-settings-row-action="removeScope"
            variant="ghost"
            className="mr-auto max-md:min-h-11"
            onClick={() => setConfirmingRemoval(true)}
            disabled={pending}
          >
            Remove scope (full owner access)
          </Button>
        )}
        <Button
          data-settings-row-action="cancel"
          variant="ghost"
          className="max-md:min-h-11"
          onClick={onClose}
          disabled={pending}
        >
          Cancel
        </Button>
        <Button
          data-settings-row-action="save"
          className="max-md:min-h-11"
          onClick={() => void save([...selected])}
          disabled={selected.size === 0}
          loading={pending}
        >
          Save
        </Button>
      </div>
    </div>
  );
}

/** A credential shown once: selectable, with a copy button that confirms. */
function CredentialField({
  part,
  copyPart,
  value,
}: {
  part: "token" | "secret";
  copyPart: "copyToken" | "copySecret";
  value: string;
}) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="flex items-center gap-2">
      <Input
        {...settingsControlProps(AGENT_ACCOUNT_CREATE_ENTRY, part)}
        value={value}
        readOnly
        className="font-mono text-sm"
        onFocus={(event) => event.currentTarget.select()}
      />
      <Button
        {...settingsControlProps(AGENT_ACCOUNT_CREATE_ENTRY, copyPart)}
        variant="outline"
        size="icon"
        onClick={() =>
          void copyText(value).then(
            () => setCopied(true),
            // The field stays selectable without clipboard access.
            () => setCopied(false),
          )
        }
      >
        {copied ? <CheckIcon /> : <CopyIcon />}
      </Button>
    </div>
  );
}

function IssuedCredentials({ issued, onDone }: { issued: AgentAccountIssued; onDone: () => void }) {
  return (
    <div className="flex flex-col gap-3">
      <p>
        Copy the credentials of {issued.account.display_name} now. They are shown only this once.
      </p>
      <CredentialField part="token" copyPart="copyToken" value={issued.token} />
      <CredentialField part="secret" copyPart="copySecret" value={issued.webhook_secret} />
      <div>
        <Button {...settingsControlProps(AGENT_ACCOUNT_CREATE_ENTRY, "done")} onClick={onDone}>
          Done
        </Button>
      </div>
    </div>
  );
}

function CreateAccountForm({ projects }: { projects: Project[] | undefined }) {
  const queryClient = useQueryClient();
  const formId = useId();
  const [displayName, setDisplayName] = useState("");
  const [handle, setHandle] = useState("");
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [issued, setIssued] = useState<AgentAccountIssued | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setPending(true);
    setError(null);
    try {
      const created = await createAgentAccount({
        display_name: displayName.trim(),
        handle,
        ...(selected.size > 0 ? { project_ids: [...selected] } : {}),
      });
      void queryClient.invalidateQueries({ queryKey: ACCOUNTS_KEY, exact: true });
      setIssued(created);
      setDisplayName("");
      setHandle("");
      setSelected(new Set());
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setPending(false);
    }
  }

  if (issued) return <IssuedCredentials issued={issued} onDone={() => setIssued(null)} />;
  return (
    <div className="flex flex-col gap-3">
      <form id={formId} className="flex flex-col gap-3" onSubmit={(event) => void create(event)}>
        <label className="flex flex-col gap-1">
          Display name
          <Input
            {...settingsControlProps(AGENT_ACCOUNT_CREATE_ENTRY, "name")}
            value={displayName}
            onChange={(event) => setDisplayName(event.target.value)}
            maxLength={40}
            autoComplete="off"
            required
          />
        </label>
        <label className="flex flex-col gap-1">
          Handle
          <Input
            {...settingsControlProps(AGENT_ACCOUNT_CREATE_ENTRY, "handle")}
            value={handle}
            onChange={(event) => setHandle(event.target.value)}
            pattern={HANDLE_PATTERN}
            placeholder="release-bot"
            autoCapitalize="none"
            autoComplete="off"
            spellCheck={false}
            required
          />
          <span className="text-sm text-muted-foreground">
            2 to 40 lowercase letters, digits or hyphens.
          </span>
        </label>
      </form>
      <div className="flex flex-col gap-1">
        Projects
        {projects?.length === 0 && <NoProjects />}
        {projects && projects.length > 0 && (
          <SettingsDataRegion
            entry={AGENT_ACCOUNT_CREATE_ENTRY}
            region="projects"
            className={PROJECT_LIST_CLASS}
          >
            {projects.map((project) => (
              <ProjectOption
                key={project.id}
                project={project}
                selected={selected}
                onChange={setSelected}
                disabled={pending}
              />
            ))}
          </SettingsDataRegion>
        )}
        <span className="text-sm text-muted-foreground">
          {selected.size === 0
            ? "No project selected: the account gets your full access."
            : "The account reaches only sessions in the selected projects."}
        </span>
      </div>
      {error && <ErrorText>{error}</ErrorText>}
      <div>
        <Button
          {...settingsControlProps(AGENT_ACCOUNT_CREATE_ENTRY, "create")}
          type="submit"
          form={formId}
          // Without its projects the form would offer only full access.
          disabled={!projects}
          loading={pending}
        >
          Create account
        </Button>
      </div>
    </div>
  );
}

export function SettingsAgentAccountsSection() {
  const accounts = useQuery({ queryKey: ACCOUNTS_KEY, queryFn: listAgentAccounts });
  const projects = useOwnProjects();
  const [editing, setEditing] = useState<string | null>(null);
  const loadError = accounts.error ?? projects.error;

  return (
    <section>
      <h1 className="text-2xl font-medium">Agent accounts</h1>
      <p className="mt-1 text-sm text-muted-foreground">{AGENT_ACCOUNTS_LIST_ENTRY.description}</p>
      <div className="mt-6 flex flex-col gap-6">
        {loadError && <ErrorText>{errorText(loadError)}</ErrorText>}
        <SettingsItem entry={AGENT_ACCOUNTS_LIST_ENTRY}>
          <SettingsGroup title={AGENT_ACCOUNTS_LIST_ENTRY.label}>
            {accounts.data?.length === 0 && (
              <p className="text-muted-foreground">No agent accounts yet.</p>
            )}
            <SettingsDataRegion entry={AGENT_ACCOUNTS_LIST_ENTRY} region="accounts">
              <ul className="flex flex-col gap-4">
                {accounts.data?.map((account) => (
                  <li
                    key={account.id}
                    className="flex flex-wrap items-center gap-2"
                    data-testid={`agent-account-${account.handle}`}
                  >
                    <span className="min-w-0 font-medium break-words">{account.display_name}</span>
                    <span className="text-muted-foreground">@{account.handle}</span>
                    {projects.data && <AccessChips account={account} projects={projects.data} />}
                    {editing === account.id && projects.data ? (
                      <ProjectsEditor
                        account={account}
                        projects={projects.data}
                        onClose={() => setEditing(null)}
                      />
                    ) : (
                      <Button
                        data-settings-row-action="edit"
                        variant="outline"
                        className="ml-auto max-md:min-h-11"
                        disabled={!projects.data}
                        onClick={() => setEditing(account.id)}
                      >
                        Edit projects
                      </Button>
                    )}
                  </li>
                ))}
              </ul>
            </SettingsDataRegion>
          </SettingsGroup>
        </SettingsItem>
        <SettingsItem entry={AGENT_ACCOUNT_CREATE_ENTRY}>
          <SettingsGroup title={AGENT_ACCOUNT_CREATE_ENTRY.label}>
            <CreateAccountForm projects={projects.data} />
          </SettingsGroup>
        </SettingsItem>
      </div>
    </section>
  );
}
