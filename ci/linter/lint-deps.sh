#!/usr/bin/env bash
# cargo-deny over Cargo.lock: known vulnerabilities, licences, sources and crates
# that must not come in. The rules are in deny.toml. Downloads the advisories, so
# it only runs if one of its files is in the selection.
#
# Usage: ci/linter/lint-deps.sh [files...]     Env: LINT_MODE=staged|all

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

select_files '(^|/)(Cargo\.(toml|lock)|deny\.toml)$' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-deps: no dependency files to check"; exit 0; }
echo "lint-deps: ${#FILES[@]} file(s)"

need cargo-deny "ci/tools/install-tools.sh deny"
cargo deny --workspace check || exit 1
