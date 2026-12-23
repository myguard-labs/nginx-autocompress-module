# shellcheck shell=bash
# shellcheck disable=SC2034  # used by the scripts that source this file
# Settings and a function that the ci/ scripts share.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=ci/tools/versions-env.sh
source "$ROOT/ci/tools/versions-env.sh"
load_versions_env "$ROOT/.github/versions.env"

# The nginx to test with: mainline, stable or oldest.
case "${NGINX:=mainline}" in
    mainline) NGINX_VERSION="$NGINX_MAINLINE" NGINX_SHA256="$NGINX_MAINLINE_SHA256" ;;
    stable) NGINX_VERSION="$NGINX_STABLE" NGINX_SHA256="$NGINX_STABLE_SHA256" ;;
    oldest) NGINX_VERSION="$NGINX_OLDEST" NGINX_SHA256="$NGINX_OLDEST_SHA256" ;;
    *) echo "error: NGINX must be mainline, stable or oldest, not $NGINX" >&2; exit 2 ;;
esac
NGINX_DIR="$ROOT/.build/nginx-$NGINX_VERSION"
NGINX_BIN="$NGINX_DIR/objs/nginx"
MODULE_SO="$ROOT/target/release/libngx_http_zlibng_filter_module.so"
export NGINX_BUILD_DIR="$NGINX_DIR/objs"
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-8}"

# unpack_nginx <version> <sha256> <directory>: the nginx source, in a new directory.
# A cached tarball is checked like a new one, and removed if it is wrong.
unpack_nginx() {
    local tarball="$ROOT/.build/nginx-$1.tar.gz"
    mkdir -p "$ROOT/.build"
    if [ ! -f "$tarball" ]; then
        curl -sSfL --retry 3 --max-time 300 -o "$tarball.part" "https://nginx.org/download/nginx-$1.tar.gz" || return
        mv "$tarball.part" "$tarball"
    fi
    if ! echo "$2  $tarball" | sha256sum --check --status; then
        echo "error: sha256 mismatch for $tarball" >&2
        rm -f "$tarball"
        return 1
    fi
    rm -rf "${3:?}"
    mkdir -p "$3"
    tar -xzf "$tarball" -C "$3" --strip-components=1
}
