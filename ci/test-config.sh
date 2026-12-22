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

server='server { listen 127.0.0.1:8080; }'

# rejected <name> <expected message> <http block body>
rejected() {
    if ! nginx_t "$3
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
rejected "no buffers are rejected" '"zlibng_buffers" directive invalid value' "zlibng_buffers 0 4k;"
rejected "buffers without a size are rejected" "invalid number of arguments" "zlibng_buffers 2;"
rejected "a bad buffer size is rejected" '"zlibng_buffers" directive invalid value' \
    "zlibng_buffers 2 4q;"
rejected "a buffer below 1k is rejected" "needs a buffer size of at least 1k" "zlibng_buffers 2 1023;"
rejected "buffers beyond the address space are rejected" "asks for too much memory" \
    "zlibng_buffers 9223372036854775807 1k;"
rejected "duplicate buffers are rejected" '"zlibng_buffers" directive is duplicate' \
    "zlibng_buffers 2 4k; zlibng_buffers 2 4k;"

if nginx_t "server { listen 127.0.0.1:8080;
    location /low { zlibng_comp_level 1; zlibng_buffers 1 1024; }
    location /high { zlibng_comp_level 9; zlibng_buffers 1024 1m; } }"; then
    pass "values at the limits are accepted"
else
    fail "values at the limits are accepted"
fi

# Every stock gzip directive still parses next to the module's own.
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
zlibng on;
server { listen 127.0.0.1:8080; }'; then
    pass "stock gzip directives still parse"
else
    fail "stock gzip directives still parse"
fi

[ "$failures" -eq 0 ]
