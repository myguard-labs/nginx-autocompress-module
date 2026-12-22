#!/usr/bin/env bash
# CI only: provide the build tools a bare runner may lack. Third-party actions
# are not allowed in this organisation, so downloads are pinned by sha256 here.
set -euo pipefail

RUST_VERSION=1.99.1
RUSTUP_VERSION=1.29.0
RUSTUP_SHA256=4acc9acc76d5079515b46346a485974457b5a79893cfb01112423c89aeb5aa10
DENY_VERSION=0.20.2
DENY_SHA256=9f12ed4c49936e09b48bf862b595cde2fe64fcbd9d74dfacac6131ca824c8d5f

packages=()
command -v cc >/dev/null || packages+=(build-essential)
command -v make >/dev/null || packages+=(make)
command -v cmake >/dev/null || packages+=(cmake)
command -v curl >/dev/null || packages+=(curl)
command -v git >/dev/null || packages+=(git)
command -v clang >/dev/null || packages+=(clang libclang-dev)
command -v python3 >/dev/null || packages+=(python3)
[ -f /usr/include/pcre2.h ] || packages+=(libpcre2-dev)
[ -f /usr/include/zlib.h ] || packages+=(zlib1g-dev)
[ -f /usr/include/zstd.h ] || packages+=(libzstd-dev)
command -v zstd >/dev/null || packages+=(zstd)
command -v valgrind >/dev/null || packages+=(valgrind libc6-dbg)
if [ "${#packages[@]}" -gt 0 ]; then
    sudo=()
    [ "$(id -u)" -eq 0 ] || sudo=(sudo)
    "${sudo[@]}" apt-get update
    "${sudo[@]}" apt-get install -y --no-install-recommends "${packages[@]}"
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cargo_bin="${CARGO_HOME:-$HOME/.cargo}/bin"
export PATH="$cargo_bin:$PATH"

if ! command -v rustup >/dev/null; then
    curl -sSfL --retry 3 --max-time 300 -o "$tmp/rustup-init" \
        "https://static.rust-lang.org/rustup/archive/$RUSTUP_VERSION/x86_64-unknown-linux-gnu/rustup-init"
    echo "$RUSTUP_SHA256  $tmp/rustup-init" | sha256sum --check
    chmod +x "$tmp/rustup-init"
    "$tmp/rustup-init" -y --profile minimal --default-toolchain none --no-modify-path
fi
rustup toolchain install "$RUST_VERSION" --profile minimal --component clippy,rustfmt

deny="cargo-deny-$DENY_VERSION-x86_64-unknown-linux-musl"
curl -sSfL --retry 3 --max-time 300 -o "$tmp/deny.tar.gz" \
    "https://github.com/EmbarkStudios/cargo-deny/releases/download/$DENY_VERSION/$deny.tar.gz"
echo "$DENY_SHA256  $tmp/deny.tar.gz" | sha256sum --check
tar -xzf "$tmp/deny.tar.gz" -C "$tmp"
mkdir -p "$cargo_bin"
install -m 0755 "$tmp/$deny/cargo-deny" "$cargo_bin/cargo-deny"

if [ -n "${GITHUB_PATH:-}" ]; then
    echo "$cargo_bin" >>"$GITHUB_PATH"
    echo "RUSTUP_TOOLCHAIN=$RUST_VERSION" >>"$GITHUB_ENV"
fi
