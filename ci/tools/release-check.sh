#!/usr/bin/env bash
# Does a commit have the CI Deep run that a release needs? See CONTRIBUTING.md.
#
#   ci/tools/release-check.sh <full commit SHA>
#
# Exit 0: a run of ci-deep.yml on exactly this commit passed, and its job
# "Complete run" passed. Exit 1: no such run. Exit 2: it could not be checked.
#
# Only reads from GitHub, with gh, in the repository of this directory. It does not
# approve a release or a tag.
set -euo pipefail

sha="${1:-}"
[[ "$#" -eq 1 && "$sha" =~ ^[0-9a-f]{40}$ ]] ||
    { echo "usage: $0 <full commit SHA>" >&2; exit 2; }
repo="repos/{owner}/{repo}/actions"

# One line for each run; .run_attempt is the latest attempt, and so are the others.
runs="$(gh api --paginate "$repo/workflows/ci-deep.yml/runs?head_sha=$sha&per_page=100" \
    --jq '.workflow_runs[] | [.id, .run_attempt, .status, .conclusion // "none", .head_sha] | join(" ")')" ||
    { echo "error: the runs of CI Deep cannot be read" >&2; exit 2; }

while read -r id attempt status conclusion head; do
    [ "$head" = "$sha" ] || continue
    what="run $id, attempt $attempt"
    if [ "$status" != completed ]; then
        echo "$what: still $status"
    elif [ "$conclusion" != success ]; then
        echo "$what: $conclusion"
    else
        job="$(gh api --paginate "$repo/runs/$id/attempts/$attempt/jobs?per_page=100" \
            --jq '.jobs[] | select(.name == "Complete run") | .conclusion // "none"')" ||
            { echo "error: the jobs of $what cannot be read" >&2; exit 2; }
        if [ "$job" = success ]; then
            echo "$what: every part passed on $sha"
            exit 0
        fi
        # Skipped in a run of one part, or with less than an hour of fuzzing.
        echo "$what: not a complete run, job \"Complete run\": ${job:-missing}"
    fi
done <<<"$runs"
echo "error: no complete green run of CI Deep on $sha" >&2
exit 1
