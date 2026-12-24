#!/usr/bin/env bash
# The module must use the right request flags in an nginx without cache and PCRE,
# which moves them: the newest, the oldest supported one, and one with a flag that
# no nginx has yet. An older nginx must be refused.
#
#   ci/t/test-flags.sh [<variant>...]   default: all variants, one after the other
#   ci/t/test-flags.sh --list           the variants
#
# Each variant has its own build directories, so ci/run.sh runs them side by side.
# Only older, which just runs cargo check, shares target/check with test-no-gzip.sh:
# what both need is compiled once, and the one that starts second waits for the lock.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../tools/env.sh"

work="$ROOT/.build/flags"
args=(--without-http-cache --without-pcre --without-http_rewrite_module)
variants=(current oldest changed older)

# configure <release> <sha256> <directory>
configure() {
    unpack_nginx "$@"
    (cd "$3" && ./configure "${args[@]}" >configure.log)
}

# test_flags <release> <sha256> [<perl expression for ngx_http_request.h>]
test_flags() {
    local nginx="$work/$variant-$1" stamp="$2 ${args[*]} ${3:-}"
    if [ "$(cat "$nginx/.stamp" 2>/dev/null)" != "$stamp" ]; then
        configure "$1" "$2" "$nginx"
        [ -z "${3:-}" ] || perl -pi -e "$3" "$nginx/src/http/ngx_http_request.h"
        make -C "$nginx" -j"$CARGO_BUILD_JOBS" >"$nginx/make.log"
        echo "$stamp" >"$nginx/.stamp"
    fi
    echo "== $1 ${3:-}"
    NGINX_BUILD_DIR="$nginx/objs" cargo build --locked --release --manifest-path "$ROOT/Cargo.toml"
    NGINX_BIN="$nginx/objs/${1%%-*}" \
        MODULE_SO="$CARGO_TARGET_DIR/release/libngx_http_zlibng_filter_module.so" \
        python3 "$ROOT/ci/t/test_flags.py"
}

# An older version number, in a new directory: cargo would reuse the bindings.
test_older() {
    older="$(mktemp -d)"
    trap 'rm -rf "$older"' EXIT
    configure "nginx-$NGINX_OLDEST" "$NGINX_OLDEST_SHA256" "$older/nginx"
    perl -pi -e 's/^(#define nginx_version\s+)(\d+)/$1 . ($2 - 1)/e' "$older/nginx/src/core/nginx.h"
    if NGINX_BUILD_DIR="$older/nginx/objs" \
        cargo check --locked --manifest-path "$ROOT/Cargo.toml" >"$older/check.log" 2>&1; then
        echo "error: the module builds for an nginx older than $NGINX_OLDEST" >&2
        exit 1
    fi
    if ! grep -q "this module needs nginx $NGINX_OLDEST or later" "$older/check.log"; then
        echo "error: build failed without the expected message:" >&2
        tail -30 "$older/check.log" >&2
        exit 1
    fi
    echo "older nginx refused: ok"
}

if [ "${1:-}" = --list ]; then
    printf '%s\n' "${variants[@]}"
    exit 0
fi
[ "$#" -gt 0 ] || set -- "${variants[@]}"
for variant; do
    export CARGO_TARGET_DIR="$ROOT/target/flags/$variant"
    case "$variant" in
        current) test_flags "$NGINX_RELEASE" "$NGINX_SHA256" ;;
        oldest) test_flags "nginx-$NGINX_OLDEST" "$NGINX_OLDEST_SHA256" ;;
        changed)
            # shellcheck disable=SC2016  # perl's variables
            test_flags "$NGINX_RELEASE" "$NGINX_SHA256" \
                's/^(\s+unsigned\s+)gzip_tested:1;/$1new_flag:1;\n$&/ and $n++; END { $n == 1 or die "no flag added" }'
            ;;
        older) CARGO_TARGET_DIR="$ROOT/target/check" test_older ;;
        *) echo "error: no variant $variant" >&2; exit 2 ;;
    esac
done
