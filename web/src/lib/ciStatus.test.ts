import { describe, expect, it } from "vitest";
import { ciCheck, ciCommit, NEW_SHA, OLD_SHA, PR_URL, sessionCi } from "@/test/ciStatusFixtures";
import {
  ciCommitOfPush,
  ciErrorText,
  ciPushFrom,
  formatCiClock,
  isCiPushWaiting,
  isCiSettled,
} from "./ciStatus";

const REMOTE = "To github.com:example-org/example-repo.git";

describe("ciPushFrom", () => {
  it("reads the pushed commit, branch and repository", () => {
    const output = `${REMOTE}\n   1111111..bbbbbbbbbb  feature -> feature`;
    expect(ciPushFrom("git push origin feature", output)).toEqual({
      sha: "bbbbbbbbbb",
      branch: "feature",
      prUrl: null,
      checksUrl: "https://github.com/example-org/example-repo/commit/bbbbbbbbbb/checks",
    });
  });

  it.each([
    ["a forced push", " + 1111111...bbbbbbb feature -> feature (forced update)"],
    [
      "output handed over as JSON",
      '{"stderr":"To x\\n   1111111..bbbbbbb  feature -> feature\\n"}',
    ],
  ])("reads %s", (_name, output) => {
    expect(ciPushFrom("cd repo && git -C . push --force-with-lease", output)?.sha).toBe("bbbbbbb");
  });

  it("names no commit for a new branch, and the pull request a command opened", () => {
    const output = `${REMOTE}\n * [new branch]      feature -> feature\n${PR_URL}`;
    expect(ciPushFrom("git push -u origin feature && gh pr create --fill", output)).toMatchObject({
      sha: null,
      branch: "feature",
      prUrl: PR_URL,
    });
  });

  it.each([
    ["git push", "Everything up-to-date"],
    ["git push", " ! [rejected]        feature -> feature (fetch first)"],
    ["git push origin v1", " * [new tag]         v1 -> v1"],
    ["git push origin :old", " - [deleted]         old"],
    ["git fetch", "   1111111..bbbbbbb  main -> origin/main"],
    ["git log", PR_URL],
  ])("ignores %s that pushed nothing: %s", (command, output) => {
    expect(ciPushFrom(command, output)).toBeNull();
  });

  it("waits for the output", () => {
    expect(ciPushFrom("git push", null)).toBeNull();
  });
});

describe("ciCommitOfPush", () => {
  const push = { sha: null, branch: null, prUrl: null, checksUrl: null };
  const ci = sessionCi([
    ciCommit([ciCheck()]),
    ciCommit([ciCheck()], { sha: OLD_SHA, superseded_by: NEW_SHA }),
  ]);

  it("matches an abbreviated commit, a new branch's first, and the one a PR opened with", () => {
    expect(ciCommitOfPush(ci, { ...push, sha: "aaaaaaaa" })?.sha).toBe(OLD_SHA);
    expect(ciCommitOfPush(ci, { ...push, branch: "feature" })?.sha).toBe(OLD_SHA);
    const pr = { ...ci.pr!, opened_sha: OLD_SHA };
    expect(ciCommitOfPush({ ...ci, pr }, { ...push, prUrl: PR_URL })?.sha).toBe(OLD_SHA);
    // CI that only runs on push doesn't say what the pull request opened with.
    const created = { ...push, branch: "feature", prUrl: PR_URL };
    expect(ciCommitOfPush(ci, created)?.sha).toBe(OLD_SHA);
  });

  it("matches nothing it can't be sure of", () => {
    expect(ciCommitOfPush(ci, { ...push, sha: "ccccccc" })).toBeNull();
    expect(ciCommitOfPush(ci, { ...push, branch: "other" })).toBeNull();
    expect(ciCommitOfPush(ci, { ...push, prUrl: PR_URL })).toBeNull();
    const full = sessionCi(Array.from({ length: 6 }, () => ciCommit([ciCheck()])));
    expect(ciCommitOfPush(full, { ...push, branch: "feature" })).toBeNull();
  });
});

it("knows a push GitHub started nothing for yet", () => {
  const push = { sha: "ccccccc", branch: "feature", prUrl: null, checksUrl: null };
  const listed = sessionCi([ciCommit([ciCheck()])]);
  expect(isCiPushWaiting(listed, push)).toBe(true);
  expect(isCiPushWaiting(listed, { ...push, sha: "bbbbbbb" })).toBe(false);
  expect(isCiPushWaiting(listed, { ...push, branch: "other" })).toBe(false);
  const full = sessionCi(Array.from({ length: 6 }, () => ciCommit([ciCheck()])));
  expect(isCiPushWaiting(full, push)).toBe(false);
});

it("shows times in Berlin, in summer and winter", () => {
  expect(formatCiClock(Date.UTC(2026, 6, 1, 12, 5) / 1000)).toBe("14:05");
  expect(formatCiClock(Date.UTC(2026, 11, 1, 12, 5) / 1000)).toBe("13:05");
});

it("says until when GitHub limits reads", () => {
  const retryAt = Date.UTC(2026, 11, 1, 12, 5) / 1000;
  expect(ciErrorText({ reason: "rate_limited", retry_at: retryAt })).toBe(
    "GitHub rate limit until 13:05",
  );
});

it("settles once the pull request is closed and nothing runs", () => {
  const merged = { pr: { number: 7, title: null, url: PR_URL, state: "MERGED" } };
  const running = ciCommit([ciCheck({ state: "running" })]);
  expect(isCiSettled(sessionCi([ciCommit([ciCheck()])], merged))).toBe(true);
  expect(isCiSettled(sessionCi([running], merged))).toBe(false);
  expect(isCiSettled(sessionCi([ciCommit([ciCheck()])]))).toBe(false);
});
