#!/usr/bin/env bash
# The module may export only ngx_* symbols, must not import any function of zlib, libzstd
# or Brotli, and must carry native zlib-ng (zng_*), not the compat names. It has no
# decoder of libzstd or Brotli; a debug build does, so this is for a release build.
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

exported="$(nm -D --defined-only "$so" | awk '{print $NF}')"
for table in ngx_modules ngx_module_names ngx_module_order; do
    grep -qx "$table" <<<"$exported" || fail "missing export" "$table"
done
other="$(grep -v '^ngx_' <<<"$exported" || true)"
[ -z "$other" ] || fail "unexpected exports" "$other"

# Also weak ones, which nginx can do without: another library in it could have them.
imported="$(nm -D --undefined-only "$so" | awk '{print $NF}' |
    grep -E '^((zng_)?(deflate|inflate)|(ZSTD|HUF|FSE)_|Brotli)' || true)"
[ -z "$imported" ] || fail "functions of a compressor imported from outside the module" "$imported"
# Without its define in .cargo/config.toml, Brotli ends the worker when memory runs out.
ends="$(nm -D --undefined-only "$so" | awk '{print $NF}' | grep -E '^_?exit(@|$)' || true)"
[ -z "$ends" ] || fail "the module can end the worker" "$ends"

all="$(nm --defined-only "$so" | awk '{print $NF}')"
grep -qx 'zng_deflateInit2' <<<"$all" || fail "native zlib-ng is not linked in" "zng_deflateInit2 not found"
# zlib's public names only: zlib-ng also has internal deflate_* and inflate_*.
compat="$(grep -E '^(deflate|inflate)(Init2?_?|End|Reset)?$' <<<"$all" || true)"
[ -z "$compat" ] || fail "zlib-compatible names linked in (zlib-ng-compat?)" "$compat"

decoder="$(grep -E '^(ZSTD_(decompress|createD)|HUF_decompress|BrotliDecoder)' <<<"$all" || true)"
[ -z "$decoder" ] || fail "a decoder is linked in, which the module does not use" "$decoder"

# A file that was compiled by itself leaves its name in the symbol table; with LTO it does not.
# With clang (see the README) the Rust code must be in it too, not only zlib-ng.
alone=""
case "${RUSTFLAGS:-}" in
    *linker-plugin-lto*) alone='(deflate|zstd_compress|encode)\.c|.*-cgu\.[0-9]+' ;;
    *) [ -n "${CC+set}${CFLAGS+set}" ] || alone='(deflate|zstd_compress|encode)\.c' ;;
esac
if [ -n "$alone" ]; then
    files="$(readelf -sW "$so" | awk '$4 == "FILE" {print $NF}' | grep -xE "$alone" || true)"
    [ -z "$files" ] || fail "no link-time optimisation, compiled by themselves; run \"cargo clean\" if they are from an older build" "$files"
fi

[ "$status" -eq 0 ] && echo "symbol check: ok"
exit "$status"
