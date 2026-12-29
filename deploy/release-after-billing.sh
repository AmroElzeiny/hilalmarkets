#!/usr/bin/env bash
# Run after the account owner resolves GitHub's billing lock. No CI bypass.
set -euo pipefail
REPO="AmroElzeiny/hilalmarkets"
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
command -v gh >/dev/null
gh auth status
HEAD_SHA="$(gh pr view 1 -R "$REPO" --json headRefOid --jq .headRefOid)"
RUN_ID="$(gh run list -R "$REPO" --workflow release-gate.yml --commit "$HEAD_SHA" \
          --event pull_request --limit 1 --json databaseId --jq '.[0].databaseId')"
test -n "$RUN_ID"
STATUS="$(gh run view "$RUN_ID" -R "$REPO" --json status --jq .status)"
CONCLUSION="$(gh run view "$RUN_ID" -R "$REPO" --json conclusion --jq .conclusion)"
if [[ "$STATUS" = completed && "$CONCLUSION" != success ]]; then
    gh run rerun "$RUN_ID" -R "$REPO" --failed
fi
gh run watch "$RUN_ID" -R "$REPO" --exit-status --interval 10
gh pr checks 1 -R "$REPO" --watch --fail-fast
gh pr merge 1 -R "$REPO" --merge --match-head-commit "$HEAD_SHA"
MERGE_SHA="$(gh pr view 1 -R "$REPO" --json mergeCommit --jq .mergeCommit.oid)"
MAIN_RUN=""
for _ in {1..12}; do
    MAIN_RUN="$(gh run list -R "$REPO" --workflow release-gate.yml --commit "$MERGE_SHA" \
                --event push --limit 1 --json databaseId --jq '.[0].databaseId')"
    if [[ -n "$MAIN_RUN" ]]; then break; fi
    sleep 5
done
test -n "$MAIN_RUN" || { echo "Main CI has not appeared; run finish-release.sh after it passes." >&2; exit 1; }
gh run watch "$MAIN_RUN" -R "$REPO" --exit-status --interval 10
bash "$SOURCE_DIR/deploy/finish-release.sh" "${1:-/opt/hilalmarkets}"
