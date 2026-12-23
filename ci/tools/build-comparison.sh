#!/usr/bin/env bash
# Build two servers for ci/t/test_comparison_patch.py, both with the degradation module:
# .build/comparison/stock and .build/comparison/patched. The second has the zlib-ng
# patch of the README's comparison table.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

PATCH_COMMIT=34ac8aa761329e06d7f79da596bccf2275057c35
PATCH_URL="https://raw.githubusercontent.com/zlib-ng/patches/$PATCH_COMMIT/nginx/1.30.0-zlib-ng.patch"
PATCH_SHA256=bcd0f2fb9723fc1f251f94cead8d5160e767f7d4a04365331396a72a9ba54c6b
# The nginx that the patch is made for. Its PGP signature was checked by hand.
PATCHED_NGINX=nginx-1.30.0
PATCHED_NGINX_SHA256=058188c64bf22baecaa72b809a6318a4f9ba623889c554feab03f7cb853ab31b

# The zlib-ng that the module uses too; Cargo.lock has its checksum.
zlib_ng="$(cargo metadata --locked --format-version 1 | python3 -c '
import json, pathlib, sys
packages = json.load(sys.stdin)["packages"]
(path,) = [p["manifest_path"] for p in packages if p["name"] == "libz-ng-sys"]
print(pathlib.Path(path).parent / "src/zlib-ng")')"

work="$ROOT/.build/comparison"
stamp="$(sha256sum "${BASH_SOURCE[0]}") $zlib_ng"
if [ "$(cat "$work/.stamp" 2>/dev/null)" = "$stamp" ]; then
    exit 0
fi
rm -rf "${work:?}"
mkdir -p "$work"
cd "$work"

curl -sSfL --retry 3 --max-time 300 -o zlib-ng.patch "$PATCH_URL"
echo "$PATCH_SHA256  zlib-ng.patch" | sha256sum --check --quiet
cmake -S "$zlib_ng" -B zlib-ng -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
    -DZLIB_COMPAT=OFF -DBUILD_TESTING=OFF -DCMAKE_INSTALL_PREFIX="$work/zlib" \
    -DCMAKE_INSTALL_LIBDIR=lib >cmake.log
cmake --build zlib-ng --parallel "$CARGO_BUILD_JOBS" --target install >>cmake.log

# build <directory> [<configure argument>...]
build() {
    cd "$work/$1"
    ./configure --without-http_rewrite_module --with-http_gunzip_module \
        --with-http_degradation_module "${@:2}" >configure.log
    make -j"$CARGO_BUILD_JOBS" >make.log
}

unpack_nginx "$PATCHED_NGINX" "$PATCHED_NGINX_SHA256" "$work/stock"
cp -r stock patched
# As outside a repository: in one, git takes the paths from its root.
GIT_CEILING_DIRECTORIES="$work" git -C patched apply -p1 "$work/zlib-ng.patch"
build stock
# The patch passes zlib-ng's types where nginx's are not const.
build patched --with-cc-opt="-I$work/zlib/include -Wno-discarded-qualifiers" \
    --with-ld-opt="-L$work/zlib/lib"
echo "$stamp" >"$work/.stamp"
