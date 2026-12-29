#!/usr/bin/env bash
# Open a PR that merges upstream main (omnigent-ai/omnigent) into the fork's
# main (jholze/omnigent). Never pushes to upstream and never merges: the PR
# goes through the normal Omnigent review + Fork CI + merge path.
#
# Usage: scripts/fork/upstream-sync.sh [--repo PATH] [--dry-run]
# Exit codes: 0 PR opened/updated or already current, 2 merge conflict,
#             3 an open sync PR already exists and is healthy,
#             4 an open sync PR is blocked (older than the stale limit,
#               conflicting, or a failing check), 1 any other error.
#
# Every run writes a JSON status file (default
# ~/.omnigent/upstream-sync-status.json, override UPSTREAM_SYNC_STATUS_FILE)
# that a crash-report routine can read. A merge conflict (exit 2) prints an
# ERROR block to stderr (upstream sha, commit count, conflicting files, next
# step). A merge conflict, a blocked PR (exit 4) and any other error (exit 1)
# also notify the owner, except under --dry-run:
#   - a macOS notification through osascript. UPSTREAM_SYNC_DESKTOP_NOTIFY is
#     auto (default: only on macOS), 1 (always) or 0 (never);
#     UPSTREAM_SYNC_OSASCRIPT overrides the osascript command (tests use a
#     fake). It needs no secret.
#   - when configured, a POST to a webhook back channel. The webhook is read from
# UPSTREAM_SYNC_ENV_FILE (default ~/.config/omnigent/upstream-sync.env, mode
# 600) with UPSTREAM_SYNC_WEBHOOK_URL and UPSTREAM_SYNC_WEBHOOK_KEY. Values are
# never printed. UPSTREAM_SYNC_STALE_DAYS sets the stale limit (default 7).
set -euo pipefail

REPO="${HOME}/dev/omnigent-src"
DRY_RUN=0
FORK="jholze/omnigent"
UPSTREAM_URL="https://github.com/omnigent-ai/omnigent.git"
while [ $# -gt 0 ]; do
  case "$1" in
    --repo)
      [ "$#" -ge 2 ] || { echo "--repo requires a path" >&2; exit 1; }
      REPO="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 1 ;;
  esac
done
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:${PATH}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATUS_FILE="${UPSTREAM_SYNC_STATUS_FILE:-${HOME}/.omnigent/upstream-sync-status.json}"
ENV_FILE="${UPSTREAM_SYNC_ENV_FILE:-${HOME}/.config/omnigent/upstream-sync.env}"
STALE_DAYS="${UPSTREAM_SYNC_STALE_DAYS:-7}"
DESKTOP_NOTIFY="${UPSTREAM_SYNC_DESKTOP_NOTIFY:-auto}"
OSASCRIPT="${UPSTREAM_SYNC_OSASCRIPT:-osascript}"
NOTIFY_TITLE="Omnigent upstream sync"
case "${STALE_DAYS}" in
  ''|*[!0-9.]*) echo "UPSTREAM_SYNC_STALE_DAYS must be a number, got '${STALE_DAYS}'; using 7" >&2; STALE_DAYS=7 ;;
esac

# write_status STATE MESSAGE [PR_JSON]: overwrite the status file atomically.
write_status() {
  mkdir -p "$(dirname "${STATUS_FILE}")"
  python3 - "${STATUS_FILE}" "$1" "$2" "${3:-null}" <<'PY'
import datetime, json, os, sys
path, state, message, pr = sys.argv[1:5]
doc = {
    "state": state,
    "message": message,
    "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    "pr": json.loads(pr),
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
os.replace(tmp, path)
PY
}

# desktop_notify MESSAGE: show a macOS notification. Never fails the run.
desktop_notify() {
  case "${DESKTOP_NOTIFY}" in
    0|off|false|no) return 0 ;;
    1|on|true|yes) ;;
    *) [ "$(uname -s)" = "Darwin" ] || return 0 ;;
  esac
  # The message goes in as argv, not spliced into the AppleScript source.
  if "${OSASCRIPT}" -e 'on run argv' \
      -e 'display notification (item 1 of argv) with title (item 2 of argv)' \
      -e 'end run' "$1" "${NOTIFY_TITLE}" >/dev/null 2>&1; then
    echo "notify: desktop notification shown"
  else
    echo "notify: desktop notification failed"
  fi
}

# notify MESSAGE: tell the owner through every configured channel (a macOS
# notification, and the webhook back channel when one is configured). Skipped
# under --dry-run. Prints only whether a webhook was sent and the HTTP status,
# never the URL or key.
notify() {
  if [ "${DRY_RUN}" = 1 ]; then
    echo "notify: dry-run, no notification sent"
    return 0
  fi
  desktop_notify "$1"
  webhook_notify "$1"
}

webhook_notify() {
  local url="" key=""
  if [ -r "${ENV_FILE}" ]; then
    url="$(sed -n 's/^UPSTREAM_SYNC_WEBHOOK_URL=//p' "${ENV_FILE}" | tail -n 1)"
    key="$(sed -n 's/^UPSTREAM_SYNC_WEBHOOK_KEY=//p' "${ENV_FILE}" | tail -n 1)"
  fi
  if [ -z "${url}" ]; then
    echo "notify: no webhook configured (${ENV_FILE}); status file only"
    return 0
  fi
  local payload code
  payload="$(python3 -c 'import json,sys; print(json.dumps({"source": "omnigent-upstream-sync", "repo": sys.argv[2], "text": sys.argv[1]}))' "$1" "${FORK}")"
  if [ -n "${key}" ]; then
    # Key goes through a curl config on stdin so it never shows up in argv / ps.
    code="$(printf 'header = "Authorization: Bearer %s"\n' "${key}" | curl -sS --max-time 15 -o /dev/null \
      -w '%{http_code}' -K - -H 'Content-Type: application/json' -d "${payload}" "${url}" 2>/dev/null || true)"
  else
    code="$(curl -sS --max-time 15 -o /dev/null -w '%{http_code}' \
      -H 'Content-Type: application/json' -d "${payload}" "${url}" 2>/dev/null || true)"
  fi
  echo "notify: webhook HTTP ${code:-error}"
}

# Any other failure (exit 1, including set -e aborts) prints an ERROR line and
# notifies, so a broken job does not fail only into the log.
wt=""
finished=0
on_exit() {
  local rc=$?
  set +e
  if [ -n "${wt}" ]; then
    cd "${REPO}" || true
    git worktree remove --force "${wt}" >/dev/null 2>&1 || true
  fi
  if [ "${rc}" != 0 ] && [ "${finished}" = 0 ]; then
    msg="ERROR: upstream sync failed (exit ${rc}) in ${REPO}; see the job log."
    echo "${msg}" >&2
    if [ "${DRY_RUN}" = 0 ]; then
      write_status error "${msg}" || true
    fi
    notify "${msg}"
  fi
  exit "${rc}"
}
trap on_exit EXIT

cd "${REPO}"

# Guard rails: origin must be the fork, upstream must be fetch-only.
case "$(git remote get-url --push origin)" in
  *"github.com/${FORK}"|*"github.com/${FORK}.git") ;;
  *) echo "origin is not ${FORK}; refusing" >&2; exit 1 ;;
esac
if ! git remote get-url upstream >/dev/null 2>&1; then
  git remote add upstream "${UPSTREAM_URL}"
fi
git remote set-url --push upstream DISABLED_no_push_to_upstream

open_prs="$(gh pr list -R "${FORK}" --base main --state open --limit 100 \
  --json number,headRefName,isCrossRepository,createdAt,mergeable,statusCheckRollup,url)"
# Prints "<state>\t<summary>\t<pr json>" for the oldest open sync PR, or nothing.
open_pr="$(printf '%s' "${open_prs}" | python3 "${SCRIPT_DIR}/sync_pr_health.py" --stale-days "${STALE_DAYS}")"
if [ -n "${open_pr}" ]; then
  pr_state="$(printf '%s' "${open_pr}" | cut -f1)"
  pr_summary="$(printf '%s' "${open_pr}" | cut -f2)"
  pr_json="$(printf '%s' "${open_pr}" | cut -f3-)"
  if [ "${pr_state}" = "blocked" ]; then
    msg="WARNING: upstream sync is blocked: ${pr_summary}. No new sync PR is opened until it is merged or closed."
    echo "${msg}"
    if [ "${DRY_RUN}" = 0 ]; then write_status blocked "${msg}" "${pr_json}"; fi
    notify "${msg}"
    finished=1
    exit 4
  fi
  echo "open sync PR exists: ${pr_summary}; finish it first"
  if [ "${DRY_RUN}" = 0 ]; then
    write_status open_pr "open sync PR exists: ${pr_summary}" "${pr_json}"
  fi
  finished=1
  exit 3
fi

git fetch -q origin main
git fetch -q upstream main
if git merge-base --is-ancestor upstream/main origin/main; then
  echo "fork main already contains upstream/main ($(git rev-parse --short upstream/main))"
  if [ "${DRY_RUN}" = 0 ]; then
    write_status current "fork main already contains upstream/main"
  fi
  finished=1
  exit 0
fi
behind="$(git rev-list --count origin/main..upstream/main)"
branch="sync/upstream-$(date +%Y%m%d)"
up_sha="$(git rev-parse --short upstream/main)"
fork_sha="$(git rev-parse --short origin/main)"
wt="$(mktemp -d /tmp/upstream-sync.XXXXXX)"
git worktree add -q --detach "${wt}" origin/main
cd "${wt}"
if ! git merge --no-ff --no-edit -m "Merge upstream omnigent-ai/omnigent@${up_sha} into main" upstream/main >/dev/null 2>&1; then
  conflicts="$(git diff --name-only --diff-filter=U)"
  if [ -z "${conflicts}" ]; then
    echo "ERROR: upstream merge failed before producing conflicts" >&2
    exit 1
  fi
  n_conflicts="$(printf '%s\n' "${conflicts}" | grep -c . || true)"
  git merge --abort || true
  {
    echo "ERROR: upstream sync hit merge conflicts; no PR was opened."
    echo "  upstream:  omnigent-ai/omnigent@${up_sha} (${behind} commits not in fork main)"
    echo "  fork main: jholze/omnigent@${fork_sha}"
    echo "  conflicting files (${n_conflicts}):"
    printf '%s\n' "${conflicts}" | sed 's/^/    /'
    echo "  next step: resolve by hand in a new worktree, keeping the fork alembic chain"
    echo "    (add a merge migration if heads diverge) and fork feature flags:"
    echo "      git -C ${REPO} fetch origin && git -C ${REPO} fetch upstream"
    echo "      git -C ${REPO} worktree add -b ${branch} <dir> origin/main"
    echo "      cd <dir> && git merge upstream/main   # resolve, test, commit"
    echo "      git push origin ${branch} && gh pr create -R ${FORK} --base main --head ${branch}"
  } >&2
  if [ "${DRY_RUN}" = 0 ]; then
    msg="WARNING: upstream sync hit merge conflicts (${up_sha}, ${behind} commits, ${n_conflicts} files); a sync/upstream-* branch must be resolved by hand."
    echo "${msg}"
    write_status conflict "${msg}"
  fi
  notify "upstream sync hit merge conflicts (${up_sha}, ${behind} commits, ${n_conflicts} files); resolve by hand."
  finished=1
  exit 2
fi
heads="$(python3 - <<'PY'
import pathlib, re
revs, downs = set(), set()
for p in pathlib.Path("omnigent/db/migrations/versions").glob("*.py"):
    t = p.read_text()
    r = re.search(r'^revision[^=]*=\s*["\']([^"\']+)', t, re.M)
    d = re.search(r'^down_revision[^=]*=\s*(.+)$', t, re.M)
    if r: revs.add(r.group(1))
    if d: downs.update(re.findall(r'["\']([^"\']+)["\']', d.group(1)))
print(" ".join(sorted(revs - downs)))
PY
)"
echo "alembic heads after merge: ${heads}"
case "${heads}" in *" "*) echo "WARNING: multiple alembic heads, the PR needs a merge migration" ;; esac
if [ "${DRY_RUN}" = 1 ]; then
  echo "dry-run: clean merge of ${behind} upstream commits, not pushed"
  finished=1
  exit 0
fi
git push -q origin "HEAD:refs/heads/${branch}"
pr_url="$(gh pr create -R "${FORK}" --base main --head "${branch}" \
  --title "Upstream-Sync: omnigent-ai/omnigent@${up_sha}" \
  --body "Merges ${behind} upstream commits (omnigent-ai/omnigent main @ ${up_sha}) into the fork. Opened by scripts/fork/upstream-sync.sh. Alembic heads: ${heads}. Merge only after Omnigent review and green Fork CI (see docs/fork-workflow.md).")"
echo "${pr_url}"
write_status pr_opened "opened ${pr_url} (${behind} upstream commits)"
finished=1
