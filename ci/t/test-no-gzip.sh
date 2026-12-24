#!/usr/bin/env bash
# A build against nginx without http_gzip must fail and say why.
# It shares target/check with test-flags.sh older.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../tools/env.sh"

work="$ROOT/.build/no-gzip"
unpack_nginx "$NGINX_RELEASE" "$NGINX_SHA256" "$work"
# With --with-compat, as the README recommends: nginx's headers then look the same as
# with http_gzip.
(cd "$work" && ./configure --with-compat --without-http_gzip_module >configure.log)

if NGINX_BUILD_DIR="$work/objs" \
    CARGO_TARGET_DIR="$ROOT/target/check" \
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
