# nginx-autocompress-module

`autocompress on;` gives nginx and Angie one response filter for Zstandard, Brotli,
gzip and deflate. The filter starts with what the client accepts, then uses the
body size and worker load to pick a coding and level. The filter can spend less CPU on compression as the worker gets busy.
You can spend less time staring at compression levels.

Already happy with gzip? Load the module and keep `gzip on;`. That uses the
module's zlib-ng encoder with nginx's gzip configuration. Adaptive compression
is off until you enable it.

[![CI](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml)

## Where the gzip code comes from

This project grew out of the gzip-only **nginx-filter-zlibng2-module**. Use one
of the two modules in a server. For the original, see the
[nginx-filter-zlibng2-module GitHub repository](https://github.com/myguard-labs/nginx-filter-zlibng2-module)
and [its MyGuard article](https://deb.myguard.nl/articles/nginx-zlib-ng-module/).

There is also a build-time option from the zlib-ng project:
[`1.30.0-zlib-ng.patch`](https://github.com/zlib-ng/patches/blob/34ac8aa761329e06d7f79da596bccf2275057c35/nginx/1.30.0-zlib-ng.patch).
It makes nginx itself use zlib-ng while keeping nginx's gzip filter. Autocompress
loads as a dynamic module and uses its own encoder for responses. The server's
`gunzip` and compressed access logs still use whatever nginx was linked against.

For the longer story, see the [MyGuard article about Autocompress](https://deb.myguard.nl/articles/nginx-autocompress-module/).
The [technical guide](docs/README.md) explains the internals and labels the
historical revisions used for its comparisons.

## Install

Use nginx 1.26.3 or later, or Angie, with HTTP gzip support compiled in.
The module requires Rust 1.85 or later. The default Cargo build includes Brotli
and Zstandard. See the [CI version pins](.github/versions.env) for the server
and toolchain versions used by this checkout.

Use the source for the exact server product and version you run. Check its
build arguments with `nginx -V` or `angie -V`, then configure the source to match.
Include `--with-compat` when the installed server uses it. For a packaged Angie
build, follow the [Angie instructions for external modules](https://en.angie.software/angie/docs/installation/external-modules/#building-a-module-for-the-packaged-version-of-angie-or-angie-pro).

A basic Debian or Ubuntu build needs the following development tools and headers.
Your server's configure options may require other development libraries.

```sh
apt-get install build-essential cmake clang libclang-dev libpcre2-dev zlib1g-dev
```

Run `make` in the configured server source. Then build from this checkout:

```sh
NGINX_BUILD_DIR=/absolute/path/to/server-source/objs cargo build --locked --release
```

Copy `target/release/libngx_http_autocompress_filter_module.so` to the server
and load it at the top level of the configuration. Use the actual installed
path in place of the example.

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
```

When upgrading an already loaded module, install the new binary at a new path
and update `load_module` to point there. Check the configuration with `nginx -t`
or `angie -t` before applying it. For the upgrade, restart the service or use
a server binary upgrade to load the new code.

## Try it on loopback

Save this as `nginx.conf` in a scratch directory. The `http` settings can also
be merged into a real configuration. Keep one copy of each directive in the
block. Debian's `nginx.conf` already has `gzip on;`.

Adaptive mode chooses the gzip level and logs that it ignores the fixed setting.
To compare with legacy gzip at level 2, change `autocompress on;` to
`autocompress off;` and run the same requests.

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
pid logs/nginx.pid;

events {}

http {
    gzip on;
    gzip_comp_level 2;
    autocompress on;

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

Expect HTTP 200 and `Vary: Accept-Encoding` on both responses. The first should
also say `Content-Encoding: gzip`. The second body is plain.

## What gets compressed

Client weights come first. On an eligible route, `gzip;q=1, zstd;q=0.5` favors
gzip. Equal weights let the module make the trade-off. Deflate can enter the
running only when its weight exceeds gzip's. `autocompress_prefer` sets the
site's bias to `smaller`, `balanced` (the default), or `faster`.
`autocompress_codings` restricts the available codings.

Start with `autocompress on;` and check for inherited policy before adding
more directives. When a child inherits adaptive mode, `gzip off;` disables it
for all codings in that block. `brotli off;` and `zstd off;` exclude their own
codings. An explicit `autocompress on;` in the same block takes precedence over
all three legacy switches. With adaptive mode off, legacy gzip, Brotli and zstd
settings can still enable their respective filters.
When upgrading from fixed selection, remove the old `autocompress_types`,
`autocompress_min_length`, `autocompress_max_length` and codec-specific
`autocompress_*_level` and `autocompress_*_window` directives before running
`nginx -t`. See the [configuration reference](docs/README.md#configuration)
for contexts, defaults and coexistence rules.

Already encoded upstream bodies pass through. The filter also leaves alone
responses marked `Cache-Control: no-transform` or carrying an integrity digest
header visible to the filter. A response with a digest only in a trailer can
still be compressed.
A response can go out plain because of its size, type, client policy, a bypass,
or encoder memory pressure. Varying on `Accept-Encoding` also applies to the
plain variant when the response reaches negotiation.

If you want the edge to compress a proxied response, configure the upstream to
send a plain body. `proxy_set_header Accept-Encoding "";` omits the header,
but the upstream can still choose a coding. Check that the upstream response
has no `Content-Encoding` header.

Defining a `proxy_set_header` in a block replaces the inherited header settings
as a group. Repeat any settings that the location needs in that block. Keep
forwarding `Accept-Encoding` if it is part of a signed request.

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

Responses on a dictionary-enabled path can vary on `Available-Dictionary`
and `Sec-Fetch-Site` as well as `Accept-Encoding`. Preserve these distinctions
when configuring an explicit cache key.

For legacy zstd with a pre-shared dictionary, set `zstd_dict_file` and
`zstd_dict_file_unsafe on;` in `http` and make sure `zstd on;` is in effect on
the serving route. Clients need the dictionary in advance. A public site is
a poor place to discover which clients forgot to bring it.

## Secrets in compressed pages

Adaptive mode enables `gzip_breach_guard` by default. It checks request headers
and can suppress dynamic compression on credentialed requests. It has no way
to tell whether your application puts a token beside reflected user input.
If a route needs to stay plain, set `autocompress off;`, `gzip off;`,
`brotli off;` and `zstd off;` in the serving location. Disable any static
compression and separately loaded compression filters for that route, and
configure the upstream to send plain responses. Check that the response you
serve has no `Content-Encoding` header.
[Guard details](docs/README.md#logs-and-the-breach-guard).

## Performance

Log `$autocompress_coding`, `$autocompress_level`, `$autocompress_step` and
`$autocompress_reason` to see what the filter chose and why a request stayed
plain. `autocompress_memory` is a per-worker encoder admission budget, with a
default of 64 MiB. Buffers and other worker allocations are accounted for separately.

Measure with your own traffic mix before calling anything faster. Compare
bytes sent and latency, including under sustained load. If your benchmark
client only offers zstd, it has quietly volunteered a much easier job than
your public site gets. See the [measurements and their setup](docs/README.md#what-the-measurements-show)
and the [comparison harness](ci/t/compare-modes.py).

If you redistribute a built module, include the [licence notices for bundled
zlib-ng, Zstandard and Brotli](licenses/).

[Contributing and CI](CONTRIBUTING.md) · [Changelog](CHANGES) · [BSD 2-Clause license](LICENSE)
