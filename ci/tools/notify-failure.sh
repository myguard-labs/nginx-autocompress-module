#!/usr/bin/env bash
# One open issue for failed scheduled runs: open it, or add to it.
# notify-scheduled-failure.yml calls this.
#
# Needs GH_TOKEN with "issues: write", GITHUB_REPOSITORY, and RUN_NAME,
# RUN_CONCLUSION and RUN_URL of the failed run.
set -euo pipefail

: "${GITHUB_REPOSITORY:?}" "${RUN_NAME:?}" "${RUN_CONCLUSION:?}" "${RUN_URL:?}"
title="A scheduled CI run failed"
body="The scheduled run of \"$RUN_NAME\" ended with $RUN_CONCLUSION: $RUN_URL"

# Only an issue that the workflows' own account opened: anyone can open one with
# this title.
number="$(gh issue list -R "$GITHUB_REPOSITORY" --state open --limit 500 \
    --author "app/github-actions" --json number,title \
    --jq "[.[] | select(.title == \"$title\") | .number][0] // empty")"
if [ -n "$number" ]; then
    gh issue comment "$number" -R "$GITHUB_REPOSITORY" --body "$body"
else
    gh issue create -R "$GITHUB_REPOSITORY" --title "$title" --body "$body"
fi
