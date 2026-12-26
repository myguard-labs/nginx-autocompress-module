#!/usr/bin/env bash
# docs/README.md must name every part of the project: source files, directives, the
# stages of ci/run.sh, workflows, request tests and the scripts of ci/tools/. And each
# path in it must be there. It sees names only, not whether the text is still true.
# Runs for any file list: a new file anywhere can make the page incomplete.
# Usage: ci/linter/lint-docs.sh

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2
cd "$(repo_root)" || exit 2

echo "lint-docs"
page=docs/README.md
need perl "apt-get install perl"
[ -f "$page" ] || die "$page is missing"

# Names stand between backticks, so that "build" in a sentence does not count.
named="$(grep -o '`[^`]*`' "$page" | tr -d '`' | sort -u)" || die "$page names nothing"
tracked="$(git ls-files)" || die "git ls-files failed"
source_files="$(grep -E '^src/' <<<"$tracked")" || die "no source files"
rc=0

# required <what> <name>...: an empty list means that this script looks in the wrong place.
required() {
    local what="$1" name
    shift
    [ "$#" -gt 0 ] || die "found no $what"
    for name in "$@"; do
        grep -qxF -- "$name" <<<"$named" || { echo "$page does not name the $what $name"; rc=1; }
    done
}

# base <regex>: the names, without their directory, of the tracked files that match.
base() { grep -E "$1" <<<"$tracked" | sed 's|.*/||' || true; }

mapfile -t names <<<"$source_files"
required "source file" "${names[@]}"
# Commented out code is not there, but "text/*" does not start a comment.
# Rust block comments can nest and separate tokens.
# \x27 is a single quote: a character in Rust can be a double one. perl only
# warns about a file that it cannot open.
directives="$(grep '\.rs$' <<<"$source_files" | tr '\n' '\0' | xargs -0 perl -0ne '
    use open qw(:std :encoding(UTF-8));
    BEGIN { $SIG{__WARN__} = sub { die @_ } }
    my $literal = qr{\x27\\?"\x27|r(?<hashes>#*)".*?"\k<hashes>|"(?:\\.|[^"\\])*"}s;
    s{(?<literal>$literal)|//[^\n]*|(?<block>/\*(?>(?&block)|[^*/]++|(?!\*/|/\*)[*/])*\*/)}
     {$+{literal} // (defined $+{block} ? " " : "")}ge;
    # Ignore directive examples inside literals. A real call consumes its own name.
    print "$+{name}\n" while /
        $literal (*SKIP)(*F)
        | (?<!\p{XID_Continue})directive\s*\(\s*ngx_string\s*!\s*\(\s*"(?<name>\w+)"\s*\)
    /gx;')" ||
    die "cannot read the source files"
mapfile -t names <<<"$directives"
[ -n "$directives" ] || names=()
required directive "${names[@]}"
mapfile -t names < <(sed -n 's/^stage_\([A-Za-z0-9_-]*\)() .*/\1/p' ci/run.sh)
required "stage of ci/run.sh" "${names[@]}"
mapfile -t names < <(base '^\.github/workflows/[^/]*\.yml$')
required workflow "${names[@]}"
mapfile -t names < <(base '^ci/t/test[^/]*\.(py|sh)$')
required "request test" "${names[@]}"
mapfile -t names < <(base '^ci/tools/[^/]*\.(py|sh)$')
required script "${names[@]}"

# Every name that looks like a path from the root of the repository.
while IFS= read -r name; do
    [ -e "$name" ] || { echo "$page names $name, which is not there"; rc=1; }
# The first word of a name is the path, what follows are arguments.
done < <(grep -E '^(src|ci|docs|licenses|\.github|\.cargo|\.githooks)/' <<<"$named" | sed 's/ .*//' || true)

exit "$rc"
