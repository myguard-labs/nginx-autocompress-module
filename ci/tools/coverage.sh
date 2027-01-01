# shellcheck shell=bash
# Coverage-only builds. Sourced by ci/run.sh, which provides the request suites.

coverage_unit() (
    local codecs="$1" features="$2"
    local profiles="$work/unit-$codecs" manifest="$work/unit-$codecs.jsonl"
    local args=(test --locked -p autocompress-unit --no-default-features --features "$features")
    if [ "$smoke" = 1 ]; then
        args+=(--test accept)
    elif [ "$codecs" != default ]; then
        # The complete unit suite assumes both optional encoders are available.
        args+=(--test memory)
        if [ "$codecs" = brotli ]; then args+=(--test dcb); fi
    fi
    mkdir "$profiles"
    export CARGO_TARGET_DIR="$work/unit"
    cargo "+$RUST_NIGHTLY" "${args[@]}" --no-run --message-format=json >"$manifest"
    if [ "$smoke" = 1 ]; then
        args+=(without_an_entry_there_is_only_the_plain_body -- --exact)
    fi
    LLVM_PROFILE_FILE="$profiles/%4m.profraw" cargo "+$RUST_NIGHTLY" "${args[@]}"
    python3 ci/tools/coverage.py collect --baseline "$baseline" --tools "$tools" \
        --nightly "$RUST_NIGHTLY" --profiles "$profiles" --suite "unit$suffix" \
        --profile "$codecs/debug" \
        --output "$report/unit-$codecs.json" --cargo "$manifest"
)

coverage_requests() (
    local codecs="$1" features="$2" encodings="$3"
    local target="$work/module-$codecs" profiles="$work/requests-$codecs"
    local mode base peer object
    local MODULE_SO="$target/release/${MODULE_SO##*/}"
    local testing="${MODULE_SO%/*}/testing/${MODULE_SO##*/}"
    local notes_manifest="$profiles/c-notes" notes=()
    CARGO_TARGET_DIR="$target" CC=gcc CFLAGS='' AUTOCOMPRESS_GCOV=1 \
        build_module "$MODULE_SO" cargo "+$RUST_NIGHTLY" build --locked --release \
            --no-default-features --features "$features"
    mkdir "$profiles"
    export MODULE_SO LLVM_PROFILE_FILE="$profiles/%4m.profraw"
    # nginx clears the worker's environment. Keep the gcov profiles beside their
    # notes under this invocation's fresh build directory for both master and workers.
    unset GCOV_PREFIX GCOV_PREFIX_STRIP
    if [ "$smoke" = 1 ]; then
        python3 ci/t/test_header.py Accepted.test_types
        python3 ci/t/test_automatic.py SetAndForget.test_head_range_and_condition
    elif [ "$codecs" = default ]; then
        ./ci/tools/build-filter.sh zstd brotli incompatible incompatible-order redirected-gzip
        ./ci/tools/build-filter.sh replaced-value
        request_tests
    else
        ./ci/tools/build-filter.sh brotli
        COVERAGE_CODECS="$encodings" python3 ci/t/test_coverage.py
    fi
    for mode in release test-directive; do
        if [ "$mode" = release ]; then
            base="$target" object="$MODULE_SO" peer="$testing"
        else
            base="$target/test-directive" object="$testing" peer="$MODULE_SO"
        fi
        if ! find "$base/release/build" -name "*-request.gcno" -print0 >"$notes_manifest"; then
            echo "coverage: cannot locate C notes for $mode" >&2
            exit 1
        fi
        mapfile -d "" -t notes <"$notes_manifest"
        if [ "${#notes[@]}" -ne 1 ]; then
            echo "coverage: expected one C notes file for $mode, found ${#notes[@]}" >&2
            exit 1
        fi
        python3 ci/tools/coverage.py collect --baseline "$baseline" --tools "$tools" \
            --nightly "$RUST_NIGHTLY" --profiles "$profiles" --suite "real-server$suffix" \
            --profile "$NGINX/$codecs/$mode" \
            --output "$report/$codecs-$mode.json" --server "$NGINX_BIN" \
            --note "${notes[0]}" --peer "$peer" "$object"
        if [[ "$smoke" = 0 && "$NGINX" = mainline && "$codecs" = default && "$mode" = release ]]; then
            python3 ci/tools/coverage.py collect-c-request --baseline "$baseline" \
                --note "${notes[0]}" --module "$object" \
                --server-report "$report/default-release.json" \
                --output "$report/c-unit-request.json"
        fi
    done
)

run_coverage() (
    local smoke="${COVERAGE_SMOKE:-0}" suffix="" tools work report baseline
    if [ "$smoke" = 1 ]; then suffix="-smoke"; fi
    tools="$(rustc "+$RUST_NIGHTLY" --print target-libdir)/../bin"
    report="$ROOT/target/coverage$suffix/$NGINX"
    mkdir -p "$report"
    work="$(mktemp -d "$ROOT/target/coverage-work.XXXXXXXX")"
    trap 'rm -rf "$work"' EXIT
    baseline="$work/source.json"
    python3 ci/tools/coverage.py snapshot "$baseline"
    export LLVM_PROFILE_FILE="$work/build-%m.profraw"
    # Coverage reports only measure workspace sources. Keep dependency mappings
    # out of the instrumented build, including when a dependency is linked in.
    # This stage owns the workspace wrapper. Cargo still nests RUSTC_WRAPPER.
    export RUSTC_WORKSPACE_WRAPPER="$ROOT/ci/tools/coverage-rustc.sh"
    unset CARGO_ENCODED_RUSTFLAGS
    export RUSTFLAGS="-Clink-arg=-Wl,--build-id=sha1"
    ./ci/tools/build-nginx.sh
    if [ "$NGINX" = mainline ] || [ "$smoke" = 1 ]; then
        coverage_unit default brotli,zstd
    fi
    if [ "$NGINX" = mainline ] && [ "$smoke" != 1 ]; then
        coverage_unit brotli brotli
        coverage_unit zstd zstd
        coverage_unit minimal ''
    fi
    coverage_requests default brotli,zstd br,zstd
    if [ "$NGINX" = mainline ] && [ "$smoke" != 1 ]; then
        coverage_requests brotli brotli br
        coverage_requests zstd zstd zstd
        coverage_requests minimal '' ''
    fi
)
