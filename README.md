# nginx-autocompress-module

## Project checks

[![CI status](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml)
[![Build and test](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml)
[![Lint](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml)
[![Fuzzing](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml)
[![Bump versions](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/bump.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/bump.yml)

See the workflow files for [AddressSanitizer](.github/workflows/asan.yml),
[CI Deep](.github/workflows/ci-deep.yml), [CodeQL](.github/workflows/codeql.yml),
[Compression benchmark](.github/workflows/compare.yml),
[Scheduled failure notifications](.github/workflows/notify-scheduled-failure.yml),
[Security scanners](.github/workflows/security-scanners.yml), and [Valgrind](.github/workflows/valgrind.yml).

- Pull request CI runs [build and test on nginx mainline](.github/workflows/build-test.yml),
  [lint](.github/workflows/lint.yml) and [security scanners](.github/workflows/security-scanners.yml).
  Open the CI badge and select a run
  to see the individual job results.
- [CI Deep](.github/workflows/ci-deep.yml) runs the full suites on mainline, stable,
  the oldest supported nginx and Angie. It adds [CodeQL](.github/workflows/codeql.yml),
  [fuzzing](.github/workflows/fuzzing.yml), [Valgrind](.github/workflows/valgrind.yml)
  and [AddressSanitizer](.github/workflows/asan.yml).
  [Bump versions](.github/workflows/bump.yml) maintains the CI version pins.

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
Zstandard files, and dynamic dictionary compression with Zstandard (`dcz`) and
Brotli (`dcb`). It works with nginx and
Angie. `gzip on;` alone keeps the legacy gzip mode; adaptive selection stays
off until you enable `autocompress on;`. It leaves a body that is already
compressed as it is, unless you enable
[`autocompress_decompress on;`](#an-upstream-that-sends-brotli-or-zstandard-to-everyone).

## Build and load

Build against nginx 1.26.3 or later, or Angie, with HTTP gzip support. Match
the exact server version and build options that will load the module. This
checkout requires Rust 1.85 or later; the default build includes Brotli and
Zstandard.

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

For an upgrade, install the new module binary at a new path and update
`load_module`. Check the configuration with `nginx -t` (or `angie -t`), then
restart the service or perform a server binary upgrade to load the new code.
For packaged Angie, follow its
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
With `autocompress on`, all built-in dynamic codings are enabled by default.
They include `zstd`, `br`, `gzip`, `deflate`, and `dcz` and `dcb` for eligible clients
with a matching [dictionary](#dictionaries). Set `autocompress_codings` in
`http`, `server` or `location`. A child inherits the list unless it has its own
directive.

- `autocompress_codings all -br -dcz;` disables Brotli and dictionary negotiation.
- `autocompress_codings zstd gzip -dcz;` enables plain zstd and gzip in that
  near-tie order. Existing lists with `zstd` also enable eligible `dcz` by default.
- `autocompress_codings dcz gzip;` allows `dcz` and gzip.
  `autocompress_codings all -zstd;` keeps `dcz` and `dcb` available, and
  `autocompress_codings all -zstd -dcz;` disables zstd, `dcz` and `dcb`.
- `autocompress_codings all -br;` and `autocompress_codings all -dcz;` each leave
  `dcb` out too. A list of your own offers `dcb` only if it names it, such as
  `autocompress_codings dcb zstd gzip -dcz;`.
- `autocompress_codings all;` restores the built-in list in a child. The usual
  compression bypasses and eligibility rules still apply.

An explicit `autocompress on;` takes precedence over legacy `gzip off;`, `brotli off;` and
`zstd off;` in that same block. Inherited adaptive mode can be disabled for a
route with `autocompress off;`, which returns coding control to the legacy
switches. The `*_static` directives still control precompressed sidecars.
When no static handler serves an accepted sidecar, a request that only accepts an
excluded coding gets the plain body when identity is acceptable.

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

Restart the loopback server with the updated configuration and repeat the
gzip and identity requests. With the default build and no separate legacy zstd
filter, also request the page with `Accept-Encoding: zstd`; an eligible
response should have `Content-Encoding: zstd`. This distinguishes adaptive
selection from the original gzip-only setup. Responses reaching negotiation
vary on `Accept-Encoding`, including responses that stay plain. The [operator guide](docs/README.md)
covers the configuration details and response behavior.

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

## A few operational facts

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

- `AUTOCOMPRESS_REPORT=1 nginx -t` prints what holds in each server and
  location as one JSON object per line. The output has server and location
  names as written, which can hold secrets. See the
  [configuration report](docs/README.md#configuration-report).
- Already encoded upstream responses pass through, except where
  `autocompress_decompress` unpacks them. The filter also avoids
  transforming `Cache-Control: no-transform` responses and responses carrying
  supported integrity digest headers.
- Compression can be skipped because of status, media type, size, client
  policy, a configured bypass, a CPU budget, or encoder memory admission. The
  response can stay plain even when a client sends `identity;q=0` and considers
  identity unacceptable.
- Adaptive mode enables the gzip breach guard by default. It checks request
  headers, but cannot know whether an application reflects a secret beside
  attacker-controlled text. Keep sensitive routes uncompressed when needed,
  including static sidecars and any separately loaded filters.
- `autocompress_memory` is a per-worker admission budget for encoders and for
  the decoders of `autocompress_decompress` (64 MiB by default), not a cap on
  all worker memory.
- For proxied responses, configure the upstream to send a plain response if
  you expect this filter to compress it. Without `autocompress_decompress`,
  an upstream `Content-Encoding` is left alone.

### Hints from the application

With `autocompress_upstream_hint on;` in a location, its upstream can send
`X-Autocompress-Hint: low-latency` (cheapest level, flushed at once) or
`bypass` (plain response). The client never sees the header. Use it only for an
upstream that you trust; `Cache-Control: no-transform` remains the way to
forbid compression altogether. See
[the details and the cache rules](docs/README.md#hints-from-a-trusted-upstream).

### Response eligibility and upstream compression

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

Preserve signed request headers, including `Host` and `Accept-Encoding` when
they are part of the signature; adapt this example to the signing scheme.

#### An upstream that sends Brotli or Zstandard to everyone

`autocompress_decompress on;` does for Brotli and Zstandard what nginx's
`gunzip on;` does for gzip: a client that does not accept the coding gets the
plain body. It is off by default, works with and without `autocompress on;`,
and can be set in `http`, `server` or `location`.

```nginx
location / {
    autocompress_decompress on;
    proxy_pass http://127.0.0.1:8080;
}
```

A client that accepts the coding still gets the upstream's bytes unchanged, so
`sub_filter` and SSI cannot see into those. If they must work for everyone, ask
the upstream for a plain body as above. For all other clients they get the plain
body, and `autocompress on;` can then compress the result in a coding that the
client does accept. Caches keep what the upstream sent.

A response stays as it came, with its `Content-Encoding`, if it has
`Cache-Control: no-transform` or a digest header, is a partial response or made
by the `slice` module, or has more than one coding. That is also so if
`autocompress_memory` has no room; the error log then has a warning. A part of
an SSI page cannot stay as it came, because the page does not have that header:
without room the page is cut off there, and the error log says so. Before the
first byte of a body arrives a Brotli response counts for almost 15 MiB, so the
default of 64 MiB admits four at that moment. After that byte it counts for its
real window. A Zstandard body can have several frames. If a later one needs more
memory than there is room for, the response is cut off, and the error log says
so. Raise the budget if many slow responses start at once.

The headers have left before the body is known to be good. If it turns out to be
damaged or cut off, to need a window over 8 MiB, or to be a bomb (over 64 MiB,
and over 1032 times its packed size), the error log says so and the response
ends without being completed: nginx closes the connection, or in HTTP/2 resets
only that stream. An HTTP/1.0 client cannot tell that from the end of the body.

The [configuration reference and behavior details](docs/README.md) cover
inheritance, cache keys, dictionaries, static files, logs, the breach guard,
limits and test evidence. Read it before deploying a configuration assembled
from snippets found in a server room at 2 a.m.

## Dictionaries

A client that already has a dictionary you published can get a page compressed
against it: as `dcz` (Zstandard) or `dcb` (Brotli), both from RFC 9842. One
`zstd_dcz_dict_file` serves both, and the `zstd_dcz_*` safety rules hold for
both.

For dictionary compression, preserve `Available-Dictionary` and
`Sec-Fetch-Site` as well as `Accept-Encoding` in explicit cache keys. If a
cache serves both secure and insecure transport, keep their dictionary variants
separate. Legacy `zstd_dict_file` with `zstd_dict_file_unsafe on;` requires
clients to have the same pre-shared dictionary. See the [dictionary configuration](docs/README.md#dictionaries)
for transport, publishing and selection requirements.
nginx checks TLS on the connection it receives. Use
`zstd_dcz_assume_secure_transport on;`
only when all traffic on that listener reached a trusted proxy over TLS. If a
proxy sends both HTTP and HTTPS clients to nginx over TLS, keep dictionary
compression disabled on the shared listener or route the HTTPS traffic to a
separate listener.

To introduce, retire and roll back dictionary versions behind a cache, use the
[recipes for JSON and for versioned JavaScript and CSS](docs/README.md#rolling-out-dictionary-versions).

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
To keep a route plain, set `autocompress off;` and `gzip off;` in its serving
location; also set `brotli off;` and `zstd off;` where those directives are
available. Disable static compression and separately loaded compression filters,
and make the upstream send an uncompressed response. Invalidate previously
encoded entries in any intermediary cache. For every coding the deployed
filters can emit, make a representative request that would otherwise qualify
for that coding, including required credentials and codec-specific prerequisites.
Offer the coding in `Accept-Encoding`. For dictionary compression, exercise
eligible secure `dcz` and `dcb` negotiation with a matching `Available-Dictionary`
as described above. Check the expected successful status and intended page body,
and verify that the response has no `Content-Encoding` header.
See the [guard details](docs/README.md#logs-and-the-breach-guard).

## Performance

Log `$autocompress_coding`, `$autocompress_level`, `$autocompress_step` and
`$autocompress_reason` to see what the filter chose and why a request stayed
plain. `autocompress_memory` is a per-worker encoder admission budget, with a
default of 64 MiB. Buffers and other worker allocations are accounted for
separately.

`brotli_comp_level 10` and `11` (the automatic mode never uses them) need much more
memory than the other levels. At 64 MiB only bodies up to 32,510 bytes get level 10
and up to 16,384 bytes level 11; longer ones, and those of unknown length, get a
lower level. A crafted body can keep a worker busy, during which it serves nothing
else: about 0.8 s for 32,511 bytes at level 10, and far longer for larger bodies,
which a higher `autocompress_memory` lets reach these levels. Use them only for
content that you trust. See
[Brotli levels 10 and 11](docs/README.md#brotli-levels-10-and-11).

`autocompress_cpu_budget 10%;` in `http` or `server` limits the CPU time that the
compressors of one server use in each worker. It is off by default and soft: as
the budget fills, new responses get cheaper codings and then a plain body. See
[the details](docs/README.md#a-cpu-budget-for-each-server).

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
covers the original module. Use one of these two dynamic modules per nginx or
Angie instance; its virtual hosts share the global module load.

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

If you redistribute a built module, include the [license notices for bundled
zlib-ng, Zstandard and Brotli](licenses/).
