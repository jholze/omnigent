import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import type { CiOverviewEntry } from "@/lib/ciStatus";
import { authenticatedFetch } from "@/lib/identity";
import {
  CI_NOW,
  ciCheck,
  ciCommit,
  ciOverview,
  NEW_SHA,
  OLD_SHA,
  PR_URL,
  sessionCi,
} from "@/test/ciStatusFixtures";
import { CiSessionBadge, CiSidebarIndicator } from "./CiOverview";
import { CiPushCard } from "./CiPushCard";
import { CiStrip, useCiStrip } from "./CiStrip";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  authenticatedFetch: vi.fn(),
}));
const fetchMock = vi.mocked(authenticatedFetch);

let answers: Record<string, unknown>;
beforeEach(() => {
  answers = {};
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (input) => {
    const path = String(input);
    const key = Object.keys(answers).find((suffix) => path.split("?")[0]!.endsWith(suffix));
    return key === undefined
      ? new Response("{}", { status: 404 })
      : new Response(JSON.stringify(answers[key]));
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const FEATURE_ON = { features: { ci_status: true } } as unknown as ServerInfo;
const FEATURE_OFF = { features: { ci_status: false } } as unknown as ServerInfo;

function wrap(children: ReactNode, enabled = true) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <CapabilitiesContext.Provider value={enabled ? FEATURE_ON : FEATURE_OFF}>
        <ConversationScopeContext.Provider value="s1">
          <MemoryRouter>{children}</MemoryRouter>
        </ConversationScopeContext.Provider>
      </CapabilitiesContext.Provider>
    </QueryClientProvider>
  );
}

function PinnedStrip() {
  const strip = useCiStrip("s1");
  return strip ? <CiStrip conversationId="s1" {...strip} /> : <p>no strip</p>;
}

const FAILED = ciCheck({ id: 5, name: "Tests", state: "failed", failed_step: "Run pytest" });
const RUNNING = ciCheck({ id: 6, name: "Web", state: "running", completed_at: null });

describe("while the feature is off", () => {
  it("asks for nothing and shows nothing", () => {
    render(
      wrap(
        <>
          <PinnedStrip />
          <CiSidebarIndicator />
          <CiSessionBadge pullRequest={{ url: PR_URL, state: "OPEN" }} />
          <CiPushCard command="git push" output="   1111111..bbbbbbb  f -> f" />
        </>,
        false,
      ),
    );
    expect(document.body).toHaveTextContent(/^no strip$/);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("hides the strip and slows down once the server refuses", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers["/github/ci"] = sessionCi([ciCommit([RUNNING])]);
    render(wrap(<PinnedStrip />));
    await waitFor(() => expect(screen.queryByText("no strip")).not.toBeInTheDocument());
    answers = {};
    await act(() => vi.advanceTimersByTimeAsync(21_000));
    expect(screen.getByText("no strip")).toBeInTheDocument();
    const asked = fetchMock.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(fetchMock).toHaveBeenCalledTimes(asked);
  });
});

describe("CiStrip", () => {
  it("names the workflow and each job in words, with timing and a link to the run", async () => {
    answers["/github/ci"] = sessionCi([
      ciCommit([ciCheck(), FAILED, RUNNING], { state: "failed", expected_at: CI_NOW + 228 }),
    ]);
    render(wrap(<PinnedStrip />));

    const strip = await screen.findByTestId("ci-strip");
    expect(within(strip).getByTestId("ci-overall")).toHaveTextContent("Red");
    expect(screen.getAllByTestId("ci-strip-job").map((job) => job.textContent)).toEqual([
      "TestsFailed",
      "WebRunning",
      "LintPassed",
    ]);
    expect(strip).toHaveTextContent("6m12s / ~10m00s");
    const run = within(strip).getByRole("link", { name: "Run of CI (opens in a new tab)" });
    expect(run).toHaveAttribute("target", "_blank");
    expect(within(strip).getByRole("status")).toHaveTextContent("CI Red");
  });

  it("shows no strip for a session without runs", async () => {
    answers["/github/ci"] = sessionCi([], { pr: null });
    render(wrap(<PinnedStrip />));
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(screen.queryByTestId("ci-strip")).toBeNull();
  });

  it("says it is stale, since when, and stops the spinner", async () => {
    answers["/github/ci"] = sessionCi([ciCommit([RUNNING], { state: "running" })], {
      updated_at: Date.UTC(2026, 11, 1, 12, 5) / 1000,
      server_time: Date.UTC(2026, 11, 1, 12, 7) / 1000,
      error: { reason: "github_unreachable", retry_at: null },
    });
    render(wrap(<PinnedStrip />));

    const strip = await screen.findByTestId("ci-strip");
    expect(strip).toHaveAttribute("data-stale", "true");
    expect(screen.getByTestId("ci-freshness")).toHaveTextContent(
      "Stale · GitHub unreachable · as of 13:05",
    );
    expect(strip.querySelector('[class*="animate-spin"]')).toBeNull();
  });

  it("turns stale on its own when no answer comes any more", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers["/github/ci"] = sessionCi([ciCommit([RUNNING], { state: "running" })]);
    render(wrap(<PinnedStrip />));
    const strip = await screen.findByTestId("ci-strip");
    expect(strip).toHaveAttribute("data-stale", "false");

    fetchMock.mockRejectedValue(new Error("offline"));
    await act(() => vi.advanceTimersByTimeAsync(70_000));
    expect(strip).toHaveAttribute("data-stale", "true");
  });

  it("shows a failure within 30 seconds of it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers["/github/ci"] = sessionCi([ciCommit([RUNNING], { state: "running" })]);
    render(wrap(<PinnedStrip />));
    expect(await screen.findByTestId("ci-overall")).toHaveTextContent("Running");

    answers["/github/ci"] = sessionCi([ciCommit([FAILED], { state: "failed" })]);
    await act(() => vi.advanceTimersByTimeAsync(21_000));
    expect(screen.getByTestId("ci-overall")).toHaveTextContent("Red");
  });

  it("says when the newest commit has no run yet", async () => {
    answers["/github/ci"] = sessionCi([
      ciCommit([ciCheck()], { sha: OLD_SHA, superseded_by: NEW_SHA }),
    ]);
    render(wrap(<PinnedStrip />));
    expect(await screen.findByTestId("ci-strip")).toHaveTextContent(
      "older commit, no run yet for bbbbbbb",
    );
  });

  it("offers no log for a check that waits for a runner", async () => {
    const waiting = ciCheck({
      state: "queued",
      runner: null,
      started_at: null,
      completed_at: null,
    });
    answers["/github/ci"] = sessionCi([ciCommit([waiting], { state: "queued" })]);
    render(wrap(<PinnedStrip />));
    await userEvent.click(await screen.findByRole("button", { name: "Show CI details" }));
    const row = screen.getByTestId("ci-check");
    expect(row).toHaveTextContent("waiting for a runner");
    expect(within(row).queryByRole("link")).toBeNull();
  });

  it("lists who ran each check and reads a failed one's log only when asked", async () => {
    answers["/github/ci"] = sessionCi([
      ciCommit([FAILED, ciCheck({ id: 8, name: "E2E", required: false })], { state: "failed" }),
    ]);
    answers["/jobs/5/log"] = { step: "Run pytest", lines: ["E assert 1 == 2", "exit code 1"] };
    render(wrap(<PinnedStrip />));
    await userEvent.click(await screen.findByRole("button", { name: "Show CI details" }));

    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent("CI");
    const [failed, e2e] = screen.getAllByTestId("ci-check");
    expect(failed).toHaveTextContent("Testsrequiredrunner-11m00sLog");
    expect(e2e).toHaveTextContent("non-blocking");
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await userEvent.click(within(failed!).getByRole("button", { name: "Failed step: Run pytest" }));
    expect(await screen.findByTestId("ci-log-excerpt")).toHaveTextContent(
      "E assert 1 == 2 exit code 1",
    );
  });
});

describe("CiPushCard", () => {
  const push = (sha: string) =>
    `To github.com:example-org/example-repo.git\n   1111111..${sha}  f -> f`;

  it("freezes a finished commit and says what replaced it", async () => {
    answers["/github/ci"] = sessionCi([
      ciCommit([RUNNING], { state: "running" }),
      ciCommit([FAILED], { sha: OLD_SHA, superseded_by: NEW_SHA, state: "failed" }),
    ]);
    render(
      wrap(
        <>
          <CiPushCard command="git push" output={push("aaaaaaa")} />
          <CiPushCard command="git push" output={push("bbbbbbb")} />
        </>,
      ),
    );
    await waitFor(() => expect(screen.getAllByTestId("ci-push-card")).toHaveLength(2));
    const [old, current] = screen.getAllByTestId("ci-push-card");
    expect(old).toHaveTextContent("Red");
    expect(old).toHaveTextContent("5m12s");
    expect(old).toHaveTextContent("superseded by bbbbbbb");
    expect(current).toHaveTextContent("Running");
    expect(current).not.toHaveTextContent("superseded");
    // Both cards share the session's one read.
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("keeps the card of gh pr create on the commit it opened with", async () => {
    const ci = sessionCi([
      ciCommit([RUNNING], { state: "running" }),
      ciCommit([ciCheck()], { sha: OLD_SHA, superseded_by: NEW_SHA }),
    ]);
    answers["/github/ci"] = { ...ci, pr: { ...ci.pr!, opened_sha: OLD_SHA } };
    const output = `To x\n * [new branch]      feature -> feature\n${PR_URL}`;
    render(
      wrap(<CiPushCard command="git push -u origin feature && gh pr create" output={output} />),
    );
    const card = await screen.findByTestId("ci-push-card");
    expect(card).toHaveTextContent("aaaaaaa");
    expect(card).toHaveTextContent("superseded by bbbbbbb");
  });

  it("says that a fresh push has no run yet", async () => {
    answers["/github/ci"] = sessionCi([ciCommit([ciCheck()])]);
    const output = "   1111111..ccccccc  feature -> feature";
    render(wrap(<CiPushCard command="git push" output={output} />));
    expect(await screen.findByText("No CI run started yet")).toBeInTheDocument();
  });

  it("links to GitHub for a commit the session's CI doesn't list", async () => {
    answers["/github/ci"] = sessionCi([ciCommit([ciCheck()])]);
    render(wrap(<CiPushCard command="git push" output={push("ccccccc")} />));
    expect(await screen.findByRole("link")).toHaveAttribute(
      "href",
      "https://github.com/example-org/example-repo/commit/ccccccc/checks",
    );
  });
});

describe("CiSidebarIndicator", () => {
  const entry = (fields: Partial<CiOverviewEntry>): CiOverviewEntry => ({
    ...ciCommit([RUNNING], { state: "running" }),
    id: "pr-7",
    pr: { number: 7, title: "Add a feature", url: PR_URL },
    title: "Add a feature",
    branch: "feature",
    session_id: "s1",
    session_title: "Build it",
    group: "running",
    ...fields,
  });

  it("never shows a count before the data is there", async () => {
    let answer: (response: Response) => void = () => {};
    fetchMock.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    render(wrap(<CiSidebarIndicator />));
    const indicator = screen.getByTestId("ci-sidebar-indicator");
    expect(indicator).toHaveTextContent(/^CI status loading…$/);

    await act(async () => answer(new Response(JSON.stringify(ciOverview([])))));
    await waitFor(() => expect(indicator).toHaveTextContent("CI 3 active2 runners · 2 queued"));
  });

  it("says why it has no counts", async () => {
    answers["/ci/status"] = ciOverview([], {
      loaded: false,
      updated_at: null,
      error: { reason: "auth_required", retry_at: null },
    });
    render(wrap(<CiSidebarIndicator />));
    const indicator = screen.getByTestId("ci-sidebar-indicator");
    await waitFor(() => expect(indicator).toHaveTextContent("CI status unavailable"));
    expect(indicator).toHaveTextContent("GitHub not connected");
    expect(indicator).not.toHaveTextContent("active");
  });

  it("warns about an offline runner", async () => {
    answers["/ci/status"] = ciOverview([], { offline_runners: 1 });
    render(wrap(<CiSidebarIndicator />));
    expect(await screen.findByText("1 offline · 2 runners · 2 queued")).toBeInTheDocument();
  });

  it("opens every run by group, with its session or without one", async () => {
    answers["/ci/status"] = ciOverview([
      entry({}),
      entry({
        id: "run-4",
        pr: null,
        title: "Sync",
        branch: "main",
        session_id: null,
        session_title: null,
        group: "queued",
        state: "queued",
      }),
    ]);
    render(wrap(<CiSidebarIndicator />));
    await userEvent.click(await screen.findByText("CI 3 active"));

    const panel = await screen.findByTestId("ci-overview");
    const running = within(panel).getByRole("region", { name: "Running" });
    expect(within(running).getByRole("link", { name: "Build it" })).toHaveAttribute(
      "href",
      "/c/s1",
    );
    const queued = within(panel).getByRole("region", { name: "Queued" });
    expect(queued).toHaveTextContent("No sessionmain · no PR");
    await userEvent.click(within(queued).getByRole("button", { expanded: false }));
    expect(
      within(queued)
        .getAllByRole("heading")
        .map(({ tagName }) => tagName),
    ).toEqual(["H4", "H5"]);
    expect(panel).toHaveTextContent("Nothing finished lately");
    expect(screen.getByTestId("ci-overview-runners")).toHaveTextContent(
      "2 jobs queued · runner-1: busy · host load not available",
    );
  });

  it("feeds the session rows' badges without reads of their own", async () => {
    answers["/ci/status"] = ciOverview([]);
    render(
      wrap(
        <>
          <CiSidebarIndicator />
          <CiSessionBadge pullRequest={{ url: PR_URL, state: "OPEN" }} />
          <CiSessionBadge pullRequest={{ url: PR_URL, state: "MERGED" }} />
          <CiSessionBadge pullRequest={null} />
        </>,
      ),
    );
    expect(await screen.findAllByRole("img", { name: "CI Red" })).toHaveLength(1);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("marks a session row's badge as stale and stops its spinner", async () => {
    const overview = ciOverview([]);
    const [repository] = overview.repositories;
    answers["/ci/status"] = {
      ...overview,
      repositories: [
        {
          ...repository!,
          updated_at: Date.UTC(2026, 11, 1, 12, 5) / 1000,
          server_time: Date.UTC(2026, 11, 1, 12, 7) / 1000,
          pull_requests: [{ url: PR_URL, sha: NEW_SHA, state: "running" }],
        },
      ],
    };
    render(
      wrap(
        <>
          <CiSidebarIndicator />
          <CiSessionBadge pullRequest={{ url: PR_URL, state: "OPEN" }} />
        </>,
      ),
    );
    const badge = await screen.findByRole("img", { name: "CI Running · stale, as of 13:05" });
    expect(badge).toHaveTextContent("CI stale");
    expect(badge.querySelector('[class*="animate-spin"]')).toBeNull();
  });
});
