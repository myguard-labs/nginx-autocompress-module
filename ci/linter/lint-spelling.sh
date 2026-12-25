#!/usr/bin/env bash
# codespell over every tracked file. No --write-changes: it would pick one of several
# candidates, also inside a string or a name. A deliberate example gets an inline
# codespell:ignore <word> on its line; a word that is right here goes into
# codespell-ignore.txt.
#
# Also the old name of this module, which only the lines of old-name-allow.txt may use.
#
# Usage: ci/linter/lint-spelling.sh [files...]   Env: LINT_MODE=staged|all

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

select_files '.' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-spelling: no files to check"; exit 0; }

echo "lint-spelling: ${#FILES[@]} file(s)"

ROOT="$(repo_root)"
# Written in two parts, so that this file does not use it.
old=zlib'ng'
rc=0
while IFS= read -r -d '' file && IFS= read -r hit; do
    file=${file#./}
    [ "$file" != ci/linter/old-name-allow.txt ] || continue
    rest=${hit#*:}
    while read -r where text; do
        [ "$where" != "$file" ] || rest=${rest//"$text"/}
    done < "$ROOT/ci/linter/old-name-allow.txt"
    [[ ${rest,,} != *"$old"* ]] || { echo "$file:$hit  <- old name of the module"; rc=1; }
done < <(grep -IHniZ -e "$old" -- "${FILES[@]}" || [ "$?" -eq 1 ])
wait "$!" || die "could not search for the old name"
for file in "${FILES[@]}"; do
    [[ ${file,,} != *"$old"* ]] || { echo "$file  <- old name of the module"; rc=1; }
done

need codespell "pipx install codespell"
say "codespell"

IGNORE="$ROOT/ci/linter/codespell-ignore.txt"
args=()
[ -f "$IGNORE" ] && args+=(--ignore-words "$IGNORE")

# codespell exits 65 on findings; this suite has 0, 1 (findings) and 2 (tool missing).
codespell "${args[@]}" -- "${FILES[@]}" || rc=1
exit "$rc"
