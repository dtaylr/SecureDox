#!/usr/bin/env bash
# Turn on the repository security settings that sit outside the CI gates:
#
#   - Dependabot alerts            vulnerable dependencies are reported
#   - Dependabot security updates  Dependabot opens fix PRs for those alerts
#   - Secret scanning              committed secrets are reported
#   - Secret scanning push protection  pushes that contain secrets are blocked
#
#   scripts/security/apply-repo-security-settings.sh          dry run: show current state
#   scripts/security/apply-repo-security-settings.sh --apply  turn on what is off, then re-check
#
# Needs the GitHub CLI signed in with admin rights on the repository
# (gh auth login). The script only turns settings on, never off, so
# re-running it is safe. With --apply it exits non-zero if any setting is
# still off afterwards (for example, a private repository without GitHub
# Secret Protection cannot enable secret scanning).
#
# Dependabot fix PRs go through the same required checks as any other PR.
# No workflow reads repository secrets, so those PRs can pass them.
#
# To turn a setting off again: GitHub > Settings > Code security.
set -euo pipefail

APPLY=false
case "${1:-}" in
  "") ;;
  --apply) APPLY=true ;;
  *) echo "usage: $0 [--apply]" >&2; exit 2 ;;
esac

command -v gh >/dev/null || { echo "gh (GitHub CLI) is required" >&2; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "gh is not signed in: run 'gh auth login' first" >&2; exit 1; }

REPO="$(gh repo view --json nameWithOwner --jq .nameWithOwner)"

# GET .../vulnerability-alerts answers 204 when alerts are on and 404 when
# they are off. Any other failure is reported, not guessed at.
dependabot_alerts_status() {
  local out
  if out="$(gh api "repos/$REPO/vulnerability-alerts" 2>&1)"; then
    echo enabled
  elif grep -q 'HTTP 404' <<<"$out"; then
    echo disabled
  else
    echo "could not read Dependabot alerts: $out" >&2
    return 1
  fi
}

dependabot_security_updates_status() {
  gh api "repos/$REPO/automated-security-fixes" \
    --jq 'if .enabled then (if .paused then "paused" else "enabled" end) else "disabled" end'
}

# security_and_analysis is only returned to admins; "unknown" means the
# signed-in account cannot see it.
security_and_analysis_status() {
  gh api "repos/$REPO" --jq ".security_and_analysis.$1.status // \"unknown\""
}

ALERTS=""
UPDATES=""
SCANNING=""
PUSH_PROTECTION=""

read_state() {
  ALERTS="$(dependabot_alerts_status)"
  UPDATES="$(dependabot_security_updates_status)"
  SCANNING="$(security_and_analysis_status secret_scanning)"
  PUSH_PROTECTION="$(security_and_analysis_status secret_scanning_push_protection)"
}

print_state() {
  printf '  %-34s %s\n' \
    "Dependabot alerts" "$ALERTS" \
    "Dependabot security updates" "$UPDATES" \
    "Secret scanning" "$SCANNING" \
    "Secret scanning push protection" "$PUSH_PROTECTION"
}

echo "Repository: $REPO"
read_state
echo "Current settings:"
print_state

if [[ "$APPLY" != true ]]; then
  echo
  echo "Dry run only. Re-run with --apply to turn on every setting that is off."
  exit 0
fi

echo
# A failed write is reported and the script carries on: the re-check below
# shows what is still off and sets the exit code.
# Security updates need alerts, so alerts go first.
if [[ "$ALERTS" != enabled ]]; then
  gh api --method PUT "repos/$REPO/vulnerability-alerts" --silent \
    && echo "Turned on Dependabot alerts." \
    || echo "Could not turn on Dependabot alerts." >&2
fi
if [[ "$UPDATES" != enabled ]]; then
  gh api --method PUT "repos/$REPO/automated-security-fixes" --silent \
    && echo "Turned on Dependabot security updates." \
    || echo "Could not turn on Dependabot security updates." >&2
fi
if [[ "$SCANNING" != enabled || "$PUSH_PROTECTION" != enabled ]]; then
  gh api --method PATCH "repos/$REPO" --silent --input - <<'JSON' \
    && echo "Requested secret scanning and push protection." \
    || echo "Could not turn on secret scanning and push protection." >&2
{
  "security_and_analysis": {
    "secret_scanning": { "status": "enabled" },
    "secret_scanning_push_protection": { "status": "enabled" }
  }
}
JSON
fi

read_state
echo
echo "Settings after apply:"
print_state

for status in "$ALERTS" "$UPDATES" "$SCANNING" "$PUSH_PROTECTION"; do
  if [[ "$status" != enabled ]]; then
    echo "Some settings are still not enabled; see the table above." >&2
    exit 1
  fi
done
echo "All four settings are enabled."
