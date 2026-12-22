#!/usr/bin/env bash
# A build against nginx without http_gzip must fail and say why.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

work="$ROOT/.build/no-gzip"
rm -rf "$work"
mkdir -p "$work"
tar -xzf "$ROOT/.build/nginx-$NGINX_VERSION.tar.gz" -C "$work"
# Not --with-compat: that defines NGX_HTTP_GZIP whatever modules are built.
(cd "$work/nginx-$NGINX_VERSION" && ./configure --without-http_gzip_module >configure.log)

if NGINX_BUILD_DIR="$work/nginx-$NGINX_VERSION/objs" \
    CARGO_TARGET_DIR="$ROOT/target/no-gzip" \
    cargo check --locked --manifest-path "$ROOT/Cargo.toml" >"$work/check.log" 2>&1; then
    echo "error: build without http_gzip succeeded" >&2
    exit 1
fi
if ! grep -q 'this module needs nginx with http_gzip' "$work/check.log"; then
    echo "error: build failed without the expected message:" >&2
    tail -30 "$work/check.log" >&2
    exit 1
fi
echo "no-gzip check: ok"
