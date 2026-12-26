# shellcheck shell=bash
# shellcheck disable=SC2034  # used by the scripts that source this file
# Settings and functions that the ci/ scripts share.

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
MODULE_SO="$ROOT/target/release/libngx_http_autocompress_filter_module.so"
export NGINX_BUILD_DIR="$NGINX_DIR/objs"
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-8}"

# build_module <module> cargo [+<toolchain>] build ...: runs that, which makes <module>.
# First with the directive autocompress_test, for the tests that need it: that one goes to
# testing/ next to <module>. ci/t/harness.py takes it if a configuration has the directive.
build_module() {
    local module="$1" testing="${1%/*}/testing" target artifact
    target="$(realpath -m -- "${CARGO_TARGET_DIR:-$ROOT/target}")" || return
    artifact="$(realpath -m -- "${module%/*}")/${module##*/}" || return
    if [[ $artifact != "$target/"* ]]; then
        echo "error: module output is outside the Cargo target directory: $module" >&2
        return 2
    fi
    local test_target="$target/test-directive"
    shift
    CARGO_TARGET_DIR="$test_target" "$@" --features test-directive || return
    mkdir -p "$testing" && cp "$test_target/${artifact#"$target"/}" "$testing/" || return
    "$@"
}

# built <directory> <stamp>: was it built there with these inputs?
built() { [ "$(cat "$1/.stamp" 2>/dev/null)" = "$2" ]; }

# download <url> <sha256> <file>: fetch the file, if it is not there, and check it.
# A cached file is checked like a new one, and removed if it is wrong.
download() {
    if [ ! -f "$3" ]; then
        curl -sSfL --retry 3 --max-time 300 -o "$3.part" "$1" || return
        mv "$3.part" "$3"
    fi
    if ! echo "$2  $3" | sha256sum --check --status; then
        echo "error: sha256 mismatch for $3" >&2
        rm -f "$3"
        return 1
    fi
}

# unpack_nginx <release> <sha256> [<directory>]: the source of nginx-<version> or
# angie-<version>, in a new directory. Without one, only the tarball is fetched.
unpack_nginx() {
    local tarball="$ROOT/.build/$1.tar.gz" url=https://nginx.org/download
    [ "${1%%-*}" != angie ] || url=https://download.angie.software/files
    mkdir -p "$ROOT/.build"
    download "$url/$1.tar.gz" "$2" "$tarball" || return
    [ -n "${3:-}" ] || return 0
    rm -rf "${3:?}"
    mkdir -p "$3"
    tar -xzf "$tarball" -C "$3" --strip-components=1
}

# configure_nginx <release> <sha256> <directory> [<configure argument>...]: a new
# source tree, configured. The output is in <directory>/configure.log.
configure_nginx() {
    unpack_nginx "$1" "$2" "$3"
    (cd "$3" && ./configure "${@:4}" >configure.log)
}
