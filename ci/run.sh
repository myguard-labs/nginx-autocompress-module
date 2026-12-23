#!/usr/bin/env bash
# The checks that CI runs, as stages. The workflows call this same script.
#
#   ci/run.sh                 every stage of the pull request but asan and fuzz,
#                             which need nightly Rust
#   ci/run.sh <stage>...      only these, in this order; the first is usually build
#
# Stages: build, clippy, unit, test, valgrind, asan, fuzz, coverage. NGINX=stable or
# NGINX=oldest takes another nginx than the mainline one.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/tools/env.sh"
cd "$ROOT"
export NGINX_BIN MODULE_SO
TARGET="$(rustc -vV | sed -n "s/^host: //p")"

stage_build() {
    ./ci/tools/build-nginx.sh
    cargo build --locked --release
    ./ci/tools/check-symbols.sh
}

stage_clippy() {
    cargo clippy --locked --workspace --all-targets -- -D warnings
    # The oldest Rust that Cargo.toml promises.
    CARGO_TARGET_DIR="$ROOT/target/oldest" cargo "+$RUST_OLDEST" check --locked
}

stage_unit() {
    cargo test --locked -p zlibng-unit
}

stage_test() {
    ./ci/tools/build-zstd.sh
    ./ci/t/test-config.sh
    ./ci/t/test-no-gzip.sh
    ./ci/t/test-flags.sh
    request_tests
    python3 ci/t/bench.py --rounds 0
}

request_tests() {
    local name
    for name in config header body cache coexist memory; do
        python3 "ci/t/test_$name.py"
    done
}

stage_valgrind() {
    ./ci/tools/build-nginx.sh valgrind
    ./ci/tools/build-zstd.sh
    NGINX_BIN="$NGINX_DIR-valgrind/objs/nginx" python3 ci/tools/memcheck.py valgrind
}

stage_asan() {
    ./ci/tools/build-nginx.sh plain asan
    ./ci/tools/build-zstd.sh
    NGINX_BUILD_DIR="$NGINX_DIR-asan/objs" CARGO_TARGET_DIR="$ROOT/target/asan" \
        CC=clang CFLAGS="-fsanitize=address -fno-omit-frame-pointer -g" \
        RUSTFLAGS=-Zsanitizer=address ASAN_OPTIONS=detect_leaks=0 \
        cargo "+$RUST_NIGHTLY" build --locked --release --target "$TARGET"
    NGINX_BIN="$NGINX_DIR-asan/objs/nginx" \
        MODULE_SO="$ROOT/target/asan/$TARGET/release/${MODULE_SO##*/}" \
        python3 ci/tools/memcheck.py asan
}

# FUZZ_SECONDS=0 only replays the inputs that failed before.
stage_fuzz() {
    local flags=(-Zsanitizer=address --cfg fuzzing -Cdebug-assertions -Ccodegen-units=1
        # What cargo-fuzz passes to rustc. The last one is needed to link.
        -Cpasses=sancov-module -Cllvm-args=-sanitizer-coverage-level=4
        -Cllvm-args=-sanitizer-coverage-inline-8bit-counters
        -Cllvm-args=-sanitizer-coverage-pc-table
        -Cllvm-args=-sanitizer-coverage-trace-compares
        -Cllvm-args=-asan-globals=false)
    RUSTFLAGS="${flags[*]}" CARGO_TARGET_DIR="$ROOT/target/fuzz" \
        cargo "+$RUST_NIGHTLY" build --locked --release -p zlibng-fuzz --target "$TARGET"
    local program="$ROOT/target/fuzz/$TARGET/release/compressor" seconds="${FUZZ_SECONDS:-60}"
    # A run on files executes each of them once.
    "$program" ci/fuzz/regressions/*.bin
    if [ "$seconds" -gt 0 ]; then
        mkdir -p .build/corpus .build/crashes
        "$program" -max_total_time="$seconds" -max_len=512 -timeout=10 -print_final_stats=1 \
            -artifact_prefix="$ROOT/.build/crashes/" .build/corpus ci/fuzz/regressions
    fi
}

# A report, not a check: which lines of src/*.rs the request tests execute.
stage_coverage() {
    local dir="$ROOT/target/coverage" tools
    tools="$(rustc --print target-libdir)/../bin"
    export LLVM_PROFILE_FILE="$dir/profiles/%p-%m.profraw"
    CARGO_TARGET_DIR="$dir" RUSTFLAGS=-Cinstrument-coverage cargo build --locked --release
    # The build scripts wrote profiles too.
    rm -rf "$dir/profiles"
    local MODULE_SO="$dir/release/${MODULE_SO##*/}"
    ./ci/tools/build-zstd.sh
    request_tests
    "$tools/llvm-profdata" merge -sparse "$dir"/profiles/*.profraw -o "$dir/all.profdata"
    "$tools/llvm-cov" report "$MODULE_SO" -instr-profile="$dir/all.profdata" "$ROOT"/src/*.rs |
        tee "$dir/report.txt"
    "$tools/llvm-cov" show "$MODULE_SO" -instr-profile="$dir/all.profdata" "$ROOT"/src/*.rs \
        >"$dir/lines.txt"
}

if [ "$#" -eq 0 ]; then
    set -- build clippy unit test valgrind
fi
for stage in "$@"; do
    declare -F "stage_$stage" >/dev/null || { echo "error: no stage $stage" >&2; exit 2; }
done
for stage in "$@"; do
    echo "== stage $stage"
    "stage_$stage"
done
