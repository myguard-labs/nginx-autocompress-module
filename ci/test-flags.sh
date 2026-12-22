#!/usr/bin/env bash
# The request flags must be found in an nginx whose options move them: without
# cache and PCRE the bindings leave a gap that the compiler does not.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

work="$ROOT/.build/flags"
nginx="$work/nginx-$NGINX_VERSION"
args=(--without-http-cache --without-pcre --without-http_rewrite_module)
stamp="$NGINX_SHA256 ${args[*]}"
if [ ! -x "$nginx/objs/nginx" ] || [ "$(cat "$nginx/.stamp" 2>/dev/null)" != "$stamp" ]; then
    rm -rf "$work"
    mkdir -p "$work"
    tar -xzf "$ROOT/.build/nginx-$NGINX_VERSION.tar.gz" -C "$work"
    (cd "$nginx" && ./configure "${args[@]}" >configure.log && make -j"$CARGO_BUILD_JOBS" >make.log)
    echo "$stamp" >"$nginx/.stamp"
fi

export NGINX_BUILD_DIR="$nginx/objs"
export CARGO_TARGET_DIR="$ROOT/target/flags"
cargo build --locked --release --manifest-path "$ROOT/Cargo.toml"
export NGINX_BIN="$nginx/objs/nginx"
export MODULE_SO="$CARGO_TARGET_DIR/release/libngx_http_zlibng_filter_module.so"
python3 "$ROOT/ci/test_flags.py"
