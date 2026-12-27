# nginx-autocompress-module

## Project checks

[![CI status](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml)

Pull requests run [build and test](.github/workflows/build-test.yml),
[lint](.github/workflows/lint.yml), [security scanners](.github/workflows/security-scanners.yml)
and [CodeQL](.github/workflows/codeql.yml). [CI Deep](.github/workflows/ci-deep.yml)
adds [fuzzing](.github/workflows/fuzzing.yml), [Valgrind](.github/workflows/valgrind.yml)
and [AddressSanitizer](.github/workflows/asan.yml). [Version bumps](.github/workflows/bump.yml)
are handled separately.

nginx already has gzip. What it does not have is a tiny committee that checks
what the client accepts, how large the response is, and whether the worker is
currently being mugged by traffic. This dynamic module supplies that committee.

Enable `autocompress on;` and the module negotiates gzip, deflate, Brotli or
Zstandard for eligible responses. Client `Accept-Encoding` weights come first;
response size, worker load and your preference help choose a coding and level
when the client leaves room to choose. Busy worker? Less heroic compression.
Quiet worker? It can spend more effort saving bytes. This is a trade, not a
promise that every response gets smaller or every benchmark gets prettier.

The module also supports nginx's existing gzip settings through its zlib-ng
encoder, legacy Brotli and Zstandard configuration, ready-compressed Brotli and
Zstandard files, and dynamic Zstandard dictionaries. It works with nginx and
Angie. `gzip on;` alone keeps the legacy gzip mode; adaptive selection stays
off until you enable `autocompress on;`. It does not decompress general
response bodies.

## Build and load

Build against the exact nginx or Angie version that will load the module. The
server needs HTTP gzip support. This checkout requires Rust 1.85 or later; the
default build includes Brotli and Zstandard. See the [CI version pins](.github/versions.env)
for the versions exercised by this repository.

On Debian or Ubuntu, install the usual build tools and headers:

```sh
apt-get install build-essential cmake clang libclang-dev libpcre2-dev zlib1g-dev
```

Get the matching server source. Check `nginx -V` or `angie -V` and configure
that source with matching build options; if the running server has
`--with-compat`, include it. Build the server source first, then build this
module with `NGINX_BUILD_DIR` pointing at its `objs` directory:

```sh
NGINX_BUILD_DIR=/absolute/path/to/server-source/objs cargo build --locked --release
```

Install `target/release/libngx_http_autocompress_filter_module.so` and load it
at the top level of the server configuration:

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
```

Check the configuration with `nginx -t` (or `angie -t`) before restarting or
performing a server binary upgrade. For packaged Angie, follow its
[external module build instructions](https://en.angie.software/angie/docs/installation/external-modules/#building-a-module-for-the-packaged-version-of-angie-or-angie-pro).

## Try it on loopback

For a quick check, save this as `nginx.conf` in an empty scratch directory.
Debian's `nginx.conf` already has `gzip on;`, so a server added to that
configuration can inherit it. In this standalone example, the server listens
only on loopback:

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
pid logs/nginx.pid;

events {}

http {
    gzip on;
    gzip_comp_level 2;
    gzip_proxied any;

    server {
        listen 127.0.0.1:8080;
        root html;
    }
}
```

Replace the module path. Create a test file and run nginx from the scratch
directory. Change port `8080` in the config and URLs if it is already taken;
use `angie` instead of `nginx` on Angie.

```sh
mkdir -p logs html
awk 'BEGIN { for (i = 0; i < 80; i++) print "<p>Compression smoke test</p>" }' > html/index.html
nginx -p "$PWD/" -c nginx.conf -t
nginx -p "$PWD/" -c nginx.conf
curl -fsS -D - -o /dev/null -H 'Accept-Encoding: gzip' http://127.0.0.1:8080/index.html
curl -fsS -D - -o /dev/null -H 'Accept-Encoding: identity' http://127.0.0.1:8080/index.html
nginx -p "$PWD/" -c nginx.conf -s quit
```

Both requests should return HTTP 200 and `Vary: Accept-Encoding`. The gzip
request should also return `Content-Encoding: gzip`; the identity request is
plain. Merge the adaptive settings below into `http` and repeat the requests.

## Enable adaptive compression

Merge this into your `http` block. `autocompress_bypass` is optional; when set,
a nonempty value other than `0` bypasses adaptive compression.

The default preference is `balanced`; `smaller` and `faster` are available.
Use `autocompress_codings` to restrict the available codings. An explicit
`autocompress on;` takes precedence over legacy `gzip off;`, `brotli off;` and
`zstd off;` in that same block. Inherited adaptive mode can be disabled for a
route with `autocompress off;`.

If you are starting from the loopback example above, merge this into its
`http` block. Keep one `gzip_proxied any;`; for a live site, choose the proxy
policy you want for requests carrying `Via`.

```nginx
http {
    autocompress on;
    autocompress_bypass $arg_nocompress;
    gzip_proxied any;
}
```

For a first smoke test, serve a text or HTML file on loopback and request it
with `Accept-Encoding: gzip`, then with `Accept-Encoding: identity`. An
eligible gzip response should have `Content-Encoding: gzip`; the plain variant
should have no content coding. Responses reaching negotiation vary on
`Accept-Encoding`, including responses that stay plain. The complete setup,
including a ready-to-run nginx config and curl commands, is in the
[operator guide](docs/README.md).

## A few operational facts

- Already encoded upstream responses pass through. The filter also avoids
  transforming `Cache-Control: no-transform` responses and responses carrying
  supported integrity digest headers.
- Compression can be skipped because of status, media type, size, client
  policy, a configured bypass, or encoder memory admission. Plain is a valid
  answer; the worker does not need another reason to sulk.
- Adaptive mode enables the gzip breach guard by default. It checks request
  headers, but cannot know whether an application reflects a secret beside
  attacker-controlled text. Keep sensitive routes uncompressed when needed,
  including static sidecars and any separately loaded filters.
- `autocompress_memory` is a per-worker encoder admission budget (64 MiB by
  default), not a cap on all worker memory.
- If nginx or Angie is behind a proxy, configure the upstream to send a plain
  response if you expect this filter to compress it. An upstream
  `Content-Encoding` is left alone.

The [configuration reference and behavior details](docs/README.md) cover
inheritance, cache keys, dictionaries, static files, logs, the breach guard,
limits and test evidence. Read it before deploying a configuration assembled
from snippets found in a server room at 2 a.m.

### Secrets in compressed pages

Adaptive mode enables `gzip_breach_guard` by default. It checks request
headers, but cannot know whether an application reflects a secret beside
attacker-controlled text. Keep sensitive routes uncompressed when needed,
including static sidecars and any separately loaded filters. For a legacy gzip
route, this enables the guard for an account area:

```nginx
location /account/ {
    gzip_breach_guard on;
}
```

If you manage the policy with a map instead, this `http` fragment marks
credentialed requests under the indicated conditions as `no-transform`. It
leaves existing cache-control headers in place. If a location sets its own
`add_header` directives, repeat the policy there as needed.

```nginx
map "$http_sec_fetch_site|$http_cookie$http_authorization" $breach_cache_control {
    default                   "no-transform";
    "~^[^|]*\|$"              "";  # no cookie and no password
    "~^(same-origin|none)\|"  "";  # from your own site, or typed in by the user
}
add_header Cache-Control $breach_cache_control always;
```

The guard cannot see secrets embedded by the application, and it does not
cover static sidecars or an upstream that already sends compressed content.
To keep a route plain, set `autocompress off;`, `gzip off;`, `brotli off;` and
`zstd off;` in its serving location, disable static compression, and make the
upstream send an uncompressed response.
See the [guard details](docs/README.md#logs-and-the-breach-guard).

#### An upstream that compresses by itself

If you want this filter to compress a proxied response, configure the upstream
to send a plain body. The upstream may still choose a coding even when the
request omits `Accept-Encoding`; check that its response has no
`Content-Encoding` header. A `proxy_set_header` in a block replaces inherited
header settings as a group, so repeat any settings the location needs.

```nginx
location / {
    proxy_set_header Host $host;
    proxy_set_header Accept-Encoding "";
    proxy_pass http://127.0.0.1:8080;
}
```

Keep forwarding `Accept-Encoding` if it is part of a signed request.

## Logging and performance

Log `$autocompress_coding`, `$autocompress_level`, `$autocompress_step` and
`$autocompress_reason` to see what the filter chose and why a request stayed
plain. `autocompress_memory` is a per-worker encoder admission budget, with a
default of 64 MiB. Buffers and other worker allocations are accounted for
separately.

For a log format you can select in `access_log`, add this in `http`:

```nginx
log_format compression '$status $autocompress_coding $autocompress_level $autocompress_step '
                       '$autocompress_bytes_in $autocompress_bytes_out $autocompress_reason';
```

Compare bytes sent and latency under sustained load with a traffic mix and
`Accept-Encoding` values representative of your clients. The [technical guide](docs/README.md)
describes the measurements and their limits.

## zlib-ng, the predecessor, and the patch

Autocompress grew from the gzip-only
[nginx-filter-zlibng2-module](https://github.com/myguard-labs/nginx-filter-zlibng2-module).
That module uses zlib-ng for gzip responses while retaining nginx's gzip
configuration. It is in maintenance mode; new work continues here. The
[WordPress article about nginx-filter-zlibng2-module](https://deb.myguard.nl/articles/nginx-zlib-ng-module/)
covers the original module. Use one of these two dynamic modules per server.

There is also the zlib-ng project's
[`1.30.0-zlib-ng.patch`](https://github.com/zlib-ng/patches/blob/34ac8aa761329e06d7f79da596bccf2275057c35/nginx/1.30.0-zlib-ng.patch).
That patch changes nginx's built-in gzip integration to use zlib-ng when
building nginx. Autocompress is instead a separately loaded response filter
with its own encoder. The patch and module are different ways to wire zlib-ng
into the gzip path; pick the one that fits how you build and operate nginx.

For the broader adaptive-compression story, see the
[WordPress article about nginx-autocompress-module](https://deb.myguard.nl/articles/nginx-autocompress-module/).

## Project links

- [Technical documentation](docs/README.md)
- [Contributing and CI](CONTRIBUTING.md)
- [Changelog](CHANGES)
- [BSD 2-Clause license](LICENSE)
- [CI status](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml)

If you redistribute a built module, include the [licence notices for bundled
zlib-ng, Zstandard and Brotli](licenses/).
