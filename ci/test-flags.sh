#!/usr/bin/env bash
# The module must use the right request flags in an nginx without cache and PCRE,
# which moves them: the newest, the oldest supported one, and one with a flag that
# no nginx has yet. An older nginx must be refused.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

work="$ROOT/.build/flags"
args=(--without-http-cache --without-pcre --without-http_rewrite_module)
export CARGO_TARGET_DIR="$ROOT/target/flags"

# unpack <version> <sha256> <directory>: a checked, configured nginx source.
unpack() {
    local tarball="$ROOT/.build/nginx-$1.tar.gz"
    if [ ! -f "$tarball" ]; then
        curl -sSfL --retry 3 --max-time 300 -o "$tarball.part" "https://nginx.org/download/nginx-$1.tar.gz"
        mv "$tarball.part" "$tarball"
    fi
    echo "$2  $tarball" | sha256sum --check --status || {
        echo "error: sha256 mismatch for $tarball" >&2
        exit 1
    }
    rm -rf "$3"
    mkdir -p "$3"
    tar -xzf "$tarball" -C "$3" --strip-components=1
    (cd "$3" && ./configure "${args[@]}" >configure.log)
}

# test_flags <version> <sha256> [<perl expression for ngx_http_request.h>]
test_flags() {
    local nginx="$work/$1${3:+-changed}" stamp="$2 ${args[*]} ${3:-}"
    if [ "$(cat "$nginx/.stamp" 2>/dev/null)" != "$stamp" ]; then
        unpack "$1" "$2" "$nginx"
        [ -z "${3:-}" ] || perl -pi -e "$3" "$nginx/src/http/ngx_http_request.h"
        make -C "$nginx" -j"$CARGO_BUILD_JOBS" >"$nginx/make.log"
        echo "$stamp" >"$nginx/.stamp"
    fi
    echo "== nginx $1 ${3:-}"
    NGINX_BUILD_DIR="$nginx/objs" cargo build --locked --release --manifest-path "$ROOT/Cargo.toml"
    NGINX_BIN="$nginx/objs/nginx" \
        MODULE_SO="$CARGO_TARGET_DIR/release/libngx_http_zlibng_filter_module.so" \
        python3 "$ROOT/ci/test_flags.py"
}

test_flags "$NGINX_VERSION" "$NGINX_SHA256"
test_flags "$OLDEST_NGINX_VERSION" "$OLDEST_NGINX_SHA256"
# shellcheck disable=SC2016  # perl's variables
test_flags "$NGINX_VERSION" "$NGINX_SHA256" \
    's/^(\s+unsigned\s+)gzip_tested:1;/$1new_flag:1;\n$&/ and $n++; END { $n == 1 or die "no flag added" }'

# An older version number, in a new directory: cargo would reuse the bindings.
older="$(mktemp -d)"
trap 'rm -rf "$older"' EXIT
unpack "$OLDEST_NGINX_VERSION" "$OLDEST_NGINX_SHA256" "$older/nginx"
perl -pi -e 's/^(#define nginx_version\s+)(\d+)/$1 . ($2 - 1)/e' "$older/nginx/src/core/nginx.h"
if NGINX_BUILD_DIR="$older/nginx/objs" \
    cargo check --locked --manifest-path "$ROOT/Cargo.toml" >"$older/check.log" 2>&1; then
    echo "error: the module builds for an nginx older than $OLDEST_NGINX_VERSION" >&2
    exit 1
fi
if ! grep -q "this module needs nginx $OLDEST_NGINX_VERSION or later" "$older/check.log"; then
    echo "error: build failed without the expected message:" >&2
    tail -30 "$older/check.log" >&2
    exit 1
fi
echo "older nginx refused: ok"
