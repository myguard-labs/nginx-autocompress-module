#!/usr/bin/env bash
# Build the pinned brotli filter as a dynamic module for the test nginx, for the
# coexistence tests. Needs ci/tools/build-nginx.sh first.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

# myguard-labs has no brotli module of its own.
BROTLI_REPO=https://github.com/google/ngx_brotli
BROTLI_COMMIT=53e0fb55f250f48fe80c0ddbf6c0f7103cdbaae1
# The library, at the commit that the module's submodule names.
BROTLI_LIB_REPO=https://github.com/google/brotli
BROTLI_LIB_COMMIT=db24a98aed38a16de78cc05ca15cdd8dc2a0d92d

work="$ROOT/.build/brotli"
module="$work/ngx_http_brotli_filter_module.so"
# The same nginx source and configure arguments as the test nginx.
read -r sha args <"$NGINX_DIR/.stamp"
read -ra args <<<"$args"
stamp="$BROTLI_COMMIT $BROTLI_LIB_COMMIT $sha ${args[*]}"
if [ -f "$module" ] && [ "$(cat "$work/.stamp" 2>/dev/null)" = "$stamp" ]; then
    exit 0
fi

# fetch <repository> <commit> <directory>
fetch() {
    git init -q "$3"
    git -C "$3" fetch -q --depth 1 "$1" "$2"
    git -C "$3" checkout -q --detach FETCH_HEAD
}

# Every build starts in a new directory, and in a tree of its own: configuring
# the test nginx's tree would change it.
mkdir -p "$work"
build="$(mktemp -d "$work/build.XXXXXX")"
trap 'rm -rf "$build"' EXIT
fetch "$BROTLI_REPO" "$BROTLI_COMMIT" "$build/src"
fetch "$BROTLI_LIB_REPO" "$BROTLI_LIB_COMMIT" "$build/src/deps/brotli"

# The module links the static libraries from here, into a shared object.
lib="$build/src/deps/brotli"
cmake -S "$lib" -B "$lib/out" -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
    -DCMAKE_POSITION_INDEPENDENT_CODE=ON >"$build/cmake.log"
cmake --build "$lib/out" --parallel "$CARGO_BUILD_JOBS" --target brotlienc >>"$build/cmake.log"

unpack_nginx "$NGINX_VERSION" "$sha" "$build/nginx"
cd "$build/nginx"
./configure "${args[@]}" --add-dynamic-module="$build/src" >configure.log
make -j"$CARGO_BUILD_JOBS" modules >make.log
rm -f "$work/.stamp"
cp objs/ngx_http_brotli_filter_module.so "$module"
echo "$stamp" >"$work/.stamp"
