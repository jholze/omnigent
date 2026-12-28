#!/usr/bin/env bash
# Create or refresh the fork's DRAFT release for a deployed commit.
#
# Usage:
#   scripts/fork/release-draft.sh            (default: the build deploy-local.sh installed)
#   scripts/fork/release-draft.sh <SHA> <upstream-version>
#
# The tag is v<upstream>-fork.<n> (.github/fork/scripts/fork_version.py). Notes
# are GitHub's generated notes, grouped by .github/release.yml, since the last
# published fork release. A draft with the same tag is updated in place. The
# release is never published here; publish it by hand on GitHub.
set -euo pipefail

REPO="${FORK_RELEASE_REPO:-jholze/omnigent}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OMNIGENT_BIN="${OMNIGENT_BIN:-${HOME}/.local/bin/omnigent}"

VERSION_SCRIPT="${ROOT}/.github/fork/scripts/fork_version.py"
if [ "$#" -eq 2 ]; then
  sha_input="$1"
  info="$(python3 "${VERSION_SCRIPT}" --repo "${REPO}" --base "$2" --json)"
elif [ "$#" -eq 0 ]; then
  # The build deploy-local.sh installed, e.g. "omnigent 0.25.0 (bece4936, built ...)".
  version_line="$("${OMNIGENT_BIN}" --version)"
  info="$(python3 "${VERSION_SCRIPT}" --repo "${REPO}" --installed-version "${version_line}" --json)"
  sha_input=""
else
  echo "usage: $0 [<SHA> <upstream-version>]" >&2
  exit 2
fi

field() { printf '%s' "${info}" | python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]] or "")' "$1"; }
base="$(field base)"
tag="$(field tag)"
previous="$(field previous)"
[ -n "${sha_input}" ] || sha_input="$(field commit)"
sha="$(gh api "repos/${REPO}/commits/${sha_input}" --jq .sha)"

notes_args=(-f "tag_name=${tag}" -f "target_commitish=${sha}")
[ -n "${previous}" ] && notes_args+=(-f "previous_tag_name=${previous}")
notes_file="$(mktemp)"
trap 'rm -f "${notes_file}"' EXIT
{
  printf 'Deployed commit: %s (upstream v%s).\n\n' "${sha}" "${base}"
  gh api -X POST "repos/${REPO}/releases/generate-notes" "${notes_args[@]}" --jq .body
} > "${notes_file}"

existing_draft="$(gh release list --repo "${REPO}" --limit 200 --json tagName,isDraft \
  --jq ".[] | select(.isDraft and .tagName == \"${tag}\") | .tagName")"
if [ -n "${existing_draft}" ]; then
  gh release edit "${tag}" --repo "${REPO}" --draft --target "${sha}" --title "${tag}" \
    --notes-file "${notes_file}"
  echo "updated draft ${tag} -> ${sha:0:10}"
else
  gh release create "${tag}" --repo "${REPO}" --draft --target "${sha}" --title "${tag}" \
    --notes-file "${notes_file}"
  echo "created draft ${tag} -> ${sha:0:10}"
fi
