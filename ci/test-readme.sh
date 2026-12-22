#!/usr/bin/env bash
# nginx -t on the configuration in README.md, against the built module.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

readme="${README:-$ROOT/README.md}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/logs"
failures=0

pass() { echo "ok - $1"; }
fail() {
    echo "not ok - $1" >&2
    sed 's/^/    /' "$work/out" >&2
    failures=$((failures + 1))
}

# first_block <file> <dest>: the body of the first ```nginx fence that holds a
# whole configuration (an events block), so the one-line snippets do not match.
first_block() {
    awk '
        /^```nginx$/ { on = 1; body = ""; next }
        on && /^```$/ {
            on = 0
            if (body ~ /^events \{/ || body ~ /\nevents \{/) { printf "%s", body; found = 1; exit }
            next
        }
        on { body = body $0 "\n" }
        END { exit !found }
    ' "$1" >"$2"
    [ -s "$2" ]
}

# check <name> <config file>: nginx -t with the module loaded in place of the
# README's placeholder path. Log in $work/out; nginx's status decides.
check() {
    sed "s|^load_module .*;|load_module $MODULE_SO;|" "$2" >"$work/nginx.conf"
    "$NGINX_BIN" -t -p "$work" -c "$work/nginx.conf" -e stderr >"$work/out" 2>&1
}

if ! first_block "$readme" "$work/block.conf"; then
    fail "README has an nginx config block"
else
    pass "README has an nginx config block"
    if check "readme" "$work/block.conf"; then
        pass "the README config passes nginx -t"
    else
        fail "the README config passes nginx -t"
    fi

    # Control: a misspelled directive must turn the check red.
    sed 's/zlibng_comp_level/zlibng_comp_levl/' "$work/block.conf" >"$work/bad.conf"
    if ! check "control" "$work/bad.conf" && grep -q 'unknown directive "zlibng_comp_levl"' "$work/out"; then
        pass "control: a misspelled directive fails nginx -t"
    else
        fail "control: a misspelled directive fails nginx -t"
    fi
fi

[ "$failures" -eq 0 ]
