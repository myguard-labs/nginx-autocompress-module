# nginx-autocompress-module

## Project checks

[![CI status](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml)
[![CI Deep](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci-deep.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci-deep.yml)
[![AddressSanitizer](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/asan.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/asan.yml)
[![Valgrind](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/valgrind.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/valgrind.yml)
[![CodeQL](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/codeql.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/codeql.yml)
[![Security scanners](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/security-scanners.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/security-scanners.yml)
[![Scheduled failure notifications](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/notify-scheduled-failure.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/notify-scheduled-failure.yml)
[![Build and test](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml)
[![Lint](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml)
[![Fuzzing](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml)
[![Compression benchmark](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/compare.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/compare.yml)
[![Bump versions](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/bump.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/bump.yml)

- **CI** runs **Build and test** on nginx mainline, **Lint** and **Security
  scanners** for pull requests. The scanners run Semgrep, C analysis tools
  and cargo-deny.
- **CI Deep** runs the full suites on nginx mainline, stable, the oldest
  supported nginx and Angie. **Fuzzing** exercises generated inputs.
- **AddressSanitizer** catches memory errors while nginx handles requests.
  **Valgrind** uses Memcheck to find invalid memory access and leaks.
  **CodeQL** analyzes the Rust source for security issues.
- **Compression benchmark** measures output sizes, speed and CPU cost each month
  on GitHub's runners. Only the sizes are exact there.
- **Bump versions** maintains the versions used in CI. The **Scheduled failure
  notifications** workflow opens or updates an issue when a scheduled CI Deep,
  Bump versions or Compression benchmark run fails or is cancelled.

## Dynamic and adaptive compression

Autocompress is an HTTP response filter for nginx and Angie. It can compress
a page as your application generates it, even when the final size is unknown.
That is **dynamic compression**. A precompressed file such as `app.js.br`
takes a separate path and needs no encoder at request time.

With **adaptive compression**, the worker also chooses the encoding and
compression level for each response. A quiet worker can spend more CPU time
saving bandwidth. As demand rises, the next response can use a cheaper level
or a different encoding that the client accepts equally well.

### Roll out on one vhost

Load the module once at the top level of the server configuration, using
the path to your installed module.

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
```

To enable adaptive compression for one virtual host, put this line in its
`server` block. The other virtual hosts keep their own policies.

```nginx
# Canary vhost
autocompress on;
```

In that server, Autocompress takes over dynamic compression from nginx gzip
and recognized Brotli and Zstandard filters. To roll back, remove the line
and restore the previous settings. An explicit `autocompress off;` returns
control to the legacy switches, which can still enable compression.

### How the worker chooses

1. **Check the response.** The filter considers status, media type, length
   and bypass rules, including the [BREACH guard](#secrets-in-compressed-pages).
   The default minimum for a known length is 256 bytes. An existing
   `Content-Encoding`, `Cache-Control: no-transform` or a supported integrity
   digest header leaves the body untouched. The exception is a Brotli or
   Zstandard body that
   [`autocompress_decompress on;`](#an-upstream-that-sends-brotli-or-zstandard-to-everyone)
   has unpacked first, which it never does with `no-transform` or a digest header.
2. **Honor the client's preferences.** With
   `Accept-Encoding: gzip;q=1, zstd;q=0.5`, gzip wins when both are eligible.
   A higher weight for `identity` selects the plain body. HTTP `deflate`
   requires a higher weight than gzip.
3. **Choose among equally preferred encodings.** The worker looks up the
   response size and its current load in a table of estimated output sizes
   and CPU costs. Unknown lengths have their own entry. The worker samples
   CPU use and, when available, time waiting for the CPU. It backs off under
   pressure and restores compression effort gradually.
4. **Stream the body.** The filter sets `Content-Encoding` and feeds chunks
   to one encoder for the response. A change in worker load affects later
   responses. Responses that reach negotiation carry `Vary: Accept-Encoding`,
   including those sent plain.

For example, these are the default model's choices when the client gives
all four encodings equal weight and memory is available.

| Response size | Light load (step 0) | Higher load (step 3) | Step 5 |
| --- | --- | --- | --- |
| 1,000 bytes | Brotli 5 | Zstandard 1 | Zstandard -1 |
| 64,000 bytes | Zstandard 6 | Zstandard 4 | Zstandard 1 |

A gzip-only client also benefits. For the 64,000-byte response the model
selects gzip levels 6, 2 and 1 at those same steps.
[How the model works](docs/README.md#the-automatic-choice)

### Site policy

To enable adaptive selection across servers, merge these settings into
`http`. Keep just one `gzip_proxied` directive in that block. Here, `any`
allows compression for requests carrying `Via`. The optional bypass lets
a request such as `/report?nocompress=1` skip adaptive compression.

```nginx
http {
    autocompress on;
    autocompress_bypass $arg_nocompress;
    gzip_proxied any;
}
```

- `autocompress_prefer balanced;` is the default. Choose `smaller` to favor
  bandwidth savings or `faster` to favor lower CPU cost.
- `autocompress_codings all;` allows all available encodings. For example,
  `autocompress_codings zstd gzip -dcz;` limits selection to plain Zstandard
  and gzip. A child location inherits the list unless it sets its own. `all`
  includes `dcz` and `dcb` for clients with a matching [dictionary](#dictionaries).
  A list of your own offers `dcb` only if it names it, and `all -br` and
  `all -dcz` leave `dcb` out too.
- `autocompress_memory` sets the per-worker budget in `http` for encoders and
  for the decoders of `autocompress_decompress`. The default is 64 MiB. If an
  encoder would exceed the budget, the worker can choose a lighter option or
  send the body plain. Other worker allocations are separate.
- `brotli_comp_level 10` and `11`, which adaptive mode never uses, need much more
  memory than the other levels. At 64 MiB only bodies up to 32,510 bytes get
  level 10 and up to 16,384 bytes level 11; longer ones, and those of unknown
  length, get a lower level. A crafted body can keep a worker busy, during which
  it serves nothing else. At level 10 that was about 0.8 s for 32,511 bytes, one
  more than the default budget lets through, and far longer for the larger bodies
  that a higher `autocompress_memory` lets reach these levels.
  Use them only for content that you trust. See
  [Brotli levels 10 and 11](docs/README.md#brotli-levels-10-and-11).
- `autocompress_cpu_budget 10%;` in `http` or `server` limits the CPU time that
  the compressors of one server use in each worker. It is off by default and
  soft: as the budget fills, new responses get cheaper codings and then a plain
  body. See [the details](docs/README.md#a-cpu-budget-for-each-server).
- `autocompress_upstream_hint on;` in a location lets its upstream send
  `X-Autocompress-Hint: low-latency` (cheapest level, flushed at once) or
  `bypass` (plain response). The client never sees the header. Use it only for
  an upstream that you trust; `Cache-Control: no-transform` remains the way to
  forbid compression altogether. See
  [the details and the cache rules](docs/README.md#hints-from-a-trusted-upstream).

A child's `gzip off;` disables inherited adaptive compression for every coding.
`brotli off;` excludes `br` and `dcb`, and `zstd off;` excludes `zstd` and `dcz`. An explicit
`autocompress on;` in the same block takes precedence over those switches.
[Configuration reference](docs/README.md#configuration)

## BREACH and sensitive routes

### Secrets in compressed pages

Consider an account page that displays a search term and includes a secret
CSRF token in a form. Compression can make the response shorter when parts
of the two strings match. HTTPS encrypts the content, but an observer can
still see changes in the amount of data sent. This is the compression side
channel behind [BREACH](https://www.breachattack.com/).

**Keep pages that mix secrets and reflected input uncompressed.** The
`gzip_breach_guard` directive adds a precaution based on the main request's
headers. It covers every dynamic encoding this module handles and suppresses
nginx's built-in gzip when it blocks compression. Adaptive mode enables it
by default. Legacy modes require an explicit opt-in.

Without `Cookie` or `Authorization`, the guard allows normal negotiation.
If either header is present, the guard requires exactly one `Sec-Fetch-Site`
field with the value `same-origin` or `none`. A missing or repeated field,
`same-site`, `cross-site` or any other value skips dynamic compression.

The guard cannot see secrets in the response body. For a legacy gzip
location where header-based protection is appropriate, enable it
explicitly.

```nginx
location /account/ {
    gzip_breach_guard on;
}
```

For a route that must always stay plain, set `autocompress off;` and
`gzip off;` in the serving location. Also set `brotli off;` and `zstd off;`
where available. Disable precompressed files and separate compression
filters for that route. Make the upstream send a plain body, disable
compression at any CDN and invalidate cached encoded copies.

If intermediaries also need a `no-transform` policy, this `http` example
adds it for requests with nonempty credentials unless the request reports
`same-origin` or `none`. Locations with their own `add_header` directives
may need to repeat the header rule.

```nginx
map "$http_sec_fetch_site|$http_cookie$http_authorization" $breach_policy {
    default                   "no-transform";
    "~^[^|]*\|$"              "";
    "~^(same-origin|none)\|"  "";
}
add_header Cache-Control $breach_policy always;
```

[Guard behavior and logging](docs/README.md#logs-and-the-breach-guard)

## Native zlib-ng for gzip and deflate

The module uses [zlib-ng](https://github.com/zlib-ng/zlib-ng) for both gzip
and HTTP deflate. The Rust encoder calls the native `zng_*` API through
`flate2` and `libz-ng-sys`. The module carries its own encoder, so nginx can
keep using its existing zlib for other work. No server-wide zlib replacement
or nginx patch is required.

The client still receives standard HTTP encodings. Both use DEFLATE data.
`Content-Encoding: gzip` wraps it in a gzip stream, while
`Content-Encoding: deflate` uses the zlib wrapper. Clients need no special
zlib-ng support. Brotli and Zstandard use their own encoders.

With only `gzip on;`, nginx's familiar gzip settings control dynamic
compression. Debian's `nginx.conf` already has `gzip on;`, so keep that
directive only once when adapting this standalone configuration.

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

In gzip-only mode, nginx's default level and an explicit level 1 have the
same effect. The module uses zlib-ng level 1 for bodies known to be at most
1 KiB when compression starts and level 2 otherwise. The example selects
level 2 explicitly. In adaptive mode the model chooses gzip levels 1 through
6 and ignores fixed level settings.

Autocompress succeeds the gzip-only
[nginx-filter-zlibng2-module](https://github.com/myguard-labs/nginx-filter-zlibng2-module).
Load only one of the two modules per nginx or Angie instance.

## Proxies and caches

### Who chooses the encoding?

Let one layer own dynamic compression so the client preferences and BREACH
policy apply where the response is encoded.

#### An upstream that compresses by itself

An encoded upstream response passes through, unless `autocompress_decompress`
unpacks it. To let Autocompress choose the encoding, configure the application
to return a plain body. This location also removes `Accept-Encoding` from the
request sent to the application.

```nginx
location / {
    proxy_set_header Host $host;
    proxy_set_header Accept-Encoding "";
    proxy_pass http://127.0.0.1:8080;
}
```

An upstream can still compress when the header is absent. Preserve any
headers required by request signing. Defining `proxy_set_header` locally
replaces inherited settings as a group, so repeat the ones you need.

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

#### Cache Turbo

With Cache Turbo, adaptive compression follows the cache's per-response
policy. Eligible public responses use normal negotiation on hits and fills.
Private responses, bypasses and entries without a decision stay plain.
[Cache Turbo integration](docs/README.md#cache-turbo)

### Dictionaries

Dictionary compression lets the encoder reuse content the client already has:
as `dcz` (Zstandard) or `dcb` (Brotli), both from RFC 9842. It requires a
matching dictionary and secure transport. One `zstd_dcz_dict_file` serves both,
and the `zstd_dcz_*` safety rules hold for both.

Include `Available-Dictionary` and `Sec-Fetch-Site` alongside `Accept-Encoding`
in explicit cache keys. Keep secure and insecure variants separate.

nginx sees TLS on its own connection. Use `zstd_dcz_assume_secure_transport on;`
only on a listener where a trusted proxy guarantees every client used HTTPS.
[Dictionary configuration](docs/README.md#dictionaries)

To introduce, retire and roll back dictionary versions behind a cache, use the
[recipes for JSON and for versioned JavaScript and CSS](docs/README.md#rolling-out-dictionary-versions).

## Performance

Log the encoding, level and load step together to see how the worker
responds to demand. Define this format in `http` and select it with
`access_log`.

```nginx
log_format compression
    '$status $autocompress_coding $autocompress_level $autocompress_step '
    '$autocompress_bytes_in $autocompress_bytes_out $autocompress_reason';
```

The byte counters show how much each encoded response shrank or grew.
For a plain response, `$autocompress_reason` can distinguish a client
preference (`client`), a configured bypass (`bypass`), a hint from the upstream
(`upstream-hint`), the BREACH guard (`guard`), a CPU budget (`cpu-budget`) and
an exhausted memory budget (`memory`). A lighter choice under memory pressure
can report step 5 even on a quiet worker. `$autocompress_cpu_budget` is
`cheaper` when the server's CPU budget asked for a cheaper choice than the load
did, and `plain` when it left the body unencoded.
[Performance measurements](docs/README.md#what-the-measurements-show)
and [dashboard](docs/README.md#dashboard).

## Project links

- [Operator guide](docs/README.md)
- [Contributing](CONTRIBUTING.md)
- [Changelog](CHANGES)
- [BSD 2-Clause license](LICENSE)

Redistributions of the module must include the
[license notices for bundled zlib-ng, Zstandard and Brotli](licenses/).
