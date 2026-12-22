#!/usr/bin/env bash
# nginx -t tests against the built module.
set -euo pipefail
# shellcheck source=ci/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/logs"
failures=0

# nginx_t <main-context lines> <http block body>: log in $work/out, nginx's status.
nginx_t() {
    cat >"$work/nginx.conf" <<CONF
load_module $MODULE_SO;
pid nginx.pid;
$1
events {}
http {
    access_log off;
    client_body_temp_path tmp_body;
    proxy_temp_path tmp_proxy;
    fastcgi_temp_path tmp_fastcgi;
    uwsgi_temp_path tmp_uwsgi;
    scgi_temp_path tmp_scgi;
$2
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

if nginx_t "" "server { listen 127.0.0.1:8080; }"; then
    pass "nginx accepts the module"
else
    fail "nginx accepts the module"
fi

server='server { listen 127.0.0.1:8080; }'

# rejected <name> <expected message> <http block body>
rejected() {
    if ! nginx_t "" "$3
$server" && grep -q "$2" "$work/out"; then
        pass "$1"
    else
        fail "$1"
    fi
}
rejected "level 0 is rejected" "value must be between 1 and 9" "zlibng_comp_level 0;"
rejected "level 10 is rejected" "value must be between 1 and 9" "zlibng_comp_level 10;"
rejected "a level that is not a number is rejected" "invalid number" "zlibng_comp_level fast;"
rejected "a bad size is rejected" "invalid value" "zlibng_min_length 1q;"
rejected "a flag other than on or off is rejected" 'it must be "on" or "off"' "zlibng yes;"
rejected "a duplicate zlibng is rejected" '"zlibng" directive is duplicate' "zlibng on; zlibng off;"
rejected "a duplicate level is rejected" '"zlibng_comp_level" directive is duplicate' \
    "zlibng_comp_level 1; zlibng_comp_level 2;"
rejected "a duplicate min_length is rejected" '"zlibng_min_length" directive is duplicate' \
    "zlibng_min_length 1; zlibng_min_length 2;"

if nginx_t "" "server { listen 127.0.0.1:8080;
    location /low { zlibng_comp_level 1; }
    location /high { zlibng_comp_level 9; } }"; then
    pass "levels 1 and 9 are accepted"
else
    fail "levels 1 and 9 are accepted"
fi

# merged <location, empty for a server> <values>: that exact line was logged.
merged() {
    if grep -qF "zlibng: location \"$1\": $2 in " "$work/out"; then
        pass "merged values: location \"$1\" $2"
    else
        fail "merged values: location \"$1\" $2"
    fi
}
debug_log='error_log logs/debug.log debug;'

nginx_t "$debug_log" "server { listen 127.0.0.1:8080; location /d {} }" || fail "defaults config"
merged "/d" "enable=0 level=2 min_length=20 types=text/html"

nginx_t "$debug_log" '
zlibng on;
zlibng_comp_level 5;
zlibng_min_length 1k;
zlibng_types text/plain;
server {
    listen 127.0.0.1:8080;
    location /inherit {}
    location /override {
        zlibng off;
        zlibng_comp_level 9;
        zlibng_min_length 7;
        zlibng_types application/json;
        location /override/nested {}
    }
    location /any { zlibng_types *; }
}
server {
    listen 127.0.0.1:8081;
    zlibng_comp_level 3;
    location /from-server {}
}' || fail "inheritance config"
merged "/inherit" "enable=1 level=5 min_length=1024 types=text/html,text/plain"
merged "/override" "enable=0 level=9 min_length=7 types=application/json,text/html"
merged "/override/nested" "enable=0 level=9 min_length=7 types=application/json,text/html"
merged "/any" "enable=1 level=5 min_length=1024 types=*"
merged "/from-server" "enable=1 level=3 min_length=1024 types=text/html,text/plain"

if nginx_t "" "server { listen 127.0.0.1:8080; location /d {} }" && ! grep -q 'zlibng:' "$work/out"; then
    pass "merged values are not logged without a debug error_log"
else
    fail "merged values are not logged without a debug error_log"
fi

# Every stock gzip directive still parses next to the module's own.
if nginx_t "" 'gzip on;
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
zlibng on;
server { listen 127.0.0.1:8080; }'; then
    pass "stock gzip directives still parse"
else
    fail "stock gzip directives still parse"
fi

[ "$failures" -eq 0 ]
