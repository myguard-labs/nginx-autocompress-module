#!/usr/bin/env bash
# flawfinder (from level 4; below that it is noise), cppcheck and Semgrep (from
# WARNING) over src/*.[ch]. security-scanners.yml runs this same script. No
# clang-tidy: it needs a configured nginx, and the C file is one-line wrappers.
#
# Usage: ci/linter/lint-c.sh [files...]
# Env:   LINT_MODE=staged|all   LINT_SKIP_SEMGREP=1

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

select_files '^src/.*\.[ch]$' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-c: no C files to check"; exit 0; }

echo "lint-c: ${#FILES[@]} file(s)"
rc=0

need flawfinder "apt-get install flawfinder"
say "flawfinder (gate >=4)"
flawfinder --minlevel=4 --error-level=4 --quiet "${FILES[@]}" || rc=1

need cppcheck "apt-get install cppcheck"
say "cppcheck (error,warning)"
# The headers and callbacks of nginx cannot be resolved from this tree alone.
# NGX_HTTP_GZIP is what nginx's configure sets; without it request.c stops.
cppcheck --quiet --error-exitcode=1 \
    --enable=warning,performance,portability \
    --inline-suppr \
    --suppress=missingInclude --suppress=missingIncludeSystem \
    --suppress=unusedFunction --suppress=unknownMacro \
    --suppress=normalCheckLevelMaxBranches \
    -DNGX_HTTP_GZIP=1 \
    "${FILES[@]}" || rc=1

if [ -n "${LINT_SKIP_SEMGREP:-}" ]; then
    warn "semgrep SKIPPED via LINT_SKIP_SEMGREP -- CI still gates on it"
else
    need semgrep "pipx install semgrep==1.190.0"
    say "semgrep (gate >=WARNING)"
    # No --quiet: it hides semgrep-core's own crash text.
    # --jobs=1: one io_uring ring per core exhausts RLIMIT_MEMLOCK while CI runners
    # work on the same host, and the crash then reads like a finding.
    # --metrics=off: no upload of a scan summary.
    semgrep scan --config p/c --config p/security-audit \
        --severity=WARNING --severity=ERROR --error \
        --jobs=1 --metrics=off "${FILES[@]}" || rc=1
fi

exit "$rc"
