#!/usr/bin/env bash
# nginx -t tests against the built module.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/logs"
failures=0

# nginx_t <http block body>: log in $work/out, nginx's status.
nginx_t() {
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
    "$NGINX_BIN" -t -p "$work" -c "$work/nginx.conf" -e stderr >"$work/out" 2>&1
}

pass() { echo "ok - $1"; }
fail() {
    echo "not ok - $1" >&2
    sed 's/^/    /' "$work/out" >&2
    failures=$((failures + 1))
}

if nginx_t "server { listen 127.0.0.1:8080; }"; then
    pass "nginx accepts the module"
else
    fail "nginx accepts the module"
fi

# Every gzip directive of nginx, in and beside a location, at its limits.
if nginx_t 'gzip on;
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
    location /low { gzip_comp_level 1; gzip_buffers 1 1; gzip_min_length 0; }
    location /high { gzip_comp_level 9; gzip_buffers 1024 1m; gzip_types *; } }'; then
    pass "the gzip directives of nginx are accepted"
else
    fail "the gzip directives of nginx are accepted"
fi

# refused <name> <directive in the message> <perl expression for the nginx binary>
refused() {
    perl -pe "$3" "$NGINX_BIN" >"$work/nginx"
    chmod +x "$work/nginx"
    if ! NGINX_BIN="$work/nginx" nginx_t "server { listen 127.0.0.1:8080; }" &&
        grep -q "zlibng: directive \"$2\" is missing in this nginx or works differently" "$work/out"; then
        pass "$1"
    else
        fail "$1"
    fi
}
for name in gzip_comp_level gzip_min_length gzip_buffers gzip_types; do
    refused "an nginx without $name is refused" "$name" "s/\\b$name\\b/\U$name/g"
done
# Both names stay, but each has the other's handler.
# shellcheck disable=SC2016  # perl's variables
refused "a directive with another handler is refused" gzip_comp_level \
    's/\b(?:(gzip_comp_level)|gzip_min_length)\b/$1 ? "gzip_min_length" : "gzip_comp_level"/ge'

[ "$failures" -eq 0 ]
