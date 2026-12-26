# nginx-autocompress-module

A dynamic HTTP response compression module for nginx and [Angie](https://angie.software/).
This source supports two ways to configure dynamic compression:

- **Replace stock nginx gzip.** Load the module and keep `gzip on;` and your existing
  `gzip_*` settings. The module uses [zlib-ng](https://github.com/zlib-ng/zlib-ng) for gzip.
- **Negotiate a content coding.** Set [`autocompress on;`](#autocompress) to offer Zstandard,
  Brotli, gzip and deflate in the default build. The client's `Accept-Encoding` weights
  come first. Among equally weighted codings, the module accounts for response size and
  worker load. Deflate is eligible only when its weight exceeds gzip's.

[![CI](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml)
[![Lint](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml)
[![Build&Test](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml)
[![Security Scanners](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/security-scanners.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/security-scanners.yml)
[![Fuzzing](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml)
[![Valgrind](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/valgrind.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/valgrind.yml)
[![CodeQL](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/codeql.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/codeql.yml)
[![ASan](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/asan.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/asan.yml)
[![CI Deep](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci-deep.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci-deep.yml)
[![Bump versions](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/bump.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/bump.yml)

The module is in development. Build it from source and try it on a test server.
See [GitHub Releases](https://github.com/myguard-labs/nginx-autocompress-module/releases)
for publication status. This source includes AC-53 adaptive selection, legacy Brotli and
zstd filter directives, `$autocompress_step`, and dynamic zstd dictionary compression.
Distribution packages for the module are pending.

The module supersedes
[nginx-filter-zlibng2-module](https://github.com/myguard-labs/nginx-filter-zlibng2-module).
Load only one of these modules at a time.

- [Install](#install)
- [Configure gzip](#configure)
- [Enable negotiation](#autocompress)
- [Serve ready-made compressed files](#ready-made-files)
- [What gets compressed](#what-gets-compressed)
- [Memory](#memory)
- [Performance](#performance)
- [Compare with nginx and the zlib-ng patch](#how-it-compares)
- [Technical guide](docs/README.md)
- [Changelog](CHANGES)

## How it compares

This module uses zlib-ng for dynamic gzip responses. The
[zlib-ng project patch](https://github.com/zlib-ng/patches/tree/master/nginx)
links nginx itself to zlib-ng and retains nginx's gzip filter. With this module,
[`gunzip` and compressed logs](#gunzip-and-compressed-logs) still use the library
linked into nginx. The module also protects responses with integrity headers from
transformation and sets [`Vary` where needed](#vary).

## Install

You need nginx 1.26.3 or later with built-in HTTP gzip support, or an Angie build
with that support. Build with Rust 1.85 or later. To reproduce the project's checks,
use the pinned Rust toolchain and server versions in [the CI version file](.github/versions.env).

Install a C compiler, `make`, `cmake`, clang and libclang, plus the development
libraries required by the server's build options. For a basic Debian or Ubuntu build:

```sh
apt-get install build-essential cmake clang libclang-dev libpcre2-dev zlib1g-dev
```

Run `nginx -V` or `angie -V` for the installed binary's version and configure arguments.
Use the exact server product and version, and configure its source tree with matching
build options. Include `--with-compat` when the target build uses it. For packaged
Angie or Angie PRO, follow the product and header matching steps in the
[official Angie build instructions](https://en.angie.software/angie/docs/installation/external-modules/#building-a-module-for-the-packaged-version-of-angie-or-angie-pro).
Official Angie packages are built without `--with-compat`.

After configuring the server source tree, build the server there and then build the module
from its own checkout:

```sh
# In the configured server source directory
make

# In the nginx-autocompress-module checkout
NGINX_BUILD_DIR=/absolute/path/to/server-source/objs cargo build --locked --release
```

Install `target/release/libngx_http_autocompress_filter_module.so` on your server.
Use its absolute path in a `load_module` line in the main configuration context:

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
```

Run `nginx -t` or `angie -t` before reloading the configuration. If the check reports
a version or binary compatibility mismatch, check the source tree and configure arguments
against the installed binary. The module also refuses to load if the server's gzip
directives differ in ways it cannot handle. When replacing an already loaded module
binary, restart the service or perform a binary upgrade so the server loads the new code.

### Compiler options

GCC is the default, and clang is supported too. If you override `CFLAGS` and want to
keep GCC link-time optimisation, include `-flto=auto -ffat-lto-objects`. Run
`cargo clean` after changing `CC` or `CFLAGS` so Cargo rebuilds zlib-ng.

You can also let clang optimise the C and the Rust code together:

```sh
CC=clang CFLAGS=-flto RUSTFLAGS=-Clinker-plugin-lto NGINX_BUILD_DIR=/path/to/nginx-source/objs \
    cargo build --locked --release --target x86_64-unknown-linux-gnu
```

The module is then in `target/x86_64-unknown-linux-gnu/release/`. This needs amd64, Rust 1.94 or later
from rustup, and a clang that is not newer than the LLVM of your Rust: `clang --version` and `rustc -vV`
show both. Rust 1.94 has LLVM 21, Rust 1.99 has LLVM 23. Older clangs work; 18, 21 and 23 are tested. If
something does not fit, the build stops with an error.

For a regular clang build, use `CC=clang`. If clang fails to link with the default
C flags, set `CFLAGS=` and rebuild after `cargo clean`.

## Configure

With the module loaded, `gzip on;` uses the replacement filter. The complete
loopback example below also shows settings you can merge into the existing `http`
block of a packaged nginx configuration. Keep a single setting for each directive in
that block and keep your site's own `server` blocks.
Debian's `nginx.conf` already has `gzip on;`.

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
pid logs/nginx.pid;

events {}

http {
    gzip on;
    gzip_comp_level 2;
    gzip_min_length 256;
    gzip_proxied any;
    gzip_types text/plain text/css text/xml text/javascript
               application/javascript application/json application/xml
               application/rss+xml application/atom+xml application/wasm
               image/svg+xml;

    server {
        listen 127.0.0.1:8080;

        location / {
            root html;
        }
    }
}
```

Save the example as `nginx.conf` in a scratch directory, substitute the installed
module path, and run these commands from that directory. If 8080 is already in use,
choose a free loopback port and update the listener and URLs.

```sh
mkdir -p logs html
awk 'BEGIN { for (i = 0; i < 80; i++) print "<p>Compression smoke test</p>" }' > html/index.html
nginx -p "$PWD/" -c nginx.conf -t
nginx -p "$PWD/" -c nginx.conf
curl -fsS -D - -o /dev/null -H 'Accept-Encoding: gzip' http://127.0.0.1:8080/index.html
curl -fsS -D - -o /dev/null -H 'Accept-Encoding: identity' http://127.0.0.1:8080/index.html
```

Expect HTTP 200 and `Vary: Accept-Encoding` on both responses. The first has
`Content-Encoding: gzip`. The second is plain and has no `Content-Encoding` header.
After testing both modes, run `nginx -p "$PWD/" -c nginx.conf -s quit` to stop the test server.
Use `angie` for the server commands when testing Angie.

See the [nginx gzip documentation][gzip] for the standard directives.
`gzip_types` adds types to the built-in `text/html` match. `gzip_min_length` applies
when the length is known, and `gzip_proxied` controls requests with a `Via` header.
With `gzip_comp_level 1`, the module uses zlib-ng level 1 when it knows before starting
compression that the response body is at most 1 KiB. Otherwise it uses level 2.
Set `gzip_comp_level 2` to use level 2 consistently. The module sets `Vary` as
described [below](#vary) and ignores `gzip_hash` and `postpone_gzipping`.
See [logging variables](#variables) for recording the chosen coding and compression ratio.

[gzip]: https://nginx.org/en/docs/http/ngx_http_gzip_module.html

### autocompress

Set `autocompress on;` for adaptive, client-weighted negotiation. Add these settings
to the existing `http` block in the loopback example. The example repeats
`gzip_proxied any;`, which should appear only once. A child location with an explicit
`gzip off;` needs its own `autocompress on;` to keep adaptive mode there.

```nginx
http {
    autocompress on;
    autocompress_bypass $arg_nocompress;
    gzip_proxied any;
}
```

Test the configuration, then reload the loopback server:

```sh
nginx -p "$PWD/" -c nginx.conf -t && nginx -p "$PWD/" -c nginx.conf -s reload
```

Once the new workers are serving, send these requests:

```sh
curl -fsS -D - -o /dev/null -H 'Accept-Encoding: br, zstd;q=0.5' http://127.0.0.1:8080/index.html
curl -fsS -D - -o /dev/null -H 'Accept-Encoding: zstd, br;q=0.5' http://127.0.0.1:8080/index.html
curl -fsS -D - -o /dev/null -H 'Accept-Encoding: identity' http://127.0.0.1:8080/index.html
```

Expect HTTP 200 and `Vary: Accept-Encoding` on all three responses. The first two have
`Content-Encoding: br` and `Content-Encoding: zstd`, respectively. The third is plain
with no `Content-Encoding` header.

When upgrading a fixed-selection configuration, remove the old `autocompress_types`,
`autocompress_min_length`, `autocompress_max_length` and codec-specific `autocompress_*_level`
and `autocompress_*_window` directives before testing the configuration. The compatibility
settings below cover type and minimum length. `zstd_max_length` replaces the maximum
for zstd only. Larger bodies can still get another coding in adaptive mode. To keep a fixed gzip level,
set `autocompress off;`, `gzip on;`, `brotli off;` and `zstd off;` in that location, and choose a
level with `gzip_comp_level`.

| Directive | Default | Meaning |
| --- | --- | --- |
| `autocompress on \| off` | `off` | `off` leaves the location to its independently enabled gzip, Brotli and zstd filters |
| `autocompress_codings coding ...` | `zstd br gzip deflate` | The codings on offer, with order used for near ties in predicted cost |
| `autocompress_prefer smaller \| balanced \| faster` | `balanced` | The trade-off between response size and CPU time |
| `autocompress_bypass string ...` | none | The response stays plain if one of the strings is not empty and not `0` |
| `autocompress_memory size` | `64m` | The most [memory](#memory) for the compressors of one worker, at least `1m` |

`autocompress_memory` goes in `http`. The others go in `http`, `server` and `location`, and `autocompress` also in `if` in `location`. A block
takes over what it does not set itself from the block around it. nginx rejects a coding that
the module does not have or a list that names the same coding twice.

What else counts with `autocompress on`:

| Existing settings | Effect in adaptive mode |
| --- | --- |
| `gzip_http_version`, `gzip_disable`, `gzip_proxied` | Apply to all offered codings. With no explicit `gzip_proxied`, requests with `Via` are eligible. |
| Legacy encoding switches | A child `gzip off` disables adaptive compression there. A child `brotli off` or `zstd off` removes only that coding. A same-block `autocompress on` takes precedence. |
| `gzip_types`, `brotli_types`, `zstd_types` | Add to the built-in compressible types. |
| `gzip_min_length`, `brotli_min_length`, `zstd_min_length`, `zstd_max_length` | The shortest explicit minimum replaces 256 bytes. The zstd maximum only limits zstd. |
| `zstd_bypass`, `zstd_bypass_vary` | Bypass all adaptive codings. In legacy mode the bypass applies to zstd. Use `zstd_bypass_vary` to name the request header that controls a bypass. |
| `gzip_breach_guard` | Defaults to on here and off in legacy modes. It can leave credentialed requests plain across all dynamic codings this module handles. |
| Legacy level, window and buffer settings, `zstd_long`, `zstd_target_cblock_size`, `zstd_max_cctx_memory` | Adaptive mode chooses its own parameters and logs explicitly configured tuning it ignores. `autocompress_memory` is the only memory limit there. |

- nginx's own gzip does nothing there, also with `gzip on`.
- `Vary: Accept-Encoding` is sent with every response that some client could get compressed, also with
  those that `autocompress_bypass` keeps plain.

When the legacy Vary setting leaves a recognized direct request-header dependency uncovered, the module emits
`Vary: *` to prevent unvalidated reuse. Set the cache policy for standalone `autocompress_bypass`,
`map` outputs and other indirect predicates based on the request fields they use.
See the [technical compatibility guide](docs/README.md#ac-53-compatibility-with-nginx-brotli-and-zstd-settings).

Among eligible codings, the highest client weight wins. At equal weight the selector
weighs output size against CPU cost. Deflate is eligible only when its client weight
is greater than gzip's, even if gzip is absent from the configured list. Deflate uses
the [RFC 1950 zlib format](https://www.rfc-editor.org/rfc/rfc1950). An explicit preference
for `identity` above the best coding returns the plain body. For the header syntax,
see [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110#section-12.5.3).

#### An upstream that compresses by itself

With `autocompress on`, the upstream still receives the client's
`Accept-Encoding` unchanged. The module passes an already encoded response
through as received and logs `header` as `$autocompress_reason`. Adaptive
compression remains off by default.

To let the module choose the coding, disable compression at the upstream or
explicitly omit the header from the upstream request. Enable `autocompress on;`
in this location or an enclosing block.

```nginx
location / {
    proxy_set_header Host $host;
    proxy_set_header Accept-Encoding "";
    proxy_pass http://127.0.0.1:8080;
}
```

A block with any `proxy_set_header` of its own does not inherit the enclosing
block's `proxy_set_header` directives. Include the other headers the upstream
needs in the same block. Use `fastcgi_param HTTP_ACCEPT_ENCODING "";` for
FastCGI. Use `uwsgi_param` or `scgi_param` with the same name and value for
uwsgi or SCGI. Each of these directives also replaces its inherited parameter
list. Include or repeat the required parameters in the block where you set
`HTTP_ACCEPT_ENCODING`.

With `proxy_cache`, new plain responses can be compressed for each client as
they leave the cache. Existing encoded entries can still be served until they
expire or are purged.

Keep forwarding the header in these cases.

- Clients sign `Accept-Encoding`, as they can for S3 requests. Omitting it can
  cause signature validation to fail.
- Bandwidth to the upstream matters. Fetching the plain body can send more bytes
  over that link.
- The upstream serves precompressed files. Omitting the header can replace
  those files with on-the-fly compression.
- The upstream compresses responses this module leaves plain, such as a
  response with `Cache-Control: no-transform`.

### Dictionaries

A dictionary is a file that both sides have, so that the server can send what is new in a page and refer to the
dictionary for the rest. The next version of a script is often a few percent of the size of the old one this way.

**With `dcz`** ([RFC 9842](https://www.rfc-editor.org/rfc/rfc9842)) the browser says which dictionary it has,
and the module uses it only if that is one of yours:

```nginx
location /static/ {
    autocompress on;
    zstd_dcz_dict_file /etc/nginx/dictionaries/app-v1.js;
    zstd_dcz_dict_file /etc/nginx/dictionaries/app-v2.js;
}
```

A response is `dcz` only if all of this is true: the client takes `dcz` and weighs no other coding of the
location higher; it sends one `Available-Dictionary` header with the SHA-256 of one of these files; the
connection has TLS, or `zstd_dcz_assume_secure_transport on` says that a proxy before nginx has it; there is no
`Sec-Fetch-Site` header, or it says `same-origin` or `none`; and the request is not a subrequest. In every other
case the answer is the ordinary one. Each of these answers, also the plain one, has
`Vary: Available-Dictionary, Sec-Fetch-Site` next to `Vary: Accept-Encoding`, so a cache gives a body with a
dictionary only to a client that asks for the same one. If your cache key selects variants explicitly,
include `$http_accept_encoding`, `$http_available_dictionary` and `$http_sec_fetch_site`.

The module does not tell the browser to keep a file as a dictionary: send the `Use-As-Dictionary` header
yourself, for example with `add_header`.

**With `zstd_dict_file`** plain `zstd` bodies are compressed with a dictionary that nobody asks for. Only a
client that has that file already can read them, so it is for your own programs, not for browsers. It needs
`zstd_dict_file_unsafe on`, goes in `http`, and counts only where `zstd on` holds.

The other directives: `zstd_dict_strict_path on` refuses a file that somebody else than root and the user that
starts nginx could change, and `zstd_dcz_dict_trust_hashes on` takes a SHA-256 that you give after the file
name without reading it again. Both go in `http`, before the dictionaries. A file is read once, when nginx
reads its configuration, and a reload reads it again. A response that is under way keeps the old one. A block with
`zstd_dcz_dict_file` lines of its own does not get those of the block around it.

Rules for safety:

- **Use only your own files.** A dictionary is never fetched from a client or an upstream.
- **Put no secrets in a dictionary**: no tokens, names or other data of a visitor. Anyone who can ask for a
  `dcz` body can learn what is in the dictionary.
- **Serve dictionaries over TLS only**, to the same origin. Set `zstd_dcz_assume_secure_transport` only if
  every way to nginx has TLS up to the proxy.
- **Keep `zstd_dict_file` private.** The file goes to your own programs, not to the public.
- With a secret in the page, see [Secrets in compressed pages](#secrets-in-compressed-pages): a dictionary is
  one more text to compare with.

A dictionary takes memory once for all requests, and a response with one takes more than one without. When
`autocompress_memory` runs short it goes out without the dictionary. Prepared dictionaries for `dcz` are limited
to 64 MiB, and a file to 10 MiB.

### Variables

These work in your access log, with `gzip on` as well as with `autocompress on`:

| Variable | Value |
| --- | --- |
| `$autocompress_coding` | `zstd`, `br`, `gzip`, `deflate` or `dcz` |
| `$autocompress_level` | The level that the compressor ran at |
| `$autocompress_step` | The worker load step used for an adaptive choice |
| `$autocompress_ratio` | How many times smaller the body became, such as `3.25` |
| `$autocompress_bytes_in`, `$autocompress_bytes_out` | The size of the body before and after |
| `$autocompress_reason` | Why the body is plain, in one word |
| `$autocompress_accept` | The codings that the client accepts, always in the order `zstd,br,gzip,deflate`, also those that you do not offer. `dcz` is not in it |

A variable without a value is `-` in the log. So `$autocompress_reason` is `-` for a compressed response, and
the others are `-` for a plain one, except `$autocompress_accept`. The sizes and the ratio are there at the
end of the response. An answer to `HEAD` has no body, so it has no coding, level or sizes either. In a part
that SSI includes, all of them are those of the whole page. The reasons are these; if more than one applies,
you see one of them:

| Reason | |
| --- | --- |
| `off` | No dynamic compression mode applies |
| `status` | The status is not one that is compressed |
| `header` | It has a `Content-Encoding` already, or one of the headers under [What gets compressed](#what-gets-compressed) |
| `length` | Too short, or too long |
| `type` | The type is not in the list |
| `client` | The client does not want it, or `gzip_http_version`, `gzip_proxied` or `gzip_disable` is against it |
| `bypass` | A predicate in `autocompress_bypass` or `zstd_bypass` |
| `guard` | `gzip_breach_guard` |
| `memory` | `autocompress_memory` is used up |

```nginx
log_format compression '$status $autocompress_coding $autocompress_level '
                       '$autocompress_bytes_in $autocompress_bytes_out $autocompress_reason';
```

### Vary

The module adds `Vary: Accept-Encoding` when an eligible response can depend on the
client's accepted encodings. This applies to plain variants too. With `gzip on;` it
also applies to stock `gzip_static` and `gunzip` where they set the gzip vary flag.
When `gzip` is off, the stock filters follow their normal `gzip_vary` setting.

A locally generated 304 carries the `Vary` and `ETag` that the module would send
for the selected response, including a weak ETag for dynamic compression.
`If-Match` and `If-Range` still use the applicable strong validator. An upstream
304 passes through the compression filter as received.

### Ready-made files

```nginx
location /static/ {
    zstd_static on;
    brotli_static on;
    gzip_static on;
}
```

The syntax is `brotli_static on | off | always;` and `zstd_static on | off | always;`, the default is `off`, and they
go in `http`, `server` and `location`.

Use `on` to serve an existing `.br` or `.zst` sidecar when the client accepts its coding.
Eligible sidecars are tried by client weight. Equal weights prefer zstd, then Brotli,
then gzip. Add `gzip_static on;` only when your server was built with the optional
[nginx gzip static module](https://nginx.org/en/docs/http/ngx_http_gzip_static_module.html).
If no eligible sidecar is available, the plain file remains available to the dynamic filter.

Set `zstd_static_dict_bypass on;` to skip combined sidecar selection on a main request
that qualifies for a configured `dcz` dictionary. A usable gzip sidecar still follows
`gzip_static on` or `gzip_static always` and uses the stock gzip ETag. Otherwise
the dynamic filter can compress the plain response with the dictionary. A page that
the filter then declines, for example because of its type or length, goes out without
its sidecar. Responses that can take this path also vary on `Available-Dictionary` and
`Sec-Fetch-Site`. The directive defaults to `off` and can be set in `http`, `server` or `location`.

Use `always` only when you can serve that coding to clients that did not advertise it.
A single sidecar served to every client by `always` needs no `Vary: Accept-Encoding`.
When sidecar selection depends on the client, the response varies on `Accept-Encoding`.
The stock gzip eligibility directives `gzip_http_version`, `gzip_proxied` and
`gzip_disable` apply to `gzip_static on`. In an adaptive location with no explicit
`gzip_proxied`, gzip sidecars are eligible for requests with `Via`. Explicit
`gzip_proxied` still applies. `gzip_static always` skips those eligibility checks.

Browsers refuse a `.zst` file that needs a window over 8 MB, or a dictionary. Such a file is skipped and named
in the error log; `zstd -t --memory=8MB file.zst` checks it. A file that does not give the number of its
dictionary (`zstd --no-dictID`) is not noticed, and goes out.

These directives replace the static modules of ngx_brotli and of the zstd module. Remove their `load_module`
lines, or load this module first.

### gunzip and compressed logs

This module only compresses responses. `gunzip` and compressed access logs still use nginx's own
code, and `gzip_static` sends its ready-made `.gz` files as before.

You can move `gunzip` and the logs to zlib-ng as well, without a patch, by linking nginx itself to it.
Build zlib-ng as a static library with `-DZLIB_COMPAT=ON` and
`-DCMAKE_POSITION_INDEPENDENT_CODE=ON`, install it in a directory of its own, and configure nginx with:

```sh
./configure --with-cc-opt=-I/path/to/zlib-ng/include \
    --with-ld-opt="-L/path/to/zlib-ng/lib -Wl,--exclude-libs,libz.a -lz" ...
```

Do not leave out `--exclude-libs`, or OpenSSL and other libraries in the same process will use this
zlib-ng too. This was tested on amd64 with nginx 1.31.11, Angie 1.12.7 and zlib-ng 2.3.3.

## What gets compressed

The rules are nginx's own. A response is compressed if all of this is true, where the
[`autocompress`](#autocompress) directives take the place of the `gzip` ones if you use them:

- A dynamic filter is enabled for the location.
- The status is 200, 403 or 404, or on Angie also 207. Legacy zstd also accepts
  201 through 203, 207 through 299, and 410.
- It has no `Content-Encoding` yet.
- Its length and type meet the applicable settings. In adaptive mode the built-in
  minimum is 256 bytes for known lengths, and common text, WebAssembly and uncompressed fonts are eligible.
- The client accepts an eligible coding. Gzip and adaptive mode also apply
  `gzip_proxied`, `gzip_http_version` and `gzip_disable`.

Apart from `gzip_breach_guard` (see [Secrets in compressed pages](#secrets-in-compressed-pages)) and the
`autocompress` directives, there is one rule that nginx does not have. The module leaves a response alone if you or your upstream sent
one of these headers with it:

- `Cache-Control: no-transform`, which asks proxies not to change the body.
- `Content-Digest`, `Repr-Digest`, `Content-MD5` or the older `Digest`. They hold a checksum of the
  original body, which would be wrong for the compressed one.

nginx's own gzip does not touch such a response either while the module is loaded. The response keeps
its length, its strong `ETag` and its byte ranges, and gets no `Vary` from `gzip`, because everybody
gets the same body. Two things do not count: a header that nginx removes, for example with
`proxy_hide_header`, and a checksum that comes in a trailer after the body.

A `HEAD` request gets the same headers as a `GET`. If you also load the `zstd` or `brotli` filter
module, those go first where they are on, and this module leaves what they compress alone.

### Secrets in compressed pages

Compression can reveal a secret through response length when a page includes both the
secret and input controlled by the requester. For sensitive pages, mask tokens per
request or disable compression for the response. Set `autocompress off;`, `gzip off;`,
`brotli off;` and `zstd off;` in the location that serves the page. Disable compression at the
upstream too. If you send `proxy_set_header Accept-Encoding "";` beside `proxy_pass`,
check the upstream response for `Content-Encoding`. Repeat any required
`proxy_set_header` settings such as `Host` because those settings are inherited as a group.

`gzip_breach_guard` controls a mitigation for a subset of dynamic responses:

```nginx
location /account/ {
    gzip_breach_guard on;
}
```

The syntax is `gzip_breach_guard on | off;`, the default is `on` in adaptive mode and `off` in legacy modes, and it goes in `http`, `server`,
`location` and `if` in `location`.

With it on, a response is not compressed, also not by nginx's own gzip, if the request has a `Cookie` or
`Authorization` header and no single `Sec-Fetch-Site` header that says exactly `same-origin` or `none`.
Browsers set that header themselves, also after a redirect, and the scripts of a page cannot forge it.
Everything else is compressed as before, and `Vary: Accept-Encoding` is still sent.

The location that sends the response decides. If `try_files`, `error_page`, a rewrite or a
`location ~ \.php$` takes a request to another location, turn it on there too, or for the whole server.
In a page that uses SSI, the location of the main request decides, also for the included parts.

It is not complete protection. It does not cover:

- requests from your own site, so a script injected there (XSS) or text that a visitor stored on it
- logins by IP address or client certificate
- the `zstd` and `brotli` filter modules, which go first and compress anyway
- `gzip_static`, which sends the `.gz` file as it is
- an upstream that sends gzip itself

The cost: a visitor with any cookie who comes from another site, for example from a search result, who
uses plain HTTP, or whose browser does not send `Sec-Fetch-Site`, gets that response uncompressed. So do
API clients, scripts and apps that send a cookie or `Authorization` but no `Sec-Fetch-Site`, and such
requests between subdomains of one site.

#### With configuration alone

You can get much the same from a `map` that marks those responses with `Cache-Control: no-transform`,
which this module leaves alone. Put this in the `http` block:

```nginx
map "$http_sec_fetch_site|$http_cookie$http_authorization" $breach_cache_control {
    default                   "no-transform";
    "~^[^|]*\|$"              "";  # no cookie and no password
    "~^(same-origin|none)\|"  "";  # from your own site, or typed in by the user
}
add_header Cache-Control $breach_cache_control always;
```

It differs from the directive:

- It needs this module, because nginx's own gzip compresses such a response anyway.
- It also covers the [zstd filter module](https://github.com/myguard-labs/nginx-zstd-module), but not
  [ngx_brotli](https://github.com/google/ngx_brotli). It covers neither `gzip_static` nor an upstream that
  sends gzip itself.
- The header reaches browsers and caches, and asks them not to change the body either. A `Cache-Control`
  header that the response already has stays, as a line of its own.
- This module adds no `Vary: Accept-Encoding` to these responses.
- An empty `Cookie` header counts as none.
- A `server` or `location` with an `add_header` of its own does not inherit this one. Repeat the line there.
  What counts is the location that sends the response, also after `try_files` or a rewrite.

## Memory

While a response is being compressed, it needs memory for the compressor. A slow client can add up to
128 KiB of output buffers to that, with the default `gzip_buffers`. This is what one compressor takes, for
a page of which the length is known beforehand and for one of which it is not:

| | 4 KiB | 64 KiB | 256 KiB and up, or unknown |
| --- | --- | --- | --- |
| gzip, deflate | 340 KiB | 340 KiB | 340 KiB |
| zstd | 0.1 MiB | 0.8 MiB | 1.5 to 2 MiB |
| Brotli | 0.8 MiB | 2 MiB | 4 to 10 MiB |

For Brotli this is what the module counts, which is the most that such a page can need; many pages take
about two thirds of it. zstd and Brotli look back 512 KiB at most, whatever the length of the page.

With `autocompress on`, `autocompress_memory` is the limit for all compressors of a worker, in use or idle.
A response that does not fit any more goes out plain, with `memory` in `$autocompress_reason` and at most
one warning a minute in the error log. The default of `64m` is enough for about 30 large zstd responses at
the same moment, but only for 6 large Brotli ones. A response counts from its header until its last byte is
compressed, so slow clients count for longer. Responses of `gzip on` count too, but are never refused.
At zstd levels 15 and 19 a response of unknown length counts for 65.5 and 82 MiB, more than the default, so
it is always sent plain, with `memory` as the reason, unless `autocompress_memory` is raised.

Each worker keeps up to 16 idle compressors ready for the next responses, in at most a quarter of
`autocompress_memory`. With gzip alone that is about 5.4 MiB. A Brotli compressor cannot be used again.
After a peak it lets go of the ones it no longer needs, one for every 1024 compressed responses. A worker
without traffic keeps what it has.

If memory runs out, under a hard limit such as `ulimit -v` or `vm.overcommit_memory=2`, normally only
that request ends, with "no memory for a compressor" in the error log. Very rarely the whole worker ends,
and nginx starts a new one.

## Performance

These historical measurements compare worker CPU time per response and compressed
body size with `gzip on;` and default compression settings on both sides. The test
used generated HTML, one worker on one core of an Intel i9-14900HX, nginx 1.31.11,
zlib 1.3.2 and zlib-ng 2.3.3, over one keep-alive connection. The runs included earlier
module revisions.

| Page | Size: nginx | Size: module | CPU: nginx | CPU: module | CPU ratio |
| --- | --- | --- | --- | --- | --- |
| 4 KiB | 1,805 B | 1,751 B | 28.0 us | 25.5 us | 0.91 |
| 16 KiB | 6,405 B | 6,072 B | 118.9 us | 82.2 us | 0.69 |
| 64 KiB | 24,041 B | 22,559 B | 511.5 us | 386.5 us | 0.75 |
| 256 KiB | 93,655 B | 87,365 B | 2,100.2 us | 1,593.6 us | 0.76 |

A ratio of 0.75 means a quarter less CPU time. It is the median of paired samples, so it can differ a
little from dividing the two times. The machine was busy with other work, so we ran this nine times, mostly
with earlier versions of the module. The ratio was 0.76 to 0.91 at 4 KiB, 0.68 to 0.77 at 16 KiB, 0.75 to
0.76 at 64 KiB and 0.73 to 0.76 at 256 KiB. The sizes were the same every time.

For the 1 KiB sample, the module's default compressed body was 737 bytes.
With `gzip_comp_level 2` it was 550 bytes, and module CPU time rose from 12.4 to
16.4 microseconds. The figures depend on the response content, level, server build
and hardware. The [technical guide](docs/README.md) describes the implementation.

## License

BSD-2-Clause. See [LICENSE](LICENSE). The module contains zlib-ng, zstd and Brotli, so if you pass on the
built file, pass on their licences too: they are in [licenses](licenses). How the module works, and why it is made
this way, is in [docs](docs/README.md). To work on it, start with [CONTRIBUTING.md](CONTRIBUTING.md).
