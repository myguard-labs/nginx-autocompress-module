# shellcheck shell=bash
# shellcheck disable=SC2034  # used by the scripts that source this file
# Settings and a function that the ci/ scripts share.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=ci/tools/versions-env.sh
source "$ROOT/ci/tools/versions-env.sh"
load_versions_env "$ROOT/.github/versions.env"

# The server to test with: nginx mainline, stable or oldest, or Angie, a fork of nginx.
case "${NGINX:=mainline}" in
    mainline) NGINX_RELEASE="nginx-$NGINX_MAINLINE" NGINX_SHA256="$NGINX_MAINLINE_SHA256" ;;
    stable) NGINX_RELEASE="nginx-$NGINX_STABLE" NGINX_SHA256="$NGINX_STABLE_SHA256" ;;
    oldest) NGINX_RELEASE="nginx-$NGINX_OLDEST" NGINX_SHA256="$NGINX_OLDEST_SHA256" ;;
    angie) NGINX_RELEASE="angie-$ANGIE_VERSION" NGINX_SHA256="$ANGIE_SHA256" ;;
    *) echo "error: NGINX must be mainline, stable, oldest or angie, not $NGINX" >&2; exit 2 ;;
esac
NGINX_DIR="$ROOT/.build/$NGINX_RELEASE"
# The program is called nginx or angie, like the release.
NGINX_BIN="$NGINX_DIR/objs/${NGINX_RELEASE%%-*}"
MODULE_SO="$ROOT/target/release/libngx_http_zlibng_filter_module.so"
export NGINX_BUILD_DIR="$NGINX_DIR/objs"
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-8}"

# unpack_nginx <release> <sha256> <directory>: the source of nginx-<version> or
# angie-<version>, in a new directory.
# A cached tarball is checked like a new one, and removed if it is wrong.
unpack_nginx() {
    local tarball="$ROOT/.build/$1.tar.gz" url=https://nginx.org/download
    [ "${1%%-*}" != angie ] || url=https://download.angie.software/files
    mkdir -p "$ROOT/.build"
    if [ ! -f "$tarball" ]; then
        curl -sSfL --retry 3 --max-time 300 -o "$tarball.part" "$url/$1.tar.gz" || return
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
