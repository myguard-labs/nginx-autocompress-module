#!/usr/bin/env bash
# rustfmt and semgrep's Rust rules over the whole workspace. Clippy is not here: it
# needs a configured nginx, so `ci/run.sh clippy` does that.
#
# Usage: ci/linter/lint-rust.sh [files...]     Env: LINT_MODE=staged|all

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

select_files '\.rs$' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-rust: no Rust files to check"; exit 0; }
echo "lint-rust: ${#FILES[@]} file(s)"

rc=0
need rustfmt "ci/tools/install-tools.sh rust"
say "rustfmt"
rustfmt --edition 2024 --check "${FILES[@]}" || rc=1

need semgrep "ci/linter/install-linters.sh"
say "semgrep (gate >=WARNING)"
# The flags are those of lint-c.sh, which explains them.
semgrep scan --config p/rust --severity=WARNING --severity=ERROR --error \
    --jobs=1 --metrics=off "${FILES[@]}" || rc=1
exit "$rc"
