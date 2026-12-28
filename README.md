# nginx-autocompress-module

## Project checks

[![CI status](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml)
[![Build and test](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml)
[![Lint](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml)
[![Fuzzing](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml)
[![Bump versions](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/bump.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/bump.yml)

See the workflow files for [AddressSanitizer](.github/workflows/asan.yml),
[CI Deep](.github/workflows/ci-deep.yml), [CodeQL](.github/workflows/codeql.yml),
[Scheduled failure notifications](.github/workflows/notify-scheduled-failure.yml),
[Security scanners](.github/workflows/security-scanners.yml), and [Valgrind](.github/workflows/valgrind.yml).

- Pull request CI runs [build and test](.github/workflows/build-test.yml),
  [lint](.github/workflows/lint.yml), [security scanners](.github/workflows/security-scanners.yml)
  and [CodeQL](.github/workflows/codeql.yml). Open the CI badge and select a run
  to see the individual job results.
- [CI Deep](.github/workflows/ci-deep.yml) adds [fuzzing](.github/workflows/fuzzing.yml),
  [Valgrind](.github/workflows/valgrind.yml) and [AddressSanitizer](.github/workflows/asan.yml).
  [Bump versions](.github/workflows/bump.yml) maintains the CI version pins.

## What the module does

Autocompress is a response filter for nginx and Angie. Enable it with
`autocompress on;` to negotiate Zstandard, Brotli, gzip or deflate. The filter
starts with the client's preferences, then uses response size and worker load
to select the coding and level. It can reduce the compression effort as worker
load rises.

You can also load the module and keep `gzip on;`. This uses the module's zlib-ng
encoder with your existing nginx gzip settings. Adaptive compression stays off
until you enable it.

## Install

Build against nginx 1.26.3 or later, or Angie, with HTTP gzip support compiled
in. You need Rust 1.85 or later. The default Cargo build includes Brotli and
Zstandard. The [CI version pins](.github/versions.env) list the server and
toolchain versions tested by this checkout.

Get the source for the exact server product and version you run. Use
`nginx -V` or `angie -V` to see the server's build arguments and configure that
source to match. Include `--with-compat` if it appears in the server's arguments.
For a packaged Angie build, follow the
[Angie instructions for external modules](https://en.angie.software/angie/docs/installation/external-modules/#building-a-module-for-the-packaged-version-of-angie-or-angie-pro).

A basic Debian or Ubuntu build needs the following development tools and headers.
Your server's configure options may require other development libraries.

```sh
apt-get install build-essential cmake clang libclang-dev libpcre2-dev zlib1g-dev
```

Run `make` in the configured server source. Then build from this checkout:

```sh
NGINX_BUILD_DIR=/absolute/path/to/server-source/objs cargo build --locked --release
```

Install `target/release/libngx_http_autocompress_filter_module.so` on the server.
In the top level of the server configuration, load the module from its
installed path.

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
```

To upgrade an already loaded module, install the new binary at a new path and
update `load_module`. Check the configuration with `nginx -t` or `angie -t`.
Restart the service or use a server binary upgrade to load the new code.

## Try it on loopback

Save this example as `nginx.conf` in an empty scratch directory. In an
existing configuration, add the sample `server` alongside your other virtual
hosts and put the example gzip settings in that server block. This keeps the
other hosts' compression settings in place. Debian's `nginx.conf` already has
`gzip on;`, so the sample server can inherit that directive unless its own
configuration turns gzip off.

Start with legacy gzip at level 2. Then
[turn on adaptive compression](#turn-on-adaptive-compression) and repeat the
requests. Adaptive mode chooses the level and logs that it ignores the fixed
setting.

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

Substitute the module path. If 8080 is in use, change the port in `listen`
and both `curl` URLs. On Angie, run `angie` in place of `nginx`.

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
request should also return `Content-Encoding: gzip`. The identity request
returns a plain body.

## Turn on adaptive compression

Merge the settings below into your existing `http` block. Keep one
`gzip_proxied any;` if you are using the loopback example. For a live site,
use the proxy policy you intend for requests carrying `Via`.

```nginx
http {
    autocompress on;
    autocompress_bypass $arg_nocompress;
    gzip_proxied any;
}
```

Check the configuration with `nginx -t` before reloading. The loopback
requests above still work after the change.

## Roll out on one vhost

Keep the current configuration as a rollback copy, including all existing
location exclusions. On a site that already has legacy compression enabled,
add this line inside the canary `server` block only. Leave its sibling vhosts
unchanged.

```nginx
# Canary vhost
autocompress on;
```

Run `nginx -t` and then `nginx -s reload` (use `angie` for Angie). Check the
error log at `notice` level for the suppression message below. Request a
compressible page from both the canary and an unchanged sibling, with the same
`Accept-Encoding` header, and check the response encoding and decoded body.
For example, with legacy Brotli and gzip enabled, a request accepting
`br;q=0.1, gzip;q=1` selects gzip on the canary and Brotli on the sibling.
The debug error log identifies the adaptive compressor on the canary. Check
site-specific bypasses and exclusions too.

To roll back, restore the saved configuration, run `nginx -t` and
`nginx -s reload` again, and repeat the requests: the canary should return to
its previous legacy behavior while the sibling remains unchanged. Use the same
service-specific configuration and reload commands as your deployment.

## What gets compressed

The module honors the weights in `Accept-Encoding` first. On an eligible
route, `gzip;q=1, zstd;q=0.5` favors gzip. With equal weights the module can choose
among the eligible codings. Deflate is eligible only when its weight exceeds
gzip's. Set `autocompress_prefer` to `smaller`, `balanced` (the default), or
`faster` to tune that choice. Use `autocompress_codings` to restrict the
available codings.

Start with `autocompress on;` and check for inherited policy before adding
more directives. When a child inherits adaptive mode, `gzip off;` disables it
for all codings in that block. `brotli off;` and `zstd off;` exclude their own
codings. An explicit `autocompress on;` in the same block takes precedence over
all three legacy switches. With adaptive mode off, legacy gzip, Brotli and zstd
settings can still enable their respective filters.

Where `autocompress on` applies, it takes over dynamic compression from built-in
gzip and recognized standalone Brotli and Zstd filters. At startup and after an
applied reload, the error log at `notice` level shows one line per filter whose
dynamic compression was disabled in at least one such context. A suppressed
gzip filter produces this line.

```text
autocompress: ngx_http_gzip_filter_module dynamic compression is disabled where autocompress on applies
```

The notice applies only to dynamic compression in those contexts. Static sidecars
and locations where `autocompress off` applies keep their existing behavior.
`nginx -t` does not emit suppression notices.

When upgrading from fixed selection, remove the old `autocompress_types`,
`autocompress_min_length`, `autocompress_max_length` and codec-specific
`autocompress_*_level` and `autocompress_*_window` directives before running
`nginx -t`. See the [configuration reference](docs/README.md#configuration)
for contexts, defaults and coexistence rules.

### Response eligibility and upstream compression

Already encoded upstream bodies pass through. The filter also leaves alone
responses marked `Cache-Control: no-transform` or carrying an integrity digest
header visible to the filter. A response with a digest only in a trailer can
still be compressed.
Response size, media type, client policy, a bypass or encoder memory pressure
can leave a response plain. When the response reaches negotiation, the plain
variant also varies on `Accept-Encoding`.

#### An upstream that compresses by itself

If you want the edge to compress a proxied response, configure the upstream to
send a plain body. `proxy_set_header Accept-Encoding "";` omits the header,
but the upstream can still choose a coding. Check that the upstream response
has no `Content-Encoding` header.

Defining a `proxy_set_header` in a block replaces the inherited header settings
as a group. Repeat any settings that the location needs in that block. Keep
forwarding `Accept-Encoding` if it is part of a signed request.

Here is the proxy fragment. Set the upstream address for your site and enable
`autocompress on;` in the location or its parent.

```nginx
location / {
    proxy_set_header Host $host;
    proxy_set_header Accept-Encoding "";
    proxy_pass http://127.0.0.1:8080;
}
```

## Serve files compressed at deploy time

Put `app.js.br` and `app.js.zst` next to `app.js` and enable the static switches
in the relevant server or location. The static handler can serve these files
without encoding the body again. It tries the next eligible choice if a sidecar
is unavailable. There is also `gzip_static on;` when the server includes
nginx's gzip static module. Use a single owner for each static directive.
[Static file behavior and limits](docs/README.md#ready-made-files).

```nginx
location /assets/ {
    brotli_static on;
    zstd_static on;
}
```

## Dictionaries

For clients that support [Dictionary-Compressed Zstandard](https://www.rfc-editor.org/rfc/rfc9842),
configure `zstd_dcz_dict_file` with a file you control. The client must offer
`dcz` and identify a configured dictionary. The module checks the request and
transport before using it. Publish the dictionary over HTTPS and set
`Use-As-Dictionary` yourself so the client knows it can keep the file. Keep
secrets and visitor data out of dictionaries.

If a trusted proxy terminates TLS before nginx, set
`zstd_dcz_assume_secure_transport on;` only when every client path to that
nginx listener uses TLS up to the proxy. Otherwise nginx must see TLS itself
before the module will use a dictionary.

Responses on a dictionary-enabled path can vary on `Available-Dictionary`
and `Sec-Fetch-Site` as well as `Accept-Encoding`. Preserve these distinctions
when configuring an explicit cache key.

For legacy zstd with a pre-shared dictionary, set `zstd_dict_file` and
`zstd_dict_file_unsafe on;` in `http` and make sure `zstd on;` is in effect on
the serving route. Clients need the dictionary in advance. A public site is
a poor place to discover which clients forgot to bring it.

## Sensitive routes

### Secrets in compressed pages

When using Cache Turbo, `autocompress on;` also respects Cache Turbo's
per-response compression policy. Eligible public responses use the normal
client negotiation on a cache hit or fill. Cache bypasses, private responses
and entries without an eligibility decision use identity. An explicit
`cache_turbo off;` also keeps dynamic responses plain. See the [combined
deployment guide](https://github.com/myguard-labs/nginx-cache-turbo-module/blob/main/docs/autocompress.md).
nginx logs a notice on startup and successful reload when it detects the
Cache Turbo integration and at least one automatic location has
`gzip_breach_guard` enabled.

Adaptive mode enables `gzip_breach_guard` by default. It checks request headers
and can suppress dynamic compression on credentialed requests. It has no way
to tell whether your application puts a token beside reflected user input.
If a route needs to stay plain, set `autocompress off;`, `gzip off;`,
`brotli off;` and `zstd off;` in the serving location. Disable any static
compression and separately loaded compression filters for that route, and
configure the upstream to send plain responses. Check that the response you
serve has no `Content-Encoding` header.
[Guard details](docs/README.md#logs-and-the-breach-guard).

To enable the guard for an account area in legacy mode, put this in the
server block:

```nginx
location /account/ {
    gzip_breach_guard on;
}
```

If you manage the policy with a map instead, this `http` fragment marks
credentialed requests under the indicated conditions as `no-transform`.
It leaves existing cache-control headers in place. If a location sets its own
`add_header` directives, repeat the policy there as needed.

```nginx
map "$http_sec_fetch_site|$http_cookie$http_authorization" $breach_cache_control {
    default                   "no-transform";
    "~^[^|]*\|$"              "";  # no cookie and no password
    "~^(same-origin|none)\|"  "";  # from your own site, or typed in by the user
}
add_header Cache-Control $breach_cache_control always;
```

## Performance

Log `$autocompress_coding`, `$autocompress_level`, `$autocompress_step` and
`$autocompress_reason` to see what the filter chose and why a request stayed
plain. `autocompress_memory` is a per-worker encoder admission budget, with a
default of 64 MiB. Buffers and other worker allocations are accounted for separately.

For a log format you can select in `access_log`, add this in `http`:

```nginx
log_format compression '$status $autocompress_coding $autocompress_level $autocompress_step '
                       '$autocompress_bytes_in $autocompress_bytes_out $autocompress_reason';
```

Compare bytes sent and latency under sustained load with a traffic mix and
`Accept-Encoding` values representative of your clients. See the
[measurements and their setup](docs/README.md#what-the-measurements-show) and the
[comparison harness](ci/t/compare-modes.py).

If you redistribute a built module, include the [licence notices for bundled
zlib-ng, Zstandard and Brotli](licenses/).

## Where the gzip code comes from

Autocompress grew out of the gzip-only
[nginx-filter-zlibng2-module](https://github.com/myguard-labs/nginx-filter-zlibng2-module).
Use one of these modules per server. The
[MyGuard article about the gzip module](https://deb.myguard.nl/articles/nginx-zlib-ng-module/)
describes the original.

The zlib-ng project also publishes
[`1.30.0-zlib-ng.patch`](https://github.com/zlib-ng/patches/blob/34ac8aa761329e06d7f79da596bccf2275057c35/nginx/1.30.0-zlib-ng.patch),
which makes nginx's built-in gzip use zlib-ng at build time. Autocompress
loads as a dynamic module with its own response encoder. The server's
`gunzip` and compressed access logs still use the library nginx was linked
against.

Read the [MyGuard Autocompress article](https://deb.myguard.nl/articles/nginx-autocompress-module/)
for project background and the [technical guide](docs/README.md) for internals
and the exact revisions used in the comparisons.

[Contributing and CI](CONTRIBUTING.md) · [Changelog](CHANGES) · [BSD 2-Clause license](LICENSE)
