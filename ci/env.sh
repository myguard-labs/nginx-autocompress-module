# shellcheck shell=bash
# shellcheck disable=SC2034  # used by the scripts that source this file
# Shared settings, sourced by the ci/ scripts.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NGINX_VERSION=1.31.11
# Pinned after checking the tarball's PGP signature (nginx release key
# 4338 7825 DDB1 BB97 EC36 BA5D 007C 8D7C 15D8 7369) on 2026-12-22.
NGINX_SHA256=70a9423c0adb82c6092ce2aed7b724c0fb5a50ca15749b1be36f5d76eb19915e
NGINX_DIR="$ROOT/.build/nginx-$NGINX_VERSION"
NGINX_BIN="$NGINX_DIR/objs/nginx"
MODULE_SO="$ROOT/target/release/libngx_http_zlibng_filter_module.so"
export NGINX_BUILD_DIR="$NGINX_DIR/objs"
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-8}"
