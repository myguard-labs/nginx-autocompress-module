#!/usr/bin/env bash
# Build the unpatched, checksum-pinned test nginx, or Angie with NGINX=angie, under .build/.
#
#   ci/tools/build-nginx.sh [plain|quic|valgrind|asan]...    default: plain
# quic is plain with HTTP/3, for ci/t/test_http3.py.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

# build <directory> [<compiler options, one argument> [<configure argument>...]]
build() {
    local dir="$1" cc_opt="${2:-}" cc="${CC:-cc}" arg
    local args=(--with-compat --with-http_sub_module --with-http_gunzip_module
        --with-http_gzip_static_module --with-http_ssl_module --with-http_v2_module
        --with-http_addition_module --with-http_slice_module "${@:3}")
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
    if [ "${CI_TESTKIT:-}" = required ] && [ "$dir" = "$NGINX_DIR" ] && [ "$NGINX" = mainline ]; then
        [ -f "$dir/objs/ngx_http_test_ref_module.so" ] || rm -f "$dir/.stamp"
    fi
    if [ -x "$dir/objs/${NGINX_BIN##*/}" ] && built "$dir" "$stamp"; then return; fi
    configure_nginx "$NGINX_RELEASE" "$NGINX_SHA256" "$dir" "${args[@]}"
    make -C "$dir" -j"$CARGO_BUILD_JOBS" >"$dir/make.log"
    echo "$stamp" >"$dir/.stamp"
}

# In the last two every pool allocation is one malloc, so that the tool sees where
# each one ends.
for kind in "${@:-plain}"; do
    case "$kind" in
        plain)
            if [ "${CI_TESTKIT:-}" = required ] && [ "$NGINX" = mainline ]; then
                addon="$("$ROOT/ci/tools/testkit.sh" prepare)"
                build "$NGINX_DIR" "" "--add-dynamic-module=$addon"
            else
                build "$NGINX_DIR"
            fi ;;
        quic) build "$NGINX_DIR-quic" "" --with-http_v3_module ;;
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
