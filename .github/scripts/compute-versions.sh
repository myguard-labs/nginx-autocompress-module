#!/usr/bin/env bash
# Moves NGINX_MAINLINE and NGINX_STABLE in .github/versions.env to the newest
# release, version and checksum together. The other lines stay as they are.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

file=.github/versions.env
fetch() { curl -fsSL --retry 3 --connect-timeout 30 --max-time 300 "$@"; }
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

fetch -o "$tmp/download.html" https://nginx.org/en/download.html

# newest <remainder>: the highest version whose second number is odd (mainline) or
# even (stable), whatever the order on the page.
newest() {
    grep -oE 'nginx-1\.[0-9]+\.[0-9]+\.tar\.gz' "$tmp/download.html" |
        grep -oE '1\.[0-9]+\.[0-9]+' | awk -F. -v odd="$1" '$2 % 2 == odd' | sort -uV | tail -1
}

# move <name> <version>
move() {
    local sha
    [[ "$2" =~ ^1\.[0-9]+\.[0-9]+$ ]] || { echo "error: no version found for $1" >&2; exit 1; }
    fetch -o "$tmp/nginx.tar.gz" "https://nginx.org/download/nginx-$2.tar.gz"
    tar -tzf "$tmp/nginx.tar.gz" >/dev/null
    sha="$(sha256sum "$tmp/nginx.tar.gz" | cut -d' ' -f1)"
    sed -i -E "s/^$1=.*/$1=$2/; s/^$1_SHA256=.*/$1_SHA256=$sha/" "$file"
    grep -qx "$1=$2" "$file" && grep -qx "$1_SHA256=$sha" "$file" ||
        { echo "error: $1 is missing in $file" >&2; exit 1; }
    echo "$1: $2"
}

move NGINX_MAINLINE "$(newest 1)"
move NGINX_STABLE "$(newest 0)"
