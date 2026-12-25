#!/usr/bin/env bash
# For bump.yml: a pull request with whatever the bump scripts changed, which merges
# by itself. Needs GH_TOKEN, which gh reads from the environment, so that it stays
# out of the arguments and of .git/config. The crates that bump-cargo.sh could not move
# are in the file BUMP_NOTES, and go into the text of the pull request.
#
# GitHub does the merge, once every check that the base branch requires is green on
# the current head. Without that rule it would not wait for CI, so auto-merge is
# only turned on when the rule names exactly the checks in required-checks.json.
# That file is the ruleset itself, as sent to GitHub; 15368 is GitHub Actions.
# Nothing here merges directly: a step that fails leaves at most a branch or a pull
# request that waits for a person.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
: "${GH_TOKEN:?}" "${GITHUB_REPOSITORY:?}"
repo="$GITHUB_REPOSITORY"

git add -u
if git diff --cached --quiet; then
    echo "nothing changed"
    exit 0
fi
base="$(git rev-parse --abbrev-ref HEAD)"
head="$(git rev-parse HEAD)"
tree="$(git write-tree)"
branch="bump/versions-$(date -u +%Y%m%d)"
title="chore: bump pinned versions"

# Fails when the branch exists, and never moves it: somebody may have added to the
# branch of an earlier run today. Delete that branch to run again.
gh api "repos/$repo/git/refs" -f "ref=refs/heads/$branch" -f "sha=$head" --silent

# A commit made through this call is signed by GitHub, so no key is needed here.
# shellcheck disable=SC2016 # the $ belongs to jq and GraphQL
commit="$(python3 - "$repo" "$branch" "$head" "$title" <<'PY' |
import base64, json, subprocess, sys

repo, branch, head, title = sys.argv[1:]


def changed(kind):
    out = subprocess.check_output(
        ["git", "diff", "--cached", "--name-only", "--no-renames", "-z", "--diff-filter=" + kind]
    )
    return out.decode().split("\0")[:-1]


def content(path):
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


query = """mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) {
    commit { oid tree { oid } signature { isValid } }
  }
}"""
commit = {
    "branch": {"repositoryNameWithOwner": repo, "branchName": branch},
    "expectedHeadOid": head,
    "message": {"headline": title},
    "fileChanges": {
        "additions": [{"path": p, "contents": content(p)} for p in changed("d")],
        "deletions": [{"path": p} for p in changed("D")],
    },
}
json.dump({"query": query, "variables": {"input": commit}}, sys.stdout)
PY
    gh api graphql --input - --jq '.data.createCommitOnBranch.commit
        | "\(.oid) \(.tree.oid) \(.signature.isValid)"')"
read -r oid got_tree signed <<<"$commit"
# The call has no field for file modes. GitHub keeps those of existing files; the
# tree tells whether it did, and whether the contents arrived.
[ "$got_tree" = "$tree" ] ||
    { echo "error: commit $oid does not have the files and modes of this checkout" >&2; exit 1; }
[ "$signed" = true ] || { echo "error: commit $oid is not signed" >&2; exit 1; }

body="Weekly update of the pinned nginx, Angie, action, linter and crate versions. New nginx and Angie tarballs had a good PGP signature by a key in this repository."
if [ -s "${BUMP_NOTES:-}" ]; then
    body+=$'\n\nCrates with a newer release that this update does not take:\n\n```\n'
    body+="$(cat "$BUMP_NOTES")"$'\n```'
fi
pr="$(gh api "repos/$repo/pulls" -f "base=$base" -f "head=$branch" -f "title=$title" \
    -f "body=$body" \
    --jq '"\(.node_id) \(.head.sha) \(.html_url)"')"
read -r id pr_head url <<<"$pr"
echo "opened $url"
by_hand() { echo "error: $1; $url has to be merged by hand" >&2; exit 1; }
[ "$pr_head" = "$oid" ] || by_hand "the branch moved to $pr_head"

# Each line: ruleset, app, check. The app counts too, or any other app could report
# a check of the same name.
# shellcheck disable=SC2016
rules="$(gh api "repos/$repo/rules/branches/$base?per_page=100" --jq '.[]
    | select(.type == "required_status_checks") | .ruleset_id as $id
    | .parameters.required_status_checks[] | "\($id) \(.integration_id) \(.context)"')" ||
    by_hand "the rules of $base could not be read"
wanted="$(python3 -c 'import json, sys
for rule in json.load(open(sys.argv[1]))["rules"]:
    for check in rule["parameters"]["required_status_checks"]:
        print(check["integration_id"], check["context"])' ci/tools/required-checks.json)"
[ -n "$wanted" ] && [ "$(cut -d' ' -f2- <<<"$rules" | sort -u)" = "$(sort -u <<<"$wanted")" ] ||
    by_hand "$base does not require exactly the checks in ci/tools/required-checks.json"
# The token belongs to an administrator, who must not get past the rule either.
for ruleset in $(cut -d' ' -f1 <<<"$rules" | sort -u); do
    bypass="$(gh api "repos/$repo/rulesets/$ruleset" --jq .current_user_can_bypass)" || bypass=unknown
    [ "$bypass" = never ] || by_hand "this token can bypass ruleset $ruleset ($bypass)"
done

# Not `gh pr merge --auto`: that merges at once when GitHub sees nothing to wait for.
# This call is refused then, and also when the head is no longer our commit.
# shellcheck disable=SC2016
method="$(gh api graphql -f "id=$id" -f "head=$oid" -f query='mutation($id: ID!, $head: GitObjectID!) {
    enablePullRequestAutoMerge(
        input: {pullRequestId: $id, expectedHeadOid: $head, mergeMethod: MERGE}
    ) { pullRequest { autoMergeRequest { mergeMethod } } }
}' --jq .data.enablePullRequestAutoMerge.pullRequest.autoMergeRequest.mergeMethod)" ||
    by_hand "GitHub refused auto-merge"
[ "$method" = MERGE ] || by_hand "auto-merge is not on"
echo "GitHub merges it when the required checks are green"
