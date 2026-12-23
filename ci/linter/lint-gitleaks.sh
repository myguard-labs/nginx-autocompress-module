#!/usr/bin/env bash
# ci/linter/lint-gitleaks.sh -- no secrets in the tracked files.
#
# The files that git tracks are copied aside and scanned there: a scan of the
# checkout itself would read .build/ and target/ too. The whole tree every time,
# whatever files are given.
#
# Usage: ci/linter/lint-gitleaks.sh

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh"

need gitleaks "ci/linter/install-linters.sh"
cd "$(repo_root)"
tree="$(mktemp -d)"
trap 'rm -rf "$tree"' EXIT
# A tracked file that is removed but not yet staged is not there to scan.
git ls-files -z | while IFS= read -r -d '' f; do
    if [ -e "$f" ] || [ -L "$f" ]; then printf '%s\0' "$f"; fi
done | tar --null --no-recursion -T - -cf - | tar -xf - -C "$tree"

echo "lint-gitleaks"
status=0
gitleaks dir --no-banner --no-color --redact --verbose "$tree" || status=$?
# gitleaks: 1 is a finding, anything else above 0 did not run to the end.
case "$status" in
    0 | 1) exit "$status" ;;
    *) die "gitleaks did not run (exit $status)" ;;
esac
