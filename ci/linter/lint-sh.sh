#!/usr/bin/env bash
# Every shell script through shellcheck, from warning, as for the run: blocks of the
# workflows (see lint-yaml.sh).
#
# Usage: ci/linter/lint-sh.sh [files...]   Env: LINT_MODE=staged|all

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

# .githooks/* is bash without a suffix.
select_files '\.(sh|bash)$|^\.githooks/' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-sh: no shell files to check"; exit 0; }

echo "lint-sh: ${#FILES[@]} file(s)"
need shellcheck "apt-get install shellcheck"
shellcheck -S warning -x "${FILES[@]}"
say "clean"
