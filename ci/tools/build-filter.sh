#!/usr/bin/env bash
# Build the pinned zstd and brotli filters as dynamic modules for the test nginx, for
# the coexistence tests. Needs ci/tools/build-nginx.sh first, and libzstd-dev for zstd.
#
#   ci/tools/build-filter.sh zstd|brotli|incompatible|incompatible-order...
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

ZSTD_REPO=https://github.com/myguard-labs/nginx-zstd-module
ZSTD_COMMIT=9847dddf236c45e9f7dab8642f8664986a5134cf
# myguard-labs has no brotli module of its own.
BROTLI_REPO=https://github.com/google/ngx_brotli
BROTLI_COMMIT=53e0fb55f250f48fe80c0ddbf6c0f7103cdbaae1
# The library, at the commit that the module's submodule names.
BROTLI_LIB_REPO=https://github.com/google/brotli
BROTLI_LIB_COMMIT=db24a98aed38a16de78cc05ca15cdd8dc2a0d92d

# fetch <repository> <commit> <directory>
fetch() {
    git init -q "$3"
    git -C "$3" fetch -q --depth 1 "$1" "$2"
    git -C "$3" checkout -q --detach FETCH_HEAD
}

# build_filter zstd|brotli|incompatible|incompatible-order. The subshell owns its
# temporary build directory and cleanup trap.
build_filter() (
    name="$1"
    fixture=""
    so="ngx_http_${name}_filter_module.so"
    case "$name" in
        zstd) commits="$ZSTD_COMMIT" ;;
        brotli) commits="$BROTLI_COMMIT $BROTLI_LIB_COMMIT" ;;
        incompatible|incompatible-order)
            fixture="$ROOT/ci/fixtures/incompatible-zstd${name#incompatible}"
            commits="$(sha256sum "$fixture"/*)"
            so="ngx_http_zstd_filter_module.so"
            ;;
        *) echo "error: no filter $name" >&2; exit 2 ;;
    esac
    work="$ROOT/.build/$name"
    module="$work/$so"
    # The same nginx source and configure arguments as the test nginx.
    read -r sha args <"$NGINX_DIR/.stamp"
    read -ra args <<<"$args"
    if [ "$name" = zstd ]; then
        # Exercise the pinned filter's real context-budget check.
        cc_opt=""
        for arg in "${args[@]}"; do
            [[ $arg != --with-cc-opt=* ]] || cc_opt="${arg#--with-cc-opt=}"
        done
        args+=("--with-cc-opt=${cc_opt:+$cc_opt }-DZSTD_STATIC_LINKING_ONLY")
    fi
    stamp="$commits $sha ${args[*]}"
    if [ -f "$module" ] && built "$work" "$stamp"; then exit 0; fi
    # A failed build leaves no module, not even an older one.
    rm -f "$module" "$work/.stamp"

    # Every build starts in a new directory, and in a tree of its own: configuring
    # the test nginx's tree would change it.
    mkdir -p "$work"
    build="$(mktemp -d "$work/build.XXXXXX")"
    trap 'rm -rf "$build"' EXIT
    if [ "$name" = zstd ]; then
        fetch "$ZSTD_REPO" "$ZSTD_COMMIT" "$build/src"
    elif [ "$name" = brotli ]; then
        fetch "$BROTLI_REPO" "$BROTLI_COMMIT" "$build/src"
        fetch "$BROTLI_LIB_REPO" "$BROTLI_LIB_COMMIT" "$build/src/deps/brotli"
        # The module links the static libraries from here, into a shared object.
        lib="$build/src/deps/brotli"
        cmake -S "$lib" -B "$lib/out" -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
            -DCMAKE_POSITION_INDEPENDENT_CODE=ON >"$build/cmake.log"
        cmake --build "$lib/out" --parallel "$CARGO_BUILD_JOBS" --target brotlienc \
            >>"$build/cmake.log"
    else
        cp -R "$fixture" "$build/src"
    fi

    configure_nginx "$NGINX_RELEASE" "$sha" "$build/nginx" "${args[@]}" \
        --add-dynamic-module="$build/src"
    make -C "$build/nginx" -j"$CARGO_BUILD_JOBS" modules >"$build/nginx/make.log"
    cp "$build/nginx/objs/$so" "$module"
    echo "$stamp" >"$work/.stamp"
)

[ "$#" -gt 0 ] || { echo "usage: $0 zstd|brotli|incompatible|incompatible-order..." >&2; exit 2; }
for name in "$@"; do
    build_filter "$name"
done
