#!/usr/bin/env bash
# For bump.yml: a pull request with whatever the bump scripts changed. Needs
# GH_TOKEN, which git gets through a helper so that it stays out of the arguments
# and of .git/config.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
: "${GH_TOKEN:?}" "${GITHUB_REPOSITORY:?}"

if [ -z "$(git status --porcelain)" ]; then
    echo "nothing changed"
    exit 0
fi
base="$(git rev-parse --abbrev-ref HEAD)"
branch="bump/versions-$(date -u +%Y%m%d)"
title="chore: bump pinned versions"
git switch -c "$branch"
git -c user.name=myguard-bump-bot -c user.email=actions@users.noreply.github.com \
    commit -a -m "$title"

askpass="$(mktemp)"
trap 'rm -f "$askpass"' EXIT
cat >"$askpass" <<'ASKPASS'
#!/bin/sh
case "$1" in
    Username*) echo x-access-token ;;
    *) printf '%s' "$GH_TOKEN" ;;
esac
ASKPASS
chmod 700 "$askpass"
# Forced: a second run on the same day replaces the branch of the first.
GIT_ASKPASS="$askpass" git -c credential.helper= push --force origin "$branch"

if [ -n "$(gh pr list -R "$GITHUB_REPOSITORY" --head "$branch" --state open --json number --jq '.[].number')" ]; then
    echo "the open pull request for $branch has the new commit"
    exit 0
fi
gh pr create -R "$GITHUB_REPOSITORY" --base "$base" --head "$branch" --title "$title" \
    --body "Weekly update of the pinned nginx, action and linter versions. nginx tarballs are pinned by checksum; their PGP signatures were not checked."
