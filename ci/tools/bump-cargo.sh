#!/usr/bin/env bash
# Copyright (C) 2026 Thijs Eilander
# SPDX-License-Identifier: BSD-2-Clause
#
# ci/tools/bump-cargo.sh -- move the crates in Cargo.lock to their newest releases
# within the ranges of the Cargo.toml files. zlib-ng, libzstd and Brotli come with
# crates, so this is how a security fix in one of them arrives.
#
#   ci/tools/bump-cargo.sh [--dry-run]
#
# Cargo picks only releases that declare no newer Rust than rust-version in
# Cargo.toml. That is a preference, not a promise: the clippy stage checks it.
# nginx-sys and ngx have a rev in Cargo.toml and must not move.
#
# A newer release that is not taken, such as a new minor of brotlic or a new major of
# any crate, is printed, and with BUMP_NOTES written to that file, which bump-pr.sh
# adds to the pull request. Cargo.toml is left alone: that is a decision by hand.
#
# Requires: cargo. Network: crates.io and github.com. Needs no token.

set -euo pipefail

DRY=()
[ "${1:-}" = "--dry-run" ] && DRY=(--dry-run)

cd "$(dirname "$0")/../.."

git_sources() { grep -F 'source = "git+' Cargo.lock || [ "$?" -eq 1 ]; }

before="$(git_sources)"
old="$(cksum < Cargo.lock)"
if ! log="$(CARGO_RESOLVER_INCOMPATIBLE_RUST_VERSIONS=fallback \
        cargo update --verbose --color never "${DRY[@]}" 2>&1)"; then
    printf '%s\n' "$log" >&2
    echo "FATAL: cargo update failed, the crates were not checked" >&2
    exit 1
fi
printf '%s\n' "$log"
if [ "$(git_sources)" != "$before" ]; then
    echo "FATAL: cargo update moved a crate from git, see the rev in Cargo.toml" >&2
    exit 1
fi

# Cargo marks each crate that has a newer release than the one it locks.
held="$(printf '%s\n' "$log" | { grep -F '(available: ' || [ "$?" -eq 1 ]; } | sed -E 's/^ +//')"
if [ -n "${BUMP_NOTES:-}" ]; then
    printf '%s' "${held:+$held$'\n'}" > "$BUMP_NOTES"
fi

if [ "$(cksum < Cargo.lock)" = "$old" ]; then
    echo "crates: Cargo.lock unchanged"
    echo "CRATES_CHANGED=0"
else
    echo "CRATES_CHANGED=1"
fi
