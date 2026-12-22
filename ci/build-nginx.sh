#!/usr/bin/env bash
# Build the unpatched, checksum-pinned test nginx under .build/.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

tarball="$ROOT/.build/nginx-$NGINX_VERSION.tar.gz"
mkdir -p "$ROOT/.build"
if [ ! -f "$tarball" ]; then
    curl -sSfL --retry 3 --max-time 300 -o "$tarball.part" "https://nginx.org/download/nginx-$NGINX_VERSION.tar.gz"
    mv "$tarball.part" "$tarball"
fi
# Checked on every run: a cached tarball is no more trusted than a new one.
if ! echo "$NGINX_SHA256  $tarball" | sha256sum --check --status; then
    echo "error: sha256 mismatch for $tarball" >&2
    rm -f "$tarball"
    exit 1
fi

args=(--with-compat --with-http_sub_module --with-http_gunzip_module
    --with-http_gzip_static_module)
stamp="$NGINX_SHA256 ${args[*]}"
if [ -x "$NGINX_BIN" ] && [ "$(cat "$NGINX_DIR/.stamp" 2>/dev/null)" = "$stamp" ]; then
    exit 0
fi
rm -rf "$NGINX_DIR"
tar -xzf "$tarball" -C "$ROOT/.build"
cd "$NGINX_DIR"
./configure "${args[@]}" >configure.log
make -j"$CARGO_BUILD_JOBS" >make.log
echo "$stamp" >.stamp
