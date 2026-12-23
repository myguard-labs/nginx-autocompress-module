#!/usr/bin/env bash
# Start a workflow of this repository as a run of its own, and wait for it. CI Deep
# uses this.
#
#   ci/tools/dispatch-run.sh <workflow file> [<input>=<value>]...
#
# Fails when no run started, when it runs another commit than this one, when it does
# not succeed, or when it has not ended after WAIT_SECONDS. A run that this gives up
# on is cancelled.
#
# A workflow step must say "run: exec ci/tools/dispatch-run.sh ...". A cancel of
# the job signals only the step's own process: without exec that is the shell around
# this script, which does not pass the signal on, and the started run goes on.
#
# Needs GH_TOKEN with "actions: write", and GITHUB_REPOSITORY, GITHUB_REF_NAME and
# GITHUB_SHA as GitHub Actions sets them.
set -euo pipefail

: "${GITHUB_REPOSITORY:?}" "${GITHUB_REF_NAME:?}" "${GITHUB_SHA:?}"
[ "$#" -gt 0 ] || { echo "usage: $0 <workflow file> [<input>=<value>]..." >&2; exit 2; }
workflow="$1"
shift
repo="repos/$GITHUB_REPOSITORY/actions"
poll="${POLL_SECONDS:-30}"
# A little less than the six hours that a job may take, so that this can say why.
limit="${WAIT_SECONDS:-21000}"

# With return_run_details GitHub answers with the ID of the run that it made, so no
# run has to be searched for.
args=(-f "ref=$GITHUB_REF_NAME" -F return_run_details=true)
for input; do
    args+=(-f "inputs[${input%%=*}]=${input#*=}")
done
# A signal during this call must not end the script: the run may have started, and
# its ID is not known yet. It is noted, and acted on below.
stop=
trap 'stop=130' INT
trap 'stop=143' TERM
answer="$(gh api -X POST "$repo/workflows/$workflow/dispatches" "${args[@]}")" ||
    { echo "error: $workflow could not be started" >&2; exit 1; }
id="$(jq -er '.workflow_run_id | numbers' <<<"$answer")" ||
    { echo "error: GitHub named no run for $workflow" >&2; exit 1; }
echo "$workflow: run $id, $(jq -r '.html_url // ""' <<<"$answer")"

cancel() { gh api -X POST "$repo/runs/$id/cancel" >/dev/null 2>&1 || true; }
# When this job is cancelled, the run that it started stops too.
trap 'cancel; exit 130' INT
trap 'cancel; exit 143' TERM
[ -z "$stop" ] || { cancel; exit "$stop"; }

SECONDS=0
errors=0
while :; do
    if state="$(gh api "$repo/runs/$id" \
        --jq '[.status, .conclusion // "none", .head_sha] | join(" ")')"; then
        errors=0
        read -r status conclusion sha <<<"$state"
        if [ "$sha" != "$GITHUB_SHA" ]; then
            cancel
            echo "error: $workflow runs $sha, not $GITHUB_SHA: $GITHUB_REF_NAME moved" >&2
            exit 1
        fi
        if [ "$status" = completed ]; then
            echo "$workflow: $conclusion"
            [ "$conclusion" = success ] || exit 1
            exit 0
        fi
    else
        errors=$((errors + 1))
        [ "$errors" -lt 10 ] ||
            { cancel; echo "error: run $id of $workflow cannot be read" >&2; exit 1; }
    fi
    if [ "$SECONDS" -ge "$limit" ]; then
        cancel
        echo "error: run $id of $workflow has not ended after $limit seconds" >&2
        exit 1
    fi
    # In the background, so that a signal is seen at once.
    sleep "$poll" &
    wait "$!"
done
