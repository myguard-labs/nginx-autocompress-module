#!/usr/bin/env bash
# No secrets in what is staged: the index is written aside and scanned, always whole,
# whatever files are given. The checkout would include .build/ and target/.
#
# Usage: ci/linter/lint-gitleaks.sh

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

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
