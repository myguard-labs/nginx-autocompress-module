#!/usr/bin/env bash
# The checks that CI runs, as stages. The workflows call this same script.
#
#   ci/run.sh                 build, clippy, unit, test and valgrind; asan and fuzz
#                             need nightly Rust
#   ci/run.sh <stage>...      only these, in this order; the first is usually build
#
# Stages: build, clippy, unit, test, cache_turbo, http3, valgrind, asan, fuzz, comparison, coverage, clang.
# NGINX=stable or NGINX=oldest takes another nginx than the mainline one, NGINX=angie
# takes Angie. comparison builds the servers that it needs itself.
#
# The test stage runs its parts side by side; CHECK_JOBS sets how many at once, 1 is
# one after the other. CARGO_BUILD_JOBS (default 8) bounds the compile jobs.
# clippy and unit that come before test run as parts of it.
# TEST_PROFILE=quick selects the request and configuration checks used in PR CI.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/tools/env.sh"
cd "$ROOT"
# What run_parts has running, for stop_parts.
declare -A running=()
# The stages that the test stage runs as its own parts.
beside=()
export NGINX_BIN MODULE_SO
TARGET="$(rustc -vV | sed -n "s/^host: //p")"
# The test files that need a server, each ci/t/test_<name>.py. memory is first: it
# is long, and the test stage starts its parts in this order.
REQUEST_TESTS=(memory body cache coexist gzip_handlers comparison header breach_guard config harness http2 proxy_cache protocol acme request autocompress automatic slice legacy static precompress dictionaries dictionary_rollout upstream decompress readme compare selector)
# Those that also run for the other codings, see ci/t/codings.py. deflate only has headers of
# its own.
CODED_TESTS=({zstd,br}:{body,slice,header,http2,protocol} deflate:{header,protocol})
# Memory for one part of the test stage, a module build being the largest.
PART_MIB=768

stage_build() {
    ./ci/tools/build-nginx.sh
    build_module "$MODULE_SO" cargo build --locked --release
    ./ci/tools/check-symbols.sh
}

stage_clippy() {
    cargo clippy --locked --workspace --all-targets -- -D warnings
    # zstd and Brotli are features: without one or both the module builds too.
    local features
    for features in "" brotli zstd brotli,zstd,test-directive; do
        cargo clippy --locked --no-default-features --features "$features" -- -D warnings
    done
    # The oldest Rust that Cargo.toml promises.
    CARGO_TARGET_DIR="$ROOT/target/oldest" cargo "+$RUST_OLDEST" check --locked
}

stage_unit() {
    cargo test --locked -p autocompress-unit
}

# Ends every part that still runs, with all that it started. Each part leads its own
# process group.
stop_parts() {
    local pid
    for pid in "${!running[@]}"; do
        kill -TERM -- "-$pid" 2>/dev/null || true
    done
    # Time to clean up, then no more waiting.
    for pid in "${!running[@]}"; do
        for _ in {1..150}; do
            kill -0 -- "-$pid" 2>/dev/null || break
            sleep 0.1
        done
        kill -KILL -- "-$pid" 2>/dev/null || true
    done
    running=()
    rm -rf "${parts_dir:?}"
}

# run_parts <at a time> <command>...: the commands side by side. Each one's output is
# printed whole when it ends, and those that failed are added to FAILED.
run_parts() {
    local jobs="$1" next=0 pid i status seconds label
    shift
    local parts=("$@") command
    running=() # process ID: index in parts
    parts_dir="$(mktemp -d)"
    trap stop_parts EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    while [ "$next" -lt "${#parts[@]}" ] || [ "${#running[@]}" -gt 0 ]; do
        while [ "$next" -lt "${#parts[@]}" ] && [ "${#running[@]}" -lt "$jobs" ]; do
            # It is there to print, even if the part is killed before it writes.
            : >"$parts_dir/$next.out"
            # Job control for this one: a process group, and SIGINT not ignored.
            set -m
            (
                read -ra command <<<"${parts[next]}"
                SECONDS=0
                # Not behind "||", which would switch errexit off in a function.
                set +e
                (
                    set -e
                    "${command[@]}"
                ) </dev/null >"$parts_dir/$next.out" 2>&1
                status=$?
                echo "$status $SECONDS" >"$parts_dir/$next.status"
            ) &
            running[$!]="$next"
            set +m
            next=$((next + 1))
        done
        # Only waits; the exit statuses are in the files.
        wait -n || true
        for pid in "${!running[@]}"; do
            if kill -0 "$pid" 2>/dev/null; then
                continue
            fi
            i="${running[$pid]}"
            unset "running[$pid]"
            # No file: the part was killed before it could write one.
            status=unknown seconds="?"
            if [ -f "$parts_dir/$i.status" ]; then
                read -r status seconds <"$parts_dir/$i.status" || status=unknown
            fi
            label="${parts[i]#with_filters }"
            label="${label/#stage_/stage }"
            echo "== $label: $seconds s, exit status $status"
            cat "$parts_dir/$i.out"
            [ "$status" = 0 ] || FAILED+=("$label")
        done
    done
    rm -rf "${parts_dir:?}"
    trap - EXIT INT TERM
}

# with_filters <command>...: build the standalone filters and fixtures before the command.
# Callers wait for the shared build and reuse its results.
with_filters() {
    mkdir -p .build
    flock .build/filters.lock ./ci/tools/build-filter.sh zstd brotli incompatible incompatible-order redirected-gzip
    "$@"
}

stage_cache_turbo() {
    local cache_turbo="$ROOT/.build/cache-turbo"
    ./ci/tools/build-filter.sh cache-turbo cache-turbo-misordered zstd brotli
    CACHE_TURBO_SO="$cache_turbo/ngx_http_cache_turbo_module.so" \
        CACHE_TURBO_MISORDERED_SO="$cache_turbo-misordered/ngx_http_cache_turbo_module.so" \
        CACHE_TURBO_GUIDE="$cache_turbo/autocompress.md" python3 ci/t/test_cache_turbo.py
}

# Compression over HTTP/3: a server of its own, built with QUIC, a module built against it,
# and the client that ci/t/http3-requirements.txt pins, in a virtual environment.
stage_http3() {
    ./ci/tools/build-nginx.sh quic
    local module="$ROOT/target/quic/release/${MODULE_SO##*/}" venv="$ROOT/.build/http3-venv"
    NGINX_BUILD_DIR="$NGINX_DIR-quic/objs" CARGO_TARGET_DIR="$ROOT/target/quic" \
        build_module "$module" cargo build --locked --release
    # Cleared: pip does not check the hashes of what is installed already.
    python3 -m venv --clear "$venv"
    "$venv/bin/pip" install --quiet --require-hashes --only-binary=:all: \
        -r ci/t/http3-requirements.txt
    NGINX_BIN="$NGINX_DIR-quic/objs/${NGINX_BIN##*/}" MODULE_SO="$module" \
        "$venv/bin/python3" ci/t/test_http3.py
}

stage_test() {
    local profile="${TEST_PROFILE:-full}"
    case "$profile" in
        full)
            # The build variants share the tarballs, so fetch them first.
            unpack_nginx "$NGINX_RELEASE" "$NGINX_SHA256"
            unpack_nginx "nginx-$NGINX_OLDEST" "$NGINX_OLDEST_SHA256"
            ;;
        quick) ;;
        *) echo "error: TEST_PROFILE must be full or quick" >&2; return 2 ;;
    esac

    # The filter that test_autocompress.py loads, in both profiles.
    ./ci/tools/build-filter.sh replaced-value

    # The request tests first: all but one are short, so the builds start soon.
    local variants variant name jobs compile parts=()
    for name in "${REQUEST_TESTS[@]}"; do
        if [[ $profile == quick && $name =~ ^(memory|coexist|gzip_handlers|acme|legacy|readme)$ ]]; then
            continue
        fi
        # Only these load the other modules, so only they wait for their build.
        if [[ $name =~ ^(coexist|gzip_handlers|legacy|readme)$ ]]; then
            parts+=("with_filters python3 ci/t/test_$name.py")
        else
            parts+=("python3 ci/t/test_$name.py")
        fi
    done
    if [[ $profile == quick && ${README_EXAMPLES:-false} == true ]]; then
        parts+=("with_filters python3 ci/t/test_readme.py Readme AccessLog")
    fi
    for name in "${CODED_TESTS[@]}"; do
        if [[ $profile == quick && ${name#*:} == body ]]; then
            continue
        fi
        parts+=("env CODING=${name%:*} python3 ci/t/test_${name#*:}.py")
    done
    parts+=("python3 ci/t/test_cdn_check.py" "python3 ci/t/test_dashboard.py"
        "python3 ci/t/test_matrix_ran.py" "python3 ci/t/test_offline_replay.py"
        "python3 ci/t/test_bench.py" "python3 ci/tools/test_memcheck_env.py")
    if [ "$profile" = full ]; then
        # The settings matrix runs the named tests of other files too, with the filters.
        parts+=("with_filters python3 ci/t/test_matrix.py")
        # Start memory first, then Clippy and unit tests.
        parts=("${parts[0]}" "${beside[@]/#/stage_}" "${parts[@]:1}")
        variants="$(./ci/t/test-flags.sh --list)"
        for variant in $variants; do
            parts+=("./ci/t/test-flags.sh $variant")
        done
        parts+=(./ci/t/test-no-gzip.sh ./ci/t/test-defines.sh)
    else
        parts+=("python3 ci/t/test_matrix.py")
        parts=("${beside[@]/#/stage_}" "${parts[@]}")
    fi
    beside=()
    parts+=(./ci/t/test-config.sh "python3 ci/t/bench.py --rounds 0")

    # The matrix cannot report that nothing runs it, so this stage does: the matrix
    # writes here how many of its scenarios passed a case.
    local ran="$ROOT/.build/matrix-ran"
    mkdir -p "$ROOT/.build"
    rm -f "$ran"

    FAILED=()
    jobs="$(python3 ci/tools/memcheck.py --jobs "$PART_MIB")"
    echo "== ${#parts[@]} parts, $jobs at a time"
    # At most ten parts compile (test-flags.sh, test-no-gzip.sh, test-defines.sh, the
    # other modules, clippy and unit). Side by side each gets half the jobs, rounded up.
    compile="$CARGO_BUILD_JOBS"
    [ "$jobs" -eq 1 ] || compile=$(((compile + 1) / 2))
    MATRIX_RAN="$ran" CARGO_BUILD_JOBS="$compile" run_parts "$jobs" "${parts[@]}"
    grep -qsx '[1-9][0-9]*' "$ran" || FAILED+=("settings matrix: no scenario ran")
    if [ "${#FAILED[@]}" -gt 0 ]; then
        printf 'failed: %s\n' "${FAILED[@]}" >&2
        return 1
    fi
}

request_tests() {
    local name
    for name in "${REQUEST_TESTS[@]}"; do
        python3 "ci/t/test_$name.py"
    done
    for name in "${CODED_TESTS[@]}"; do
        CODING="${name%:*}" python3 "ci/t/test_${name#*:}.py"
    done
}

stage_valgrind() {
    ./ci/tools/build-nginx.sh valgrind
    ./ci/tools/build-filter.sh zstd brotli incompatible redirected-gzip
    ./ci/tools/build-filter.sh replaced-value
    NGINX_BIN="$NGINX_DIR-valgrind/objs/${NGINX_BIN##*/}" python3 ci/tools/memcheck.py valgrind
}

stage_asan() {
    ./ci/tools/build-nginx.sh plain asan
    ./ci/tools/build-filter.sh zstd brotli incompatible redirected-gzip
    ./ci/tools/build-filter.sh replaced-value
    local module="$ROOT/target/asan/$TARGET/release/${MODULE_SO##*/}"
    NGINX_BUILD_DIR="$NGINX_DIR-asan/objs" CARGO_TARGET_DIR="$ROOT/target/asan" \
        CC=clang CFLAGS="-fsanitize=address -fno-omit-frame-pointer -g" \
        RUSTFLAGS=-Zsanitizer=address ASAN_OPTIONS=detect_leaks=0 \
        build_module "$module" cargo "+$RUST_NIGHTLY" build --locked --release --target "$TARGET"
    NGINX_BIN="$NGINX_DIR-asan/objs/${NGINX_BIN##*/}" MODULE_SO="$module" \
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
        cargo "+$RUST_NIGHTLY" build --locked --release -p autocompress-fuzz --target "$TARGET"
    local seconds="${FUZZ_SECONDS:-60}"
    fuzz_target compressor .build/corpus ci/fuzz/regressions "$seconds"
    fuzz_target brotli .build/corpus-brotli ci/fuzz/regressions/brotli "$seconds"
    fuzz_target zstd .build/corpus-zstd ci/fuzz/regressions/zstd "$seconds"
    fuzz_target decode .build/corpus-decode ci/fuzz/regressions/decode "$seconds"
    # Small parsers, for which ten minutes is enough. The compressor also reads the files
    # in the subdirectories, which does no harm.
    [ "$seconds" -le 600 ] || seconds=600
    fuzz_target accept .build/corpus-accept ci/fuzz/regressions/accept "$seconds"
    fuzz_target frame .build/corpus-frame ci/fuzz/regressions/frame "$seconds"
}

# fuzz_target <program> <corpus> <inputs that failed before> <seconds>
fuzz_target() {
    local program="$ROOT/target/fuzz/$TARGET/release/$1"
    # A run on files executes each of them once. *.* leaves a subdirectory out.
    "$program" "$3"/*.*
    if [ "$4" -gt 0 ]; then
        mkdir -p "$2" .build/crashes
        "$program" -max_total_time="$4" -max_len=512 -timeout=10 -print_final_stats=1 \
            -artifact_prefix="$ROOT/.build/crashes/$1-" "$2" "$3"
    fi
}

# The README's comparison table: nginx with the zlib-ng patch, and gzip_disable
# degradation.
stage_comparison() {
    ./ci/tools/build-comparison.sh
    local servers="$ROOT/.build/comparison"
    NGINX_BIN="$servers/stock/objs/nginx" python3 ci/t/test_comparison_patch.py Degradation
    NGINX_BIN="$servers/patched/objs/nginx" python3 ci/t/test_comparison_patch.py
}

# The README's build with clang, and the request tests that see the compressor most, and the
# decoders: link-time optimisation moves their code too. In a subshell, because of the exports.
stage_clang() (
    ./ci/tools/build-nginx.sh
    ./ci/tools/build-filter.sh replaced-value
    export CC=clang CFLAGS=-flto RUSTFLAGS=-Clinker-plugin-lto CARGO_TARGET_DIR="$ROOT/target/clang"
    MODULE_SO="$CARGO_TARGET_DIR/$TARGET/release/${MODULE_SO##*/}"
    build_module "$MODULE_SO" cargo build --locked --release --target "$TARGET"
    ./ci/tools/check-symbols.sh "$MODULE_SO"
    for name in body header config decompress; do
        python3 "ci/t/test_$name.py"
    done
)

# shellcheck source=ci/tools/coverage.sh
source "$ROOT/ci/tools/coverage.sh"

stage_coverage() {
    run_coverage
}

if [ "$#" -eq 0 ]; then
    set -- build clippy unit test valgrind
fi
for stage in "$@"; do
    declare -F "stage_$stage" >/dev/null || { echo "error: no stage $stage" >&2; exit 2; }
done
while [ "$#" -gt 0 ]; do
    stage="$1"
    shift
    if [[ $stage =~ ^(clippy|unit)$ && " $* " == *" test "* ]]; then
        beside+=("$stage")
        continue
    fi
    echo "== stage $stage"
    "stage_$stage"
done
