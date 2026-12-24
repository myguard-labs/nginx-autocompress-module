#!/usr/bin/env bash
# ruff check and format check over tracked *.py; nothing is rewritten. The rules are
# in ruff.toml, so that editors and CI see the same ones.
#
# Usage: ci/linter/lint-python.sh [files...]   Env: LINT_MODE=staged|all

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

select_files '\.py$' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-python: no Python files to check"; exit 0; }

echo "lint-python: ${#FILES[@]} file(s)"
need ruff "apt-get install ruff  (or: pipx install ruff)"
rc=0
say "ruff check"
ruff check "${FILES[@]}" || rc=1
say "ruff format --check"
ruff format --check "${FILES[@]}" || rc=1
exit "$rc"
