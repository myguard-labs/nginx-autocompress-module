#!/usr/bin/env bash
# Build the pinned myguard zstd filter as a dynamic module for the test nginx,
# for the coexistence tests. Needs ci/build-nginx.sh first and libzstd-dev.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

ZSTD_REPO=https://github.com/myguard-labs/nginx-zstd-module
ZSTD_COMMIT=9847dddf236c45e9f7dab8642f8664986a5134cf

work="$ROOT/.build/zstd"
module="$work/ngx_http_zstd_filter_module.so"
# The same nginx source and configure arguments as the test nginx.
read -r sha args <"$NGINX_DIR/.stamp"
read -ra args <<<"$args"
stamp="$ZSTD_COMMIT $sha ${args[*]}"
if [ -f "$module" ] && [ "$(cat "$work/.stamp" 2>/dev/null)" = "$stamp" ]; then
    exit 0
fi

# Every build starts in a new directory, and in a tree of its own: configuring
# the test nginx's tree would change it.
mkdir -p "$work"
build="$(mktemp -d "$work/build.XXXXXX")"
trap 'rm -rf "$build"' EXIT
git init -q "$build/src"
git -C "$build/src" fetch -q --depth 1 "$ZSTD_REPO" "$ZSTD_COMMIT"
git -C "$build/src" checkout -q --detach FETCH_HEAD

tarball="$ROOT/.build/nginx-$NGINX_VERSION.tar.gz"
echo "$sha  $tarball" | sha256sum --check --status
tar -xzf "$tarball" -C "$build"
cd "$build/nginx-$NGINX_VERSION"
./configure "${args[@]}" --add-dynamic-module="$build/src" >configure.log
make -j"$CARGO_BUILD_JOBS" modules >make.log
rm -f "$work/.stamp"
cp objs/ngx_http_zstd_filter_module.so "$module"
echo "$stamp" >"$work/.stamp"
