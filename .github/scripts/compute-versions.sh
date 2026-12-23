#!/usr/bin/env bash
# Moves nginx mainline, nginx stable and Angie in .github/versions.env to the newest
# release, version and checksum together. Never to an older one or a pre-release. The
# other lines stay as they are.
#
# A tarball is only pinned with a good PGP signature by a key in release-keys/. On any
# error the run fails and versions.env stays as it was, also for the other servers.
#
# When a project signs with a new key, this fails until a person has compared that key
# with the project's site and added it to release-keys/<nginx or angie>.gpg. They have:
#   nginx.gpg  4338 7825 DDB1 BB97 EC36 BA5D 007C 8D7C 15D8 7369, Roman Arutyunyan,
#              https://nginx.org/en/pgp_keys.html
#   angie.gpg  EB8E AF3D 4EF1 B1EC F348 65A2 617A B978 CB84 9A76, Angie (Signing Key),
#              https://angie.software/keys/angie-signing.gpg
# ci/linter/selftest.sh checks that they have no others.
#
# Needs gpg, and gh with a GH_TOKEN that may only read.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

file=.github/versions.env
keys=.github/scripts/release-keys
fetch() { curl -fsSL --retry 3 --connect-timeout 30 --max-time 300 "$@"; }
fail() { echo "error: $*" >&2; exit 1; }
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cp "$file" "$tmp/versions.env"

# newest <remainder>: the highest nginx version whose second number is odd (mainline)
# or even (stable), whatever the order on the page.
newest() {
    grep -oE 'nginx-1\.[0-9]+\.[0-9]+\.tar\.gz' "$tmp/download.html" |
        grep -oE '1\.[0-9]+\.[0-9]+' | awk -F. -v odd="$1" '$2 % 2 == odd' | sort -uV | tail -1
}

# verify <nginx or angie> <tarball>: its signature, <tarball>.asc, is good. The key ring
# has only the pinned keys of that project, and gpg may not look for others.
verify() {
    local home gpg
    home="$(mktemp -d "$tmp/gpg.XXXXXX")"
    gpg=(gpg --no-options --homedir "$home" --batch --no-tty --no-auto-key-retrieve)
    "${gpg[@]}" --quiet --import "$keys/$1.gpg" || fail "the keys in $keys/$1.gpg cannot be used"
    # gpg also ends with 0 when the key has expired, but then it does not say GOODSIG.
    if ! "${gpg[@]}" --status-fd 1 --verify "$2.asc" "$2" >"$tmp/status" 2>"$tmp/log" ||
        [ "$(grep -c '^\[GNUPG:\] GOODSIG ' "$tmp/status")" != 1 ]; then
        cat "$tmp/log" >&2
        fail "${2##*/} has no good signature by a key in $keys/$1.gpg"
    fi
}

# move <version name> <checksum name> <nginx or angie> <newest version> <download directory>
move() {
    local old sha release="$3-$4"
    local tarball="$tmp/$release.tar.gz"
    [[ "$4" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "no release version found for $1: '$4'"
    old="$(sed -n "s/^$1=//p" "$file")"
    [ -n "$old" ] || fail "$1 is missing in $file"
    if [ "$(printf '%s\n' "$old" "$4" | sort -V | tail -1)" = "$old" ]; then
        echo "$1: stays $old, the newest release is $4"
        return
    fi
    fetch -o "$tarball" "$5/$release.tar.gz" || fail "$release.tar.gz cannot be downloaded"
    fetch -o "$tarball.asc" "$5/$release.tar.gz.asc" ||
        fail "the signature of $release.tar.gz cannot be downloaded"
    verify "$3" "$tarball"
    # The signature does not cover the name: an old release under a new name has a good
    # one too. The directory inside tells which release it is.
    tar -tzf "$tarball" >"$tmp/list" || fail "$release.tar.gz cannot be read"
    awk -v dir="$release/" 'index($0, dir) != 1 { bad = 1 } END { exit bad || !NR }' "$tmp/list" ||
        fail "$release.tar.gz holds something else than $release"
    sha="$(sha256sum "$tarball" | cut -d' ' -f1)"
    sed -i -E "s/^$1=.*/$1=$4/; s/^$2=.*/$2=$sha/" "$tmp/versions.env"
    grep -qx "$2=$sha" "$tmp/versions.env" || fail "$2 is missing in $file"
    echo "$1: $old -> $4"
}

fetch -o "$tmp/download.html" https://nginx.org/en/download.html ||
    fail "the download page of nginx cannot be read"
# GitHub leaves out drafts and pre-releases here; the filter makes sure.
angie="$(gh api repos/webserver-llc/angie/releases/latest \
    --jq 'select((.draft or .prerelease) | not) | .tag_name')" ||
    fail "the newest release of Angie cannot be read"

move NGINX_MAINLINE NGINX_MAINLINE_SHA256 nginx "$(newest 1)" https://nginx.org/download
move NGINX_STABLE NGINX_STABLE_SHA256 nginx "$(newest 0)" https://nginx.org/download
# Not the archives of GitHub: those have other bytes and no signature.
move ANGIE_VERSION ANGIE_SHA256 angie "${angie#Angie-}" https://download.angie.software/files
cp "$tmp/versions.env" "$file"
