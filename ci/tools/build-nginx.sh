#!/usr/bin/env bash
# Build the unpatched, checksum-pinned test nginx, or Angie with NGINX=angie, under .build/.
#
#   ci/tools/build-nginx.sh [plain|valgrind|asan]...    default: plain
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

# build <directory> [<compiler options, one argument> [<configure argument>...]]
build() {
    local dir="$1" cc_opt="${2:-}" cc="${CC:-cc}" arg
    local args=(--with-compat --with-http_sub_module --with-http_gunzip_module
        --with-http_gzip_static_module --with-http_ssl_module --with-http_v2_module
        --with-http_addition_module "${@:3}")
    # "gzip_disable degradation" needs its module. Only mainline has it, so that stable,
    # oldest and Angie test the module with an nginx that does not.
    [ "$NGINX" != mainline ] || args+=(--with-http_degradation_module)
    # For ci/t/test_acme.py.
    [ "$NGINX" != angie ] || args+=(--with-http_acme_module)
    for arg in "${@:3}"; do
        [[ $arg != --with-cc=* ]] || cc="${arg#--with-cc=}"
    done
    # gcc 15 and newer reject a table in the HTTP/2 code of the oldest nginx, and
    # nginx builds with -Werror. Only that warning, only there, and only for a
    # compiler that knows it.
    # shellcheck disable=SC2086  # CC can be a command with arguments, as in nginx
    if [ "$NGINX_RELEASE" = "nginx-$NGINX_OLDEST" ] &&
        $cc -Werror -Wno-error=unterminated-string-initialization -x c -E /dev/null \
            >/dev/null 2>&1; then
        cc_opt="${cc_opt:+$cc_opt }-Wno-error=unterminated-string-initialization"
    fi
    # configure takes only the last --with-cc-opt, so there is one.
    [ -z "$cc_opt" ] || args+=("--with-cc-opt=$cc_opt")
    local stamp="$NGINX_SHA256 ${args[*]}"
    if [ -x "$dir/objs/${NGINX_BIN##*/}" ] && [ "$(cat "$dir/.stamp" 2>/dev/null)" = "$stamp" ]; then
        return
    fi
    unpack_nginx "$NGINX_RELEASE" "$NGINX_SHA256" "$dir"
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
        valgrind) build "$NGINX_DIR-valgrind" -DNGX_DEBUG_PALLOC=1 ;;
        # clang, because the module's sanitizer comes from LLVM too. The nginx
        # program provides it to both.
        asan)
            export ASAN_OPTIONS=detect_leaks=0
            build "$NGINX_DIR-asan" \
                "-DNGX_DEBUG_PALLOC=1 -fsanitize=address -fno-omit-frame-pointer -O1 -g" \
                --with-cc=clang --with-ld-opt=-fsanitize=address
            ;;
        *) echo "error: no nginx build $kind" >&2; exit 2 ;;
    esac
done
