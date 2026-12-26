#!/usr/bin/env bash
# A build without the defines that .cargo/config.toml has for zstd and Brotli must fail and
# say why: so it is on a target that the file does not know, or if cargo does not read it.
# It shares target/check with test-no-gzip.sh.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../tools/env.sh"

triple="$(rustc -vV | sed -n 's/^host: //p')"
target="${triple//[-.]/_}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

cd "$ROOT"
brotli="-DBROTLI_ENCODER_CLEANUP_ON_OOM"
zstd="-DZSTD_TRACE=0"
# cc combines these sources. Empty values also override Cargo's [env] defaults.
clean_flags=()
for flags in CFLAGS CPPFLAGS; do
    clean_flags+=("$flags=" "HOST_$flags=" "TARGET_$flags="
        "${flags}_$target=" "${flags}_$triple=")
done

# check <target CFLAGS> <global CPPFLAGS> [<Cargo arguments>...]
check() {
    local cflags="$1" cppflags="$2"
    shift 2
    env "${clean_flags[@]}" "CFLAGS_$target=$cflags" "CPPFLAGS=$cppflags" \
        CARGO_TARGET_DIR="$ROOT/target/check" cargo check --locked "$@" >"$work/check.log" 2>&1
}

# refused <required define> <target CFLAGS> <global CPPFLAGS> [<Cargo arguments>...]
refused() {
    local define="$1"
    shift
    if check "$@"; then
        echo "error: the build without $define succeeded" >&2
        return 1
    fi
    if ! grep -q "the C compiler's options lack -D$define: .* CFLAGS_$target=" "$work/check.log"; then
        echo "error: the build without $define failed without the expected message:" >&2
        tail -30 "$work/check.log" >&2
        return 1
    fi
}

accepted() {
    if ! check "$@"; then
        tail -30 "$work/check.log" >&2
        return 1
    fi
}

# nginx's defines reach src/request.c. Each codec must still be refused when its
# define is missing from its own compiler, even if nginx supplies both defines.
configure_nginx "$NGINX_RELEASE" "$NGINX_SHA256" "$work/nginx" "--with-cc-opt=$brotli $zstd"
failed=0
NGINX_BUILD_DIR="$work/nginx/objs" refused BROTLI_ENCODER_CLEANUP_ON_OOM "" "" \
    --no-default-features --features brotli || failed=1
NGINX_BUILD_DIR="$work/nginx/objs" refused ZSTD_TRACE=0 "" "" \
    --no-default-features --features zstd || failed=1
[ "$failed" -eq 0 ]

refused BROTLI_ENCODER_CLEANUP_ON_OOM "" ""
refused BROTLI_ENCODER_CLEANUP_ON_OOM "$zstd" ""
refused ZSTD_TRACE=0 "$brotli" ""
refused BROTLI_ENCODER_CLEANUP_ON_OOM "-UBROTLI_ENCODER_CLEANUP_ON_OOM" "$brotli $zstd"
refused ZSTD_TRACE=0 "-DZSTD_TRACE=1" "$brotli $zstd"
accepted "$zstd" "$brotli"
accepted "$brotli" "" --no-default-features --features brotli
accepted "$zstd" "" --no-default-features --features zstd
accepted "" "" --no-default-features
echo "defines check: ok"
