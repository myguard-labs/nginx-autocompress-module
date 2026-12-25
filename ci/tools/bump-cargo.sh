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
# With BUMP_NOTES, that file gets the text for bump-pr.sh: the crates that moved, and
# those with a newer release that is not taken, such as a new minor of brotlic or a
# new major of any crate. Cargo.toml is left alone: that is a decision by hand.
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

# lines <regex>: the lines of cargo's answer that match, without their indent.
lines() { printf '%s\n' "$log" | { grep -E "$1" || [ "$?" -eq 1 ]; } | sed -E 's/^ +//'; }
# section <heading> <lines>: nothing without lines.
section() { [ -z "$2" ] || printf '%s\n\n```\n%s\n```\n\n' "$1" "$2"; }

if [ -n "${BUMP_NOTES:-}" ]; then
    moved="$(lines '^ +(Updating|Downgrading|Adding|Removing) [A-Za-z0-9_-]+ v[0-9]')"
    # Cargo marks each crate that has a newer release than the one it locks.
    held="$(lines '\(available: ')"
    {
        section "Crates that moved:" "$moved"
        section "Crates with a newer release that this update does not take:" "$held"
    } > "$BUMP_NOTES"
fi

if [ "$(cksum < Cargo.lock)" = "$old" ]; then
    echo "crates: Cargo.lock unchanged"
    echo "CRATES_CHANGED=0"
else
    echo "CRATES_CHANGED=1"
fi
