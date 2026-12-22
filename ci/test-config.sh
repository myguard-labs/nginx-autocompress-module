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

[ "$failures" -eq 0 ]
