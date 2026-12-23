#!/usr/bin/env bash
# Build the unpatched, checksum-pinned test nginx under .build/.
#
#   ci/tools/build-nginx.sh [plain|valgrind|asan]...    default: plain
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

# build <directory> [<configure argument>...]
build() {
    local dir="$1"
    local args=(--with-compat --with-http_sub_module --with-http_gunzip_module
        --with-http_gzip_static_module --with-http_ssl_module --with-http_v2_module "${@:2}")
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

# In the last two every pool allocation is one malloc, so that the tool sees where
# each one ends.
for kind in "${@:-plain}"; do
    case "$kind" in
        plain) build "$NGINX_DIR" ;;
        valgrind) build "$NGINX_DIR-valgrind" --with-cc-opt=-DNGX_DEBUG_PALLOC=1 ;;
        # clang, because the module's sanitizer comes from LLVM too. The nginx
        # program provides it to both.
        asan)
            export ASAN_OPTIONS=detect_leaks=0
            build "$NGINX_DIR-asan" --with-cc=clang --with-ld-opt=-fsanitize=address \
                --with-cc-opt="-DNGX_DEBUG_PALLOC=1 -fsanitize=address -fno-omit-frame-pointer -O1 -g"
            ;;
        *) echo "error: no nginx build $kind" >&2; exit 2 ;;
    esac
done
