#!/usr/bin/env bash
# Provide the build tools a bare CI runner may lack. Third-party actions are not
# allowed in this organisation, so downloads are pinned in .github/versions.env.
#
#   ci/tools/install-tools.sh [packages|valgrind|rust|stable|clippy|rustfmt|llvm|nightly|deny]...
#
# packages: what builds and tests need from Debian. valgrind: for the valgrind stage.
# rust: all that ci/run.sh takes from the stable releases. Or only a part of it: stable is
# the pinned Rust alone; clippy, rustfmt and llvm are the pinned Rust with that component,
# and clippy brings the oldest supported Rust too. nightly: for the asan and fuzz stages.
# deny: cargo-deny. Default: packages valgrind rust.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

[ "$#" -gt 0 ] || set -- packages valgrind rust
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cargo_bin="${CARGO_HOME:-$HOME/.cargo}/bin"
export PATH="$cargo_bin:$PATH"

apt_install() {
    local sudo=()
    [ "$(id -u)" -eq 0 ] || sudo=(sudo)
    "${sudo[@]}" apt-get -o DPkg::Lock::Timeout=120 update
    "${sudo[@]}" apt-get -o DPkg::Lock::Timeout=120 install -y --no-install-recommends "$@"
}

install_packages() {
    local packages=()
    command -v cc >/dev/null || packages+=(build-essential)
    command -v make >/dev/null || packages+=(make)
    command -v cmake >/dev/null || packages+=(cmake)
    command -v curl >/dev/null || packages+=(curl)
    # curl and git need them, and --no-install-recommends leaves them out.
    [ -f /etc/ssl/certs/ca-certificates.crt ] || packages+=(ca-certificates)
    command -v git >/dev/null || packages+=(git)
    command -v clang >/dev/null || packages+=(clang libclang-dev)
    command -v python3 >/dev/null || packages+=(python3)
    [ -f /usr/include/pcre2.h ] || packages+=(libpcre2-dev)
    [ -f /usr/include/zlib.h ] || packages+=(zlib1g-dev)
    [ -f /usr/include/openssl/ssl.h ] || packages+=(libssl-dev)
    command -v openssl >/dev/null || packages+=(openssl)
    [ -f /usr/include/zstd.h ] || packages+=(libzstd-dev)
    command -v zstd >/dev/null || packages+=(zstd)
    command -v brotli >/dev/null || packages+=(brotli)
    [ "${#packages[@]}" -eq 0 ] || apt_install "${packages[@]}"
}

install_valgrind() {
    command -v valgrind >/dev/null || apt_install valgrind libc6-dbg
}

install_rustup() {
    if ! command -v rustup >/dev/null; then
        curl -sSfL --retry 3 --max-time 300 -o "$tmp/rustup-init" \
            "https://static.rust-lang.org/rustup/archive/$RUSTUP_VERSION/x86_64-unknown-linux-gnu/rustup-init"
        echo "$RUSTUP_SHA256  $tmp/rustup-init" | sha256sum --check
        chmod +x "$tmp/rustup-init"
        "$tmp/rustup-init" -y --profile minimal --default-toolchain none --no-modify-path
    fi
}

# install_stable [<rustup option>...]: the pinned Rust.
install_stable() {
    install_rustup
    rustup toolchain install "$RUST_VERSION" --profile minimal "$@"
}

install_oldest() {
    install_rustup
    rustup toolchain install "$RUST_OLDEST" --profile minimal
}

install_rust() {
    install_stable --component clippy,rustfmt,llvm-tools
    install_oldest
}

install_clippy() {
    install_stable --component clippy
    install_oldest
}

install_rustfmt() { install_stable --component rustfmt; }
install_llvm() { install_stable --component llvm-tools; }

install_nightly() {
    install_rustup
    rustup toolchain install "$RUST_NIGHTLY" --profile minimal
}

install_deny() {
    local name="cargo-deny-$CARGO_DENY_VERSION-x86_64-unknown-linux-musl"
    curl -sSfL --retry 3 --max-time 300 -o "$tmp/deny.tar.gz" \
        "https://github.com/EmbarkStudios/cargo-deny/releases/download/$CARGO_DENY_VERSION/$name.tar.gz"
    echo "$CARGO_DENY_SHA256  $tmp/deny.tar.gz" | sha256sum --check
    tar -xzf "$tmp/deny.tar.gz" -C "$tmp"
    mkdir -p "$cargo_bin"
    install -m 0755 "$tmp/$name/cargo-deny" "$cargo_bin/cargo-deny"
}

for part in "$@"; do
    declare -F "install_$part" >/dev/null || { echo "error: cannot install $part" >&2; exit 2; }
    "install_$part"
done

if [ -n "${GITHUB_PATH:-}" ]; then
    echo "$cargo_bin" >>"$GITHUB_PATH"
    echo "RUSTUP_TOOLCHAIN=$RUST_VERSION" >>"$GITHUB_ENV"
fi
