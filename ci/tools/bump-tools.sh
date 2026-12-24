#!/usr/bin/env bash
# Copyright (C) 2026 Thijs Eilander
# SPDX-License-Identifier: BSD-2-Clause
#
# ci/tools/bump-tools.sh -- move the pinned PyPI linter versions to their newest
# release, in EVERY file that names them.
#
#   ci/tools/bump-tools.sh [--dry-run]
#
# The semgrep pin is in more than one file, and they must agree, or local lint and CI
# differ without a sign. So every copy is rewritten, and one version must be left.
# zizmor and codespell are not pinned, see ci/linter/install-linters.sh.
#
# Requires: curl, python3. Network: pypi.org.

set -euo pipefail

DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

cd "$(dirname "$0")/../.."

CHANGED=0
# See bump-actions.sh: "could not check" must never be reported as "up to
# date", or an outage/rename leaves the pins rotting behind a green job.
FAILED=0

# Package name -> the files allowed to carry its pin. Listing them rather than
# globbing keeps a stray match in a .md or a lockfile from being rewritten.
TOOLS=(
    "semgrep:ci/linter/install-linters.sh ci/linter/lint-c.sh"
    "ruff:ci/linter/install-linters.sh"
)

# Every pin of $1 under .github and ci that is not version $2.
#
# The bump scripts are left out: a version there is prose, not a pin.
stray_pins() {
    grep -rhoE "$1==[0-9]+(\.[0-9]+)*" \
        --include='*.yml' --include='*.yaml' --include='*.sh' \
        --exclude='bump-tools.sh' --exclude='bump-actions.sh' \
        .github ci 2>/dev/null | sort -u | grep -vxF "$1==$2" || true
}

newest_on_pypi() {
    # /json returns every release; info.version is the newest NON-prerelease,
    # which is what a CI pin wants. Fail loudly rather than emit an empty
    # string that a later sed would happily write into the file.
    local pkg="$1" body
    body="$(curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 15 --max-time 60 \
              "https://pypi.org/pypi/${pkg}/json")" || return 1
    printf '%s' "$body" | python3 -c '
import json,re,sys
v = json.load(sys.stdin)["info"]["version"]
# Also keeps anything but a version out of the Perl code below.
if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", v):
    sys.exit(1)
print(v)
'
}

for entry in "${TOOLS[@]}"; do
    pkg="${entry%%:*}"
    files="${entry#*:}"

    # Current pin, read from the first file that has one. All other pins must
    # agree with it (checked below), so any of them is a valid source.
    cur=""
    for f in $files; do
        [ -f "$f" ] || continue
        cur="$(grep -hoE "${pkg}==[0-9]+(\.[0-9]+)*" "$f" | head -1 | cut -d= -f3- || true)"
        [ -n "$cur" ] && break
    done
    if [ -z "$cur" ]; then
        echo "FAILED ${pkg}: no ${pkg}== pin found in any of its listed files" >&2
        FAILED=1
        continue
    fi

    # Before the "already newest" shortcut and before any write, so a copy that
    # lags is reported on every run, --dry-run included.
    stray="$(stray_pins "$pkg" "$cur")"
    if [ -n "$stray" ]; then
        echo "FAILED ${pkg}: pins disagree with ${cur}:" >&2
        printf '  %s\n' "$stray" >&2
        FAILED=1
        continue
    fi

    if ! new="$(newest_on_pypi "$pkg")"; then
        echo "FAILED ${pkg}: could not reach pypi.org, ${cur} left alone" >&2
        FAILED=1
        continue
    fi

    if [ "$new" = "$cur" ]; then
        echo "${pkg}: already newest (${cur})"
        continue
    fi

    echo "bump ${pkg}: ${cur} -> ${new}"
    CHANGED=1
    [ "$DRY_RUN" = 1 ] && continue

    for f in $files; do
        [ -f "$f" ] || continue
        perl -pi -e "s{\Q${pkg}==${cur}\E}{${pkg}==${new}}g" "$f"
    done

    # The sync IS the feature -- assert it rather than assume the loop above
    # covered every copy. A pin that reappears somewhere unlisted must fail the
    # bump, not ship a split-brain version.
    stray="$(stray_pins "$pkg" "$new")"
    if [ -n "$stray" ]; then
        echo "FATAL: ${pkg} pins disagree after bump:" >&2
        printf '  %s\n' "$stray" >&2
        echo "  add the file holding it to TOOLS[] in $0" >&2
        exit 1
    fi
done

if [ "$FAILED" = 1 ]; then
    echo "FATAL: at least one tool pin could not be checked -- refusing to" >&2
    echo "  report success (see bump-actions.sh for why)." >&2
    echo "TOOLS_CHANGED=$CHANGED"
    exit 1
fi

[ "$CHANGED" = 0 ] && echo "tools: every pin already newest"
echo "TOOLS_CHANGED=$CHANGED"
