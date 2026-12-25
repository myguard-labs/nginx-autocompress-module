#!/usr/bin/env bash
# nginx -t tests against the built module, also of the configuration in README.md.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../tools/env.sh"

readme="${README:-$ROOT/README.md}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/logs"
failures=0

# nginx_t: checks $work/nginx.conf. Log in $work/out, nginx's status.
nginx_t() {
    "$NGINX_BIN" -t -p "$work" -c "$work/nginx.conf" -e stderr >"$work/out" 2>&1
}

# http_t <http block body>: the same for a configuration with only this.
http_t() {
    cat >"$work/nginx.conf" <<CONF
load_module $MODULE_SO;
pid nginx.pid;
events {}
http {
    access_log off;
    client_body_temp_path tmp_body;
    proxy_temp_path tmp_proxy;
    fastcgi_temp_path tmp_fastcgi;
    uwsgi_temp_path tmp_uwsgi;
    scgi_temp_path tmp_scgi;
$1
}
CONF
    nginx_t
}

pass() { echo "ok - $1"; }
fail() {
    echo "not ok - $1" >&2
    sed 's/^/    /' "$work/out" >&2
    failures=$((failures + 1))
}

if http_t "server { listen 127.0.0.1:8080; }"; then
    pass "nginx accepts the module"
else
    fail "nginx accepts the module"
fi

# Every gzip directive of nginx, in and beside a location, at its limits.
if http_t 'gzip on;
gzip_buffers 32 4k;
gzip_comp_level 1;
gzip_disable "msie6";
gzip_hash 64k;
gzip_http_version 1.1;
gzip_min_length 20;
gzip_no_buffer off;
gzip_proxied any;
gzip_types text/plain;
gzip_vary on;
gzip_window 32k;
postpone_gzipping 0;
gunzip on;
gunzip_buffers 32 4k;
server { listen 127.0.0.1:8080;
    location /low { gzip_comp_level 1; gzip_buffers 1 1; gzip_min_length 0; gzip_window 512; }
    location /high { gzip_comp_level 9; gzip_buffers 1024 1m; gzip_types *; } }'; then
    pass "the gzip directives of nginx are accepted"
else
    fail "the gzip directives of nginx are accepted"
fi

# Angie adds a block of its own for this, and merges it with itself. The message says
# that it did; without it this would test nothing.
if [ "$NGINX" = angie ]; then
    if http_t 'docker_endpoint http://127.0.0.1:1;' &&
        grep -q 'creating implicit client block' "$work/out"; then
        pass "a block that Angie merges with itself is accepted"
    else
        fail "a block that Angie merges with itself is accepted"
    fi
fi

# refused <name> <directive in the message> <perl expression for the nginx binary>
refused() {
    perl -pe "$3" "$NGINX_BIN" >"$work/nginx"
    chmod +x "$work/nginx"
    if ! NGINX_BIN="$work/nginx" http_t "server { listen 127.0.0.1:8080; }" &&
        grep -q "autocompress: directive \"$2\" is missing in this nginx or works differently" "$work/out"; then
        pass "$1"
    else
        fail "$1"
    fi
}
for name in gzip_comp_level gzip_min_length gzip_buffers gzip_types gzip_no_buffer gzip_window; do
    refused "an nginx without $name is refused" "$name" "s/\\b$name\\b/\U$name/g"
done
# Both names stay, but each has the other's handler.
# shellcheck disable=SC2016  # perl's variables
refused "a directive with another handler is refused" gzip_comp_level \
    's/\b(?:(gzip_comp_level)|gzip_min_length)\b/$1 ? "gzip_min_length" : "gzip_comp_level"/ge'

# first_block <file> <dest>: the body of the first ```nginx fence that holds a
# whole configuration (an events block), so the one-line snippets do not match.
first_block() {
    awk '
        /^```nginx$/ { on = 1; body = ""; next }
        on && /^```$/ {
            on = 0
            if (body ~ /^events \{/ || body ~ /\nevents \{/) { printf "%s", body; found = 1; exit }
            next
        }
        on { body = body $0 "\n" }
        END { exit !found }
    ' "$1" >"$2"
    [ -s "$2" ]
}

# readme_t <config file>: nginx_t with the built module at the README's placeholder.
readme_t() {
    sed "s|^load_module .*;|load_module $MODULE_SO;|" "$1" >"$work/nginx.conf"
    nginx_t
}

if ! first_block "$readme" "$work/block.conf"; then
    fail "README has an nginx config block"
else
    pass "README has an nginx config block"
    if readme_t "$work/block.conf"; then
        pass "the README config passes nginx -t"
    else
        fail "the README config passes nginx -t"
    fi

    # Control: a misspelled directive must turn the check red.
    sed 's/gzip_comp_level/gzip_comp_levl/' "$work/block.conf" >"$work/bad.conf"
    if ! readme_t "$work/bad.conf" && grep -q 'unknown directive "gzip_comp_levl"' "$work/out"; then
        pass "control: a misspelled directive fails nginx -t"
    else
        fail "control: a misspelled directive fails nginx -t"
    fi
fi

[ "$failures" -eq 0 ]
