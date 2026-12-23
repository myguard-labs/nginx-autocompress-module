#!/usr/bin/env bash
# ci/linter/lint-gitleaks.sh -- no secrets in what is staged.
#
# The staged content (the index) is written aside and scanned there, so that the
# commit hook sees what will be committed, not what is on disk. A scan of the
# checkout would read .build/ and target/ too. The whole tree every time,
# whatever files are given.
#
# Usage: ci/linter/lint-gitleaks.sh

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh"

need gitleaks "ci/linter/install-linters.sh"
cd "$(repo_root)"
tree="$(mktemp -d)"
trap 'rm -rf "$tree"' EXIT
git checkout-index --all --prefix="$tree/"

echo "lint-gitleaks"
status=0
gitleaks dir --no-banner --no-color --redact --verbose "$tree" || status=$?
# gitleaks: 1 is a finding, anything else above 0 did not run to the end.
case "$status" in
    0 | 1) exit "$status" ;;
    *) die "gitleaks did not run (exit $status)" ;;
esac
