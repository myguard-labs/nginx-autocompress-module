#!/usr/bin/env bash
# The module may export only ngx_* symbols, must not import any function of zlib, libzstd
# or Brotli, and must carry native zlib-ng (zng_*), not the compat names. It has the
# decoders of libzstd and Brotli for "autocompress_decompress", but not those for the
# formats of libzstd before 1.0: a response from an upstream must not reach them. So this is
# for a module with the default features: one without "zstd" or "brotli" lacks a decoder.
# It does not have the directive of the tests, src/forced.rs. Without an argument it checks
# what "ci/run.sh build" made, and needs the module with the directive in testing/ too, to
# show that the search finds it. With a path that module may be missing, and it says so.
# Built with the compiler and the CFLAGS of the project, it must have LTO over the
# compressors.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

so="${1:-$MODULE_SO}"
status=0
fail() {
    echo "symbol check: $1:" >&2
    echo "$2" >&2
    status=1
}

# grep distinguishes an absent match (1) from a failed scan (2 or higher).
scan() {
    local result
    grep "$@" && return 0
    result=$?
    if [ "$result" -ne 1 ]; then
        echo "symbol check: scanner failed (exit $result)" >&2
        return "$result"
    fi
}

exported="$(nm -D --defined-only "$so" | awk '{print $NF}')"
for table in ngx_modules ngx_module_names ngx_module_order; do
    match="$(scan -x "$table" <<<"$exported")"
    [ -n "$match" ] || fail "missing export" "$table"
done
other="$(scan -v '^ngx_' <<<"$exported")"
[ -z "$other" ] || fail "unexpected exports" "$other"

# Also weak ones, which nginx can do without: another library in it could have them.
undefined="$(nm -D --undefined-only "$so" | awk '{print $NF}')"
imported="$(scan -E '^((zng_)?(deflate|inflate)|(ZSTD|HUF|FSE)_|Brotli)' <<<"$undefined")"
[ -z "$imported" ] || fail "functions of a compressor imported from outside the module" "$imported"
# Without its define in .cargo/config.toml, Brotli ends the worker when memory runs out.
ends="$(scan -E '^_?exit(@|$)' <<<"$undefined")"
[ -z "$ends" ] || fail "the module can end the worker" "$ends"

all="$(nm --defined-only "$so" | awk '{print $NF}')"
native="$(scan -x 'zng_deflateInit2' <<<"$all")"
[ -n "$native" ] || fail "native zlib-ng is not linked in" "zng_deflateInit2 not found"
# zlib's public names only: zlib-ng also has internal deflate_* and inflate_*.
compat="$(scan -E '^(deflate|inflate)(Init2?_?|End|Reset)?$' <<<"$all")"
[ -z "$compat" ] || fail "zlib-compatible names linked in (zlib-ng-compat?)" "$compat"

# Not by their functions: each has one caller, and clang's link-time optimisation can put them
# into that one, so that no ZSTD_decompressStream is left. Code that reads a table at run time
# needs the table, so its name stays. The optimiser can add a suffix to it.
for decoder in zstd:LL_defaultDTable Brotli:kCmdLut; do
    match="$(scan -E "^${decoder#*:}(\.|\$)" <<<"$all")"
    [ -n "$match" ] || fail "missing decoder" "${decoder%:*}, by its table ${decoder#*:}"
done
old="$(scan -E '^(ZSTDv0|HUFv0|FSEv0|ZBUFFv0|ZSTD_.*[Ll]egacy)' <<<"$all")"
[ -z "$old" ] || fail "decoders for old formats of libzstd are linked in" "$old"

# The name of the directive is in the table that nginx reads, so a module with it has the text.
directive() { scan -aoFm1 autocompress_test "$1"; }
found="$(directive "$so")"
if [ -n "$found" ]; then
    fail "built for the tests only, with --features test-directive" autocompress_test
fi
testing="${so%/*}/testing/${so##*/}"
if [ -f "$testing" ]; then
    found="$(directive "$testing")"
    [ -n "$found" ] || fail "the search for the directive of the tests misses it" "$testing"
elif [ "$#" -eq 0 ]; then
    fail "no module to show that the search for the directive of the tests can find it" "$testing"
else
    echo "symbol check: no $testing, so the search for the directive of the tests is not shown to work"
fi

# A file that was compiled by itself leaves its name in the symbol table; with LTO it does not.
# With clang (see the README) the Rust code must be in it too, not only zlib-ng.
alone=""
case "${RUSTFLAGS:-}" in
    *linker-plugin-lto*) alone='(deflate|zstd_compress|encode)\.c|.*-cgu\.[0-9]+' ;;
    *) [ -n "${CC+set}${CFLAGS+set}" ] || alone='(deflate|zstd_compress|encode)\.c' ;;
esac
if [ -n "$alone" ]; then
    files="$(readelf -sW "$so" | awk '$4 == "FILE" {print $NF}' | scan -xE "$alone")"
    [ -z "$files" ] || fail "no link-time optimisation, compiled by themselves; run \"cargo clean\" if they are from an older build" "$files"
fi

[ "$status" -eq 0 ] && echo "symbol check: ok"
exit "$status"
