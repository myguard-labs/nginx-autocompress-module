#!/usr/bin/env bash
# ci/linter/lib.sh -- shared helpers for the ci/linter/lint-*.sh scripts.
#
# Sourced, never executed. Provides:
#   repo_root            absolute path of the checkout
#   select_files <regex> put the files to lint in the array FILES. Honours LINT_MODE:
#                          staged (default in the git hook) -- staged files only
#                          all                              -- every tracked file
#                        and an explicit file list passed in "$@" by run-all.sh.
#                        A list that cannot be made is exit 2, never "no files".
#   need <tool> <hint>   hard-fail with an install hint when a linter is absent
#   say / warn / die     consistent output
#
# Missing tools are a HARD FAILURE, never a silent skip: a gate that quietly
# disappears when its tool is uninstalled reports green while checking nothing.
# Run ci/linter/install-linters.sh to get them all.

set -euo pipefail

repo_root() { git rev-parse --show-toplevel; }

say()  { printf '  %s\n' "$*"; }
warn() { printf '  WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 2; }

need() {
    command -v "$1" >/dev/null 2>&1 && return 0
    die "$1 not found. Install it: $2   (or run ci/linter/install-linters.sh)"
}

# Paths never linted: byte-exact fuzz inputs, vendored trees, build output.
#
# `(^|/)vendor/` and not `^ci/vendor/`: the pattern matches a vendored tree at
# any depth, so a second one added later is excluded without editing this regex.
# Linting vendored code produces findings nobody may fix -- they are upstream's,
# and a hand-edit is reverted by the next refresh. Same regex shape as the
# top-level exclude in .pre-commit-config.yaml, so the hook and these scripts
# select the same files.
LINT_EXCLUDE_RE='^ci/fuzz/corpus/|^ci/fuzz/regressions/|(^|/)vendor/|(^|/)objs/|(^|/)\.build/|(^|/)node_modules/|(^|/)\.venv/'

# lint_files <match-regex> [explicit files...]
# Each name ends in a NUL byte. git quotes unusual names in line output, and a
# name may hold a newline.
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
# A shell variable cannot hold a NUL byte, so mapfile reads the list directly and
# wait gives the exit status of lint_files.
select_files() {
    FILES=()
    # shellcheck disable=SC2034 # the checkers use it
    mapfile -d '' -t FILES < <(lint_files "$@")
    wait "$!" || die "could not list the files to lint"
}
