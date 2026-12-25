#!/usr/bin/env bash
# A build without the defines that .cargo/config.toml has for zstd and Brotli must fail and
# say why: so it is on a target that the file does not know, or if cargo does not read it.
# It shares target/check with test-no-gzip.sh.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../tools/env.sh"

target="$(rustc -vV | sed -n "s/^host: //p" | tr - _)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# refused <define that is missing> <the options instead>
refused() {
    # A variable from outside goes before the one in .cargo/config.toml.
    if env "CFLAGS_$target=$2" CARGO_TARGET_DIR="$ROOT/target/check" \
        cargo check --locked --manifest-path "$ROOT/Cargo.toml" >"$work/check.log" 2>&1; then
        echo "error: the build without $1 succeeded" >&2
        exit 1
    fi
    if ! grep -q "the C compiler's options lack -D$1: .* CFLAGS_$target=" "$work/check.log"; then
        echo "error: the build without $1 failed without the expected message:" >&2
        tail -30 "$work/check.log" >&2
        exit 1
    fi
}
refused BROTLI_ENCODER_CLEANUP_ON_OOM ""
refused BROTLI_ENCODER_CLEANUP_ON_OOM "-DZSTD_TRACE=0"
refused ZSTD_TRACE=0 "-DBROTLI_ENCODER_CLEANUP_ON_OOM"
echo "defines check: ok"
