#!/usr/bin/env bash
# codespell over every tracked file. No --write-changes: it would pick one of several
# candidates, also inside a string or a name. A deliberate example gets an inline
# codespell:ignore <word> on its line; a word that is right here goes into
# codespell-ignore.txt.
#
# Usage: ci/linter/lint-spelling.sh [files...]   Env: LINT_MODE=staged|all

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

select_files '.' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-spelling: no files to check"; exit 0; }

echo "lint-spelling: ${#FILES[@]} file(s)"

need codespell "pipx install codespell"
say "codespell"

ROOT="$(repo_root)"
IGNORE="$ROOT/ci/linter/codespell-ignore.txt"
args=()
[ -f "$IGNORE" ] && args+=(--ignore-words "$IGNORE")

# codespell exits 65 on findings; this suite has 0, 1 (findings) and 2 (tool missing).
rc=0
codespell "${args[@]}" -- "${FILES[@]}" || rc=1
exit "$rc"
