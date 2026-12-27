#!/usr/bin/env bash
# Post the merge gate area table and the pr-lane release scorecard as one PR
# comment, and update that same comment on every later run (a "sticky"
# comment), so the PR shows the latest result instead of a growing thread.
#
# Reads:  reports/merge-gate.md          (yarn gate:tiers evaluate)
#         reports/release-readiness.md   (yarn gate:release --lane pr)
# Env:    GH_TOKEN   token with pull-requests: write
#         REPO       owner/name
#         PR_NUMBER  pull request number
#         RUN_URL    link to the workflow run (optional)
#         UNIT_RESULT, EVIDENCE_RESULT, NEEDS_STACK
#                    job results from merge-gate.yml (optional); a failed
#                    unit job, or a failed evidence job when the stack was
#                    needed, makes the merge gate fail closed even when the
#                    tier table reads PASS, so the comment says so first
#
# Advisory only: merge-gate.yml runs it with continue-on-error, so a failure
# to comment (for example, the read-only token of a fork PR) never changes
# the merge gate result.
set -euo pipefail

: "${GH_TOKEN:?GH_TOKEN is required}"
: "${REPO:?REPO is required}"
: "${PR_NUMBER:?PR_NUMBER is required}"

MARKER="<!-- securedox-merge-gate-summary -->"
body="$(mktemp)"
trap 'rm -f "$body"' EXIT

{
  echo "$MARKER"
  if [[ -n "${UNIT_RESULT:-}" && "${UNIT_RESULT}" != "success" ]]; then
    echo "> [!CAUTION]"
    echo "> The merge gate fails closed: the unit job finished as '${UNIT_RESULT}'."
    echo
  fi
  if [[ "${NEEDS_STACK:-}" == "true" && -n "${EVIDENCE_RESULT:-}" && "${EVIDENCE_RESULT}" != "success" ]]; then
    echo "> [!CAUTION]"
    echo "> The merge gate fails closed: the evidence job finished as '${EVIDENCE_RESULT}', so its evidence cannot be trusted."
    echo
  fi
  if [[ -s reports/merge-gate.md ]]; then
    cat reports/merge-gate.md
  else
    echo "## Merge gate: no report"
    echo
    echo "The tier evaluation wrote no reports/merge-gate.md. See the run log."
  fi
  echo
  if [[ -s reports/release-readiness.md ]]; then
    cat reports/release-readiness.md
  else
    echo "## Release readiness: no report"
    echo
    echo "The pr-lane scorecard wrote no reports/release-readiness.md. See the run log."
  fi
  echo
  echo "---"
  echo "The merge gate result above is the required check. The release readiness scorecard is advisory on pull requests; the release lane on main enforces it."
  # 12-hour clock in REPORT_TIMEZONE (set by merge-gate.yml), plus UTC.
  # An unknown zone name makes `date` print UTC under a made-up label (GNU
  # prints "Mars" for Mars/Olympus), so the name is checked against the
  # zoneinfo database first and an unknown one falls back to UTC, saying so.
  utc_now="$(date -u '+%b %-d, %Y, %-I:%M %p UTC')"
  if [[ -n "${REPORT_TIMEZONE:-}" && "${REPORT_TIMEZONE}" != "UTC" ]]; then
    if [[ "${REPORT_TIMEZONE}" != *..* && -f "/usr/share/zoneinfo/${REPORT_TIMEZONE}" ]]; then
      updated="$(TZ="${REPORT_TIMEZONE}" date '+%b %-d, %Y, %-I:%M %p %Z') (${utc_now})"
    else
      updated="${utc_now} (REPORT_TIMEZONE \"${REPORT_TIMEZONE}\" is not a valid timezone)"
    fi
  else
    updated="${utc_now}"
  fi
  if [[ -n "${RUN_URL:-}" ]]; then
    echo "Updated ${updated} by [this run](${RUN_URL})."
  else
    echo "Updated ${updated}."
  fi
} >"$body"

# The first comment from this workflow that carries the marker. Only
# github-actions[bot] comments are considered, so a person quoting the marker
# is never edited.
existing="$(
  gh api --paginate "repos/${REPO}/issues/${PR_NUMBER}/comments" \
    --jq ".[] | select(.user.login == \"github-actions[bot]\" and (.body | startswith(\"${MARKER}\"))) | .id" |
    head -n 1
)"

if [[ -n "$existing" ]]; then
  gh api --method PATCH "repos/${REPO}/issues/comments/${existing}" -F "body=@${body}" >/dev/null
  echo "updated PR comment ${existing}"
else
  gh api --method POST "repos/${REPO}/issues/${PR_NUMBER}/comments" -F "body=@${body}" >/dev/null
  echo "created PR comment"
fi
