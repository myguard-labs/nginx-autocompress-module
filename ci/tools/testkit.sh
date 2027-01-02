#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
pin=c5c40506e100b4487bfa467874562ff61cb9882e
sha=c2e83fbb809db1e5ace7eddd6705feb345cf798087d8a9e785d6176c42e08da9
case "${1:-}" in
    prepare)
        [ "$#" -eq 1 ] || exit 2
        mkdir -p "$ROOT/.build/testkit-$pin"
        download "https://codeload.github.com/myguard-labs/nginx-module-testkit/tar.gz/$pin" "$sha" "$ROOT/.build/testkit-$pin.tar.gz"
        files=(t/module/config t/module/ngx_http_test_ref_module.c
            src/ngx_test_probe.c src/ngx_test_probe_arm.c src/ngx_test_probe_redzone.c
            src/ngx_test_probe_canary.c src/ngx_test_probe.h)
        archive_files=()
        for file in "${files[@]}"; do archive_files+=("nginx-module-testkit-$pin/$file"); done
        tar -xzf "$ROOT/.build/testkit-$pin.tar.gz" -C "$ROOT/.build/testkit-$pin" --strip-components=1 "${archive_files[@]}"
        for file in "${files[@]}"; do [ -f "$ROOT/.build/testkit-$pin/$file" ] || exit 1; done
        printf '%s\n' "$ROOT/.build/testkit-$pin/t/module"
        ;;
    run)
        [ "$#" -ge 2 ] && [ "$#" -le 3 ] || exit 2
        mode="$2" ref="${3:-$NGINX_DIR/objs/ngx_http_test_ref_module.so}"
        case "$mode" in --required|--expect-skip) ;; *) exit 2 ;; esac
        if [ ! -e "$ref" ]; then
            if [ "$mode" = --expect-skip ]; then echo 'SKIP: Testkit reference module absent'; exit 0; fi
            echo 'error: Testkit reference module absent' >&2; exit 1
        fi
        [ "$mode" = --required ] || { echo 'error: Testkit reference module is present' >&2; exit 1; }
        # Override is solely for local adapter controls; CI uses the owned lifecycle source.
        source_file="${TESTKIT_TEST_SOURCE:-$ROOT/ci/t/test_testkit_lifecycle.py}"
        [ -f "$ref" ] && [ -r "$ref" ] && [ -x "$NGINX_BIN" ] && [ -f "$MODULE_SO" ] && [ -f "$source_file" ] || { echo 'error: required Testkit input missing or unusable' >&2; exit 1; }
        NGINX_BIN="$NGINX_BIN" MODULE_SO="$MODULE_SO" TESTKIT_MODULE_SO="$ref" PYTHONPATH="$ROOT/ci/t${PYTHONPATH:+:$PYTHONPATH}" python3 -B - "$source_file" <<'PY'
import importlib.util
import sys
import unittest
spec = importlib.util.spec_from_file_location("test_testkit_lifecycle", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
suite = unittest.TestSuite([module.TestkitLifecycle("test_reload")])
result = unittest.TextTestRunner(verbosity=2).run(suite)
if not result.wasSuccessful() or result.testsRun != 1 or result.skipped or result.expectedFailures:
    sys.exit(1)
print("PASS: Testkit lifecycle test_reload")
PY
        ;;
    *) echo 'usage: testkit.sh prepare | run --required|--expect-skip [reference-module-path]' >&2; exit 2 ;;
esac
