#!/usr/bin/env bash
# Post the policy diff as a sticky PR comment, then fail the job if the change
# widens the security surface.
#
# Idempotent: one comment per PR, edited in place on every push. A comment that
# is appended to on each run is noise nobody reads; a single table that updates
# is the thing a reviewer actually looks at before approving.
#
# Env: GH_TOKEN, GITHUB_REPOSITORY, PR_NUMBER (or GITHUB_BASE_REF for the base).
set -uo pipefail

base="${POLICY_BASE:-origin/${GITHUB_BASE_REF:-main}}"
repo="${GITHUB_REPOSITORY:-}"
pr="${PR_NUMBER:-}"
marker="<!-- policy-diff -->"

out="$(mktemp)"
chatbot policy diff --base "$base" --format markdown --fail-on-widening >"$out" 2>&1
code=$?
cat "$out"

if [ -z "$repo" ] || [ -z "$pr" ]; then
  echo "not a pull request — comment skipped"
  exit "$code"
fi

if [ -z "${GH_TOKEN:-}" ]; then
  echo "GH_TOKEN not set — comment skipped" >&2
  exit "$code"
fi

existing="$(gh api "repos/$repo/issues/$pr/comments" --paginate \
  --jq '.[] | select(.body | contains("<!-- policy-diff -->")) | .id' 2>/dev/null | head -1)"

if [ -n "$existing" ]; then
  gh api -X PATCH "repos/$repo/issues/comments/$existing" \
    -f body="$marker
$(cat "$out")" >/dev/null && echo "updated PR comment $existing"
else
  gh api -X POST "repos/$repo/issues/$pr/comments" \
    -f body="$marker
$(cat "$out")" >/dev/null && echo "posted a PR comment"
fi

exit "$code"
