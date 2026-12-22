#!/usr/bin/env bash
# Build the unpatched, checksum-pinned test nginx under .build/, and a second one
# for Valgrind.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

# build <directory> [<configure argument>...]
build() {
    local dir="$1"
    local args=(--with-compat --with-http_sub_module --with-http_gunzip_module
        --with-http_gzip_static_module "${@:2}")
    local stamp="$NGINX_SHA256 ${args[*]}"
    if [ -x "$dir/objs/nginx" ] && [ "$(cat "$dir/.stamp" 2>/dev/null)" = "$stamp" ]; then
        return
    fi
    unpack_nginx "$NGINX_VERSION" "$NGINX_SHA256" "$dir"
    cd "$dir"
    ./configure "${args[@]}" >configure.log
    make -j"$CARGO_BUILD_JOBS" >make.log
    echo "$stamp" >.stamp
}

build "$NGINX_DIR"
# One malloc for every pool allocation: Valgrind then sees where each one ends.
build "$VALGRIND_NGINX_DIR" --with-cc-opt=-DNGX_DEBUG_PALLOC=1
