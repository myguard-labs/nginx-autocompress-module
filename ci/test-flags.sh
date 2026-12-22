#!/usr/bin/env bash
# The request flags must be found in the newest and the oldest supported nginx,
# without cache and PCRE: then the bindings, and in the oldest one the compiler
# too, leave a gap between them. A newer nginx must be refused.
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

# test_flags <version> <sha256>
test_flags() {
    local nginx="$work/$1" stamp="$2 ${args[*]}"
    if [ "$(cat "$nginx/.stamp" 2>/dev/null)" != "$stamp" ]; then
        unpack "$1" "$2" "$nginx"
        make -C "$nginx" -j"$CARGO_BUILD_JOBS" >"$nginx/make.log"
        echo "$stamp" >"$nginx/.stamp"
    fi
    echo "== nginx $1"
    NGINX_BUILD_DIR="$nginx/objs" cargo build --locked --release --manifest-path "$ROOT/Cargo.toml"
    NGINX_BIN="$nginx/objs/nginx" \
        MODULE_SO="$CARGO_TARGET_DIR/release/libngx_http_zlibng_filter_module.so" \
        python3 "$ROOT/ci/test_flags.py"
}

test_flags "$NGINX_VERSION" "$NGINX_SHA256"
test_flags "$OLDEST_NGINX_VERSION" "$OLDEST_NGINX_SHA256"

# The next version number, in a new directory: cargo would reuse the bindings.
newer="$(mktemp -d)"
trap 'rm -rf "$newer"' EXIT
unpack "$NGINX_VERSION" "$NGINX_SHA256" "$newer/nginx"
perl -pi -e 's/^(#define nginx_version\s+)(\d+)/$1 . ($2 + 1)/e' "$newer/nginx/src/core/nginx.h"
if NGINX_BUILD_DIR="$newer/nginx/objs" \
    cargo check --locked --manifest-path "$ROOT/Cargo.toml" >"$newer/check.log" 2>&1; then
    echo "error: the module builds for an nginx newer than $NGINX_VERSION" >&2
    exit 1
fi
if ! grep -q 'this module is checked with nginx .* only' "$newer/check.log"; then
    echo "error: build failed without the expected message:" >&2
    tail -30 "$newer/check.log" >&2
    exit 1
fi
echo "newer nginx refused: ok"
