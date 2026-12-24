#!/usr/bin/env bash
# nginx conventions for src/*.[ch] that a generic C linter does not know: the nginx
# allocator, string and number helpers, logging, source style and include order.
# /* NOLINT-nginx */ on a line accepts that line only: the reason belongs next to it.
#
# Usage: ci/linter/lint-nginx.sh [files...]   Env: LINT_MODE=staged|all

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

select_files '^src/.*\.[ch]$' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-nginx: no C files to check"; exit 0; }

echo "lint-nginx: ${#FILES[@]} file(s)"
rc=0

# rule <name> <ere> <message> -- report every matching line not marked NOLINT.
rule() {
    local name="$1" re="$2" msg="$3" hits
    hits=$(grep -nHE "$re" "${FILES[@]}" 2>/dev/null | grep -v 'NOLINT-nginx' || true)
    [ -n "$hits" ] || return 0
    printf '%s\n' "$hits" | sed "s/^/  /; s/$/    [$name: $msg]/"
    rc=1
}

rule libc-alloc '(^|[^_[:alnum:]])(malloc|calloc|realloc|free)[[:space:]]*\(' \
     'use ngx_palloc/ngx_pcalloc/ngx_pfree'
rule libc-str   '(^|[^_[:alnum:]])(strcpy|strcat|sprintf|strncpy|strncat)[[:space:]]*\(' \
     'use ngx_cpymem/ngx_snprintf'
rule libc-num   '(^|[^_[:alnum:]])(atoi|atol|strtol|strtoul)[[:space:]]*\(' \
     'use ngx_atoi/ngx_atoof'
rule libc-io    '(^|[^_[:alnum:]])(printf|fprintf|perror)[[:space:]]*\(' \
     'use ngx_log_error/ngx_conf_log_error'
rule tabs       $'\t' 'nginx style is 4 spaces, no hard tabs'
rule trailing   '[[:space:]]+$' 'trailing whitespace'
rule width      '^.{101,}$' 'the limit is 100 columns, as in the Rust and Python code'

for f in "${FILES[@]}"; do
    case "$f" in
      *.c)
        # ngx_config.h defines feature macros that later nginx headers read, so it
        # comes first. The first ngx_ include counts, wherever it is in the file.
        first_ngx=$(grep -nE '^[[:space:]]*#[[:space:]]*include[[:space:]]*[<"]ngx_' "$f" | head -1 || true)
        case "$first_ngx" in
          *'"'*)
            # A local ngx_ header first: then that header must include it first.
            local_h="src/$(printf '%s' "$first_ngx" | sed -E 's/.*"([^"]+)".*/\1/')"
            if [ -f "$local_h" ] \
               && grep -nE '^[[:space:]]*#[[:space:]]*include[[:space:]]*<ngx_' "$local_h" \
                  | head -1 | grep -q 'ngx_config\.h'; then
                first_ngx=""
            fi ;;
        esac
        if [ -n "$first_ngx" ] && ! printf '%s' "$first_ngx" | grep -qE 'ngx_config\.h|NOLINT-nginx'; then
            printf '  %s:    [include: ngx_config.h must be the first ngx_ include]\n' \
                   "$f:${first_ngx%%:*}"
            rc=1
        fi ;;
    esac
done

if [ "$rc" -eq 0 ]; then say "clean"; fi
exit "$rc"
