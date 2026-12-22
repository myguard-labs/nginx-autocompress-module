#!/usr/bin/env bash
# Every check CI runs; developers run the same script.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
cd "$ROOT"

./ci/build-nginx.sh
./ci/build-zstd.sh
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo deny check
cargo build --locked --release
./ci/check-symbols.sh

# Valgrind takes about half of the time, so it runs beside all that follows,
# none of which rebuilds the module it loads. Its output is printed at the end,
# also when another check fails first, so that nothing is left running.
export NGINX_BIN MODULE_SO
log="$ROOT/.build/valgrind.log"
NGINX_BIN="$VALGRIND_NGINX_DIR/objs/nginx" python3 ci/valgrind.py >"$log" 2>&1 &
valgrind=$!
report() {
    local status=0
    wait "$valgrind" || status=$?
    echo "== Valgrind, exit status $status"
    cat "$log"
    return "$status"
}
trap report EXIT

./ci/test-config.sh
./ci/test-readme.sh
./ci/test-no-gzip.sh
./ci/test-flags.sh
python3 ci/test_config.py
python3 ci/test_header.py
python3 ci/test_body.py
python3 ci/test_cache.py
python3 ci/test_coexist.py
python3 ci/test_memory.py
python3 ci/bench.py --rounds 0
trap - EXIT
report
