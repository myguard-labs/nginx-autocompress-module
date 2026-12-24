#!/usr/bin/env bash
# Helpers for the lint-*.sh scripts, sourced by them. select_files <regex> puts the
# files in the array FILES: the staged ones (LINT_MODE=staged), else every tracked one,
# or those given. A list that cannot be made is exit 2, never "no files", and a
# missing tool is a failure, never a skip.

set -euo pipefail

repo_root() { git rev-parse --show-toplevel; }

say()  { printf '  %s\n' "$*"; }
warn() { printf '  WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 2; }

need() {
    command -v "$1" >/dev/null 2>&1 && return 0
    die "$1 not found. Install it: $2   (or run ci/linter/install-linters.sh)"
}

# Never linted: fuzz inputs, vendored code (at any depth) and build output. Matches the
# exclude in .pre-commit-config.yaml.
LINT_EXCLUDE_RE='^ci/fuzz/corpus/|^ci/fuzz/regressions/|(^|/)vendor/|(^|/)objs/|(^|/)\.build/|(^|/)node_modules/|(^|/)\.venv/'

# lint_files <match-regex> [explicit files...]
# Names end in NUL: git quotes unusual names in line output, and a name may hold a newline.
lint_files() {
    local match_re="$1"; shift
    if [ "$#" -gt 0 ]; then
        local f
        # The checkers match paths from the root, so ./x must read as x.
        for f in "$@"; do
            while [[ $f == ./* ]]; do f=${f#./}; done
            printf '%s\0' "$f"
        done
    elif [ "${LINT_MODE:-all}" = "staged" ]; then
        git diff --cached --name-only -z --diff-filter=ACMR || die "git diff --cached failed"
    else
        git ls-files -z || die "git ls-files failed"
    fi \
        | matching -Ev "$LINT_EXCLUDE_RE" \
        | matching -E "$match_re" \
        | while IFS= read -r -d '' f; do
            # A leading dash would read as an option.
            [[ $f != -* ]] || f=./$f
            if [ -f "$f" ]; then printf '%s\0' "$f"; fi
        done
}

# grep over NUL-ended names, byte by byte; no match is not a failure.
matching() { LC_ALL=C grep -z "$@" || [ "$?" -eq 1 ]; }

# select_files <match-regex> [explicit files...]
# mapfile, because a variable cannot hold NUL; wait gives lint_files' exit status.
select_files() {
    FILES=()
    # shellcheck disable=SC2034 # the checkers use it
    mapfile -d '' -t FILES < <(lint_files "$@")
    wait "$!" || die "could not list the files to lint"
}
