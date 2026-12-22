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
./ci/test-config.sh
./ci/test-readme.sh
./ci/test-no-gzip.sh
./ci/test-flags.sh
export NGINX_BIN MODULE_SO
python3 ci/test_config.py
python3 ci/test_header.py
python3 ci/test_body.py
python3 ci/test_cache.py
python3 ci/test_coexist.py
python3 ci/test_memory.py
python3 ci/valgrind.py
python3 ci/bench.py --rounds 0
