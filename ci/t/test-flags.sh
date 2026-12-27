#!/usr/bin/env bash
# The module must use the right request flags in an nginx without cache and PCRE,
# which moves them: the newest, the oldest supported one, and one with a flag that
# no nginx has yet. An older nginx and an incompatible gzip descriptor are refused.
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
variants=(current oldest changed older incompatible-gzip)

# test_flags <test class> <release> <sha256> [<source path> <perl expression>]
test_flags() {
    local tests="$1"
    shift
    local nginx="$work/$variant-$1" stamp="$2 ${args[*]} ${3:-} ${4:-}"
    if ! built "$nginx" "$stamp"; then
        configure_nginx "$1" "$2" "$nginx" "${args[@]}"
        [ -z "${3:-}" ] || perl -0777 -pi -e "$4" "$nginx/$3"
        make -C "$nginx" -j"$CARGO_BUILD_JOBS" >"$nginx/make.log"
        echo "$stamp" >"$nginx/.stamp"
    fi
    echo "== $1 ${3:-}"
    NGINX_BUILD_DIR="$nginx/objs" cargo build --locked --release --manifest-path "$ROOT/Cargo.toml"
    NGINX_BIN="$nginx/objs/${1%%-*}" \
        MODULE_SO="$CARGO_TARGET_DIR/release/libngx_http_autocompress_filter_module.so" \
        python3 "$ROOT/ci/t/test_flags.py" "$tests"
}

# An older version number, in a new directory: cargo would reuse the bindings.
test_older() {
    older="$(mktemp -d)"
    trap 'rm -rf "$older"' EXIT
    configure_nginx "nginx-$NGINX_OLDEST" "$NGINX_OLDEST_SHA256" "$older/nginx" "${args[@]}"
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
        current) test_flags Flags "$NGINX_RELEASE" "$NGINX_SHA256" ;;
        oldest) test_flags Flags "nginx-$NGINX_OLDEST" "$NGINX_OLDEST_SHA256" ;;
        changed)
            # shellcheck disable=SC2016  # perl's variables
            test_flags Flags "$NGINX_RELEASE" "$NGINX_SHA256" src/http/ngx_http_request.h \
                's/^([ \t]+unsigned[ \t]+)gzip_tested:1;/$1new_flag:1;\n$&/mg == 1 or die "expected one gzip_tested field"'
            ;;
        older) CARGO_TARGET_DIR="$ROOT/target/check" test_older ;;
        incompatible-gzip)
            # shellcheck disable=SC2016  # perl's variables
            test_flags IncompatibleGzip "$NGINX_RELEASE" "$NGINX_SHA256" \
                src/http/modules/ngx_http_gzip_filter_module.c \
                's/(\{ ngx_string\("gzip"\),[^{}]*?ngx_conf_set_flag_slot,\s+)NGX_HTTP_LOC_CONF_OFFSET(?=,\s+offsetof\(ngx_http_gzip_conf_t, enable\),)/${1}NGX_HTTP_SRV_CONF_OFFSET/g == 1 or die "expected one gzip descriptor"'
            ;;
        *) echo "error: no variant $variant" >&2; exit 2 ;;
    esac
done
