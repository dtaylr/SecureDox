#!/usr/bin/env bash
# Create or update the branch ruleset that makes the quality gates required
# on main. Source of truth: .github/rulesets/main.json.
#
#   scripts/gates/apply-main-ruleset.sh            dry run: show what would change
#   scripts/gates/apply-main-ruleset.sh --apply    create or update the ruleset
#
# Needs the GitHub CLI signed in with admin rights on the repository
# (gh auth login). Rulesets are matched by name, so re-running updates the
# existing ruleset instead of adding a second one.
#
# To turn the gates off again: GitHub > Settings > Rules > Rulesets, set the
# ruleset to Disabled, or delete it. Nothing else depends on it.
set -euo pipefail

RULESET_FILE=".github/rulesets/main.json"
APPLY=false
[[ "${1:-}" == "--apply" ]] && APPLY=true

command -v gh >/dev/null || { echo "gh (GitHub CLI) is required" >&2; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "gh is not signed in: run 'gh auth login' first" >&2; exit 1; }
[[ -f "$RULESET_FILE" ]] || { echo "$RULESET_FILE not found; run from the repository root" >&2; exit 1; }

REPO="$(gh repo view --json nameWithOwner --jq .nameWithOwner)"
NAME="$(node -e 'console.log(JSON.parse(require("fs").readFileSync(process.argv[1], "utf8")).name)' "$RULESET_FILE")"
EXISTING_ID="$(gh api "repos/$REPO/rulesets" --jq ".[] | select(.name == \"$NAME\") | .id" | head -n1)"

echo "Repository:      $REPO"
echo "Ruleset:         $NAME"
echo "Existing id:     ${EXISTING_ID:-none (will be created)}"
echo "Required checks:"
node -e '
  const r = JSON.parse(require("fs").readFileSync(process.argv[1], "utf8"));
  const checks = r.rules.find((rule) => rule.type === "required_status_checks");
  for (const c of checks.parameters.required_status_checks) console.log("  - " + c.context);
' "$RULESET_FILE"

if [[ "$APPLY" != true ]]; then
  echo
  echo "Dry run only. Re-run with --apply to make these checks required on main."
  exit 0
fi

if [[ -n "$EXISTING_ID" ]]; then
  gh api --method PUT "repos/$REPO/rulesets/$EXISTING_ID" --input "$RULESET_FILE" --jq '"Updated ruleset \(.id): \(.enforcement)"'
else
  gh api --method POST "repos/$REPO/rulesets" --input "$RULESET_FILE" --jq '"Created ruleset \(.id): \(.enforcement)"'
fi
