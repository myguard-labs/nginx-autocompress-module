# nginx-filter-zlibng2-module

[![CI](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/ci.yml)
[![Lint](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/lint.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/lint.yml)
[![Build&Test](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/build-test.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/build-test.yml)
[![Security Scanners](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/security-scanners.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/security-scanners.yml)
[![Fuzzing](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/fuzzing.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/fuzzing.yml)
[![Valgrind](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/valgrind.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/valgrind.yml)
[![CodeQL](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/codeql.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/codeql.yml)
[![ASan](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/asan.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/asan.yml)
[![CI Deep](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/ci-deep.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/ci-deep.yml)
[![Bump versions](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/bump.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/bump.yml)

A small nginx dynamic module, written in Rust, that compresses HTTP responses
to gzip with [zlib-ng](https://github.com/zlib-ng/zlib-ng) 2.x.

**Status: early development.**

## Goals

- Works with an unpatched nginx and its `gzip` directives. Loading the module is
  all it takes; without it nginx's own gzip code does the work again.
- Faster than stock gzip for typical web responses. At the default level only
  small pages, up to 1 KiB, get larger. See [Performance](#performance).
- Small: no directives of its own and as little custom code as possible.

## Out of scope

Decompression (`gunzip`) and compressed access logs keep using nginx's own code.
`gzip_static` sends its ready-made `.gz` files as before, and nothing compresses them
again. Where `gzip` is on, the module still changes the `Vary` header of its responses:
see [Vary](#vary-and-gzip_ratio).

### Linking nginx to zlib-ng

`gunzip` and compressed logs can use zlib-ng too, without a patch, if nginx itself is
linked to it. Build zlib-ng as a static library with `-DZLIB_COMPAT=ON` and
`-DCMAKE_POSITION_INDEPENDENT_CODE=ON`, install it in a directory of its own, and
configure nginx with:

```sh
./configure --with-cc-opt=-I/path/to/zlib-ng/include \
    --with-ld-opt="-L/path/to/zlib-ng/lib -Wl,--exclude-libs,libz.a -lz" ...
```

Leave out `--exclude-libs`, and OpenSSL and other libraries in the same process use this
zlib-ng as well. Tested on amd64 with nginx 1.31.11, Angie 1.12.7 and zlib-ng 2.3.3.

## Comparison

nginx can also use zlib-ng without this module, with the
[patch of the zlib-ng project](https://github.com/zlib-ng/patches/tree/master/nginx). It
links nginx to zlib-ng instead of zlib and sets aside a fixed amount of memory for each
compressor. The rest of nginx's gzip code stays as it is.

| | nginx | nginx with the patch | nginx with this module |
| --- | --- | --- | --- |
| Library for gzip responses | zlib | zlib-ng | zlib-ng |
| Installation | none, gzip is built in | build zlib-ng, patch and build nginx | build and load a module |
| `gunzip` and compressed logs | zlib | zlib-ng | zlib \*\* |
| Default level, 1 | zlib's level 1 | zlib-ng's level 1: 20 to 33% larger output | zlib-ng's level 2; level 1 up to 1 KiB |
| Compressor | new for each response | new for each response | reused, if one is idle |
| Memory per compressor | about 264 KiB, less for a short response of known length | about 422 KiB | about 340 KiB |
| Idle compressors per worker | none | none | up to 16, about 5.4 MiB, fewer after a peak |
| Stream without data yet, `proxy_buffering off` | has a compressor | has a compressor | none until data comes |
| An allocation fails | the request ends | the request ends | the request ends, very rarely the worker |
| `Vary: Accept-Encoding` on what `gzip`, `gunzip` or `gzip_static` choose by client | with `gzip_vary on` | with `gzip_vary on` | always where `gzip` is on |
| `Cache-Control: no-transform` | compressed | compressed | left alone |
| `Content-Digest`, `Repr-Digest`, `Digest` | compressed, checksum wrong | compressed, checksum wrong | left alone |
| `Content-MD5` | compressed, checksum wrong | compressed, checksum wrong | left alone |
| `gzip_disable degradation`, if nginx is built with it | works | works | works |
| `gzip_buffers` | as set | as set | at least 1k each; the first can be smaller |
| `gzip_no_buffer` | damages larger responses | damages larger responses | works |
| `gzip_window` | works | works, saves no memory | works |
| `gzip_hash` | works | no effect at level 1 | no effect |
| `postpone_gzipping` | works | works | no effect |

\*\* Or zlib-ng, if nginx itself is linked to it: see
[Linking nginx to zlib-ng](#linking-nginx-to-zlib-ng).

This comes from the source code and from test requests, with nginx 1.31.11 and the patch for
nginx 1.30.0. Speed and size were measured against nginx without the patch only: see
[Performance](#performance). The larger output of the patch was measured with zlib and
zlib-ng alone, on ten text files of 512 bytes to 256 KiB.

## Build

Install Rust 1.85 or later, a C compiler, `make`, `cmake`, `curl`, `clang` with
libclang, and the PCRE2 and zlib headers. On Debian or Ubuntu, all but Rust:

```sh
apt-get install build-essential cmake curl clang libclang-dev libpcre2-dev zlib1g-dev
```

`ci/tools/install-tools.sh` installs these, a pinned Rust and what the tests need.

It also builds for [Angie](https://angie.software/), a fork of nginx.

The module needs an nginx built with `http_gzip` (the default). It reads
nginx's own headers, so build nginx first and point `NGINX_BUILD_DIR` at its
`objs` directory.

```sh
# Download, check and build the pinned test nginx in .build/.
./ci/tools/build-nginx.sh

# Build the module against that nginx. In bash; this sets NGINX_BUILD_DIR.
source ci/tools/env.sh
cargo build --locked --release
```

The result is `target/release/libngx_http_zlibng_filter_module.so`. Load it
with `load_module` in the main context of `nginx.conf`:

```nginx
load_module /path/to/libngx_http_zlibng_filter_module.so;
```

After you replace the file with a new version, restart nginx or do a binary upgrade.
A reload keeps the old code, as with every dynamic module.

The module loads only into the nginx version it was built for. Both must be
configured with `--with-compat`, as the pinned test nginx is, or with the same
arguments. nginx refuses a module that does not fit. The module needs nginx 1.26.3
or later; the build stops for an older one. arm64 is not tested.

## Configuration

The module has no directives of its own. Wherever nginx's `gzip` is on, the
module compresses instead of nginx's own gzip code, with the settings of nginx's
`gzip_*` directives. Remove the `load_module` line and nginx compresses again.

```nginx
load_module /path/to/libngx_http_zlibng_filter_module.so;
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

`ci/t/test-config.sh` runs `nginx -t` on this configuration, so it must stay valid.

### Directives that apply

The [nginx documentation][gzip] describes them all. What to know here:

- `gzip`: `off` unless you set it.
- `gzip_types`: only `text/html` unless you name more types. CSS, JavaScript and
  JSON are not compressed by default. `text/html` is always included.
- `gzip_comp_level`: 1 to 9. Level 1, nginx's default, runs as zlib-ng's level 2 for
  bodies of more than 1024 bytes: level 1 of zlib-ng gives 20 to 33% more bytes than
  level 1 of nginx on the text files tried, and the module cannot tell a default from a 1 in the
  configuration. Up to 1024 bytes it runs as zlib-ng's level 1, if the length is known
  or nginx passes on the whole body at once. That takes less time, but makes small pages
  larger; see [Performance](#performance). `gzip_comp_level 2` avoids it: all bodies
  then run as level 2. Use that for a small proxied page of unknown length to which
  `add_after_body` adds a large file, because all of it can run as level 1.
- `gzip_min_length`: 20 bytes by default. Gzip makes responses under about 200
  bytes larger, so 256 is a better value. It only works for responses whose
  length is known.
- `gzip_buffers`: number and size of the output buffers, `32 4k` by default. Their
  product limits the compressed data that nginx holds for one response while the
  client is slow. A size below 1k counts as 1k. The first buffer can be smaller: it
  fits a response that is known to be short and, if more than one buffer is allowed,
  one of unknown length that nginx passes on all at once. For other responses of
  unknown length it is then at most 8k.
- `gzip_window`: `32k` by default. A smaller one saves memory for each response that is
  being compressed: about 56 KiB with `4k` and 64 KiB with `1k` for a small page, 120 and
  140 KiB from 128 KiB on. In return larger pages take more bytes and more CPU time:
  100 KiB of HTML gets 9% larger with `4k` and 21% with `1k`, other text up to 52%.
- `gzip_no_buffer`: `off` by default. `on` passes on what is compressed each time
  the input is used up, not only when a buffer is full.
- `gzip_proxied`: `off` by default. nginx then compresses nothing for requests with
  a `Via` header, which many proxies and content delivery networks add. Behind one
  of those, use `any` or one of the finer choices.
- `gzip_http_version`: 1.1 by default, so HTTP/1.0 clients get plain responses.
- `gzip_disable`: works. Its value `degradation` exists only in an nginx built with
  `--with-http_degradation_module`. A module built against such an nginx does not
  load in one without it, not even with `--with-compat`.

[gzip]: https://nginx.org/en/docs/http/ngx_http_gzip_module.html

### Directives without effect

nginx accepts them, but the module ignores them: `gzip_hash` and `postpone_gzipping`.
`gzip_vary` makes no difference where `gzip` is on, not even `gzip_vary off`: see below.

### Vary and `$gzip_ratio`

Where the client decides whether a response is compressed, nginx sends
`Vary: Accept-Encoding`, also with a response that this client gets uncompressed.
A cache needs that to give each client a body it can read.

nginx sends this header only with `gzip_vary on`. The module acts as if it were on
wherever `gzip` is on. This also counts for `gunzip` and `gzip_static`: their responses
get `Vary` for every type, also for types outside `gzip_types`. `gzip_static on` then
also looks for the `.gz` file for a client without gzip, because such a file means that
the response depends on the client. With `gzip off`, `gzip_vary` works as in nginx.

The variable `$gzip_ratio` has the ratio that this module reached, for the access
log. It is `-` if the response was not compressed.

## Behaviour

A response is compressed only if all of these hold, as with nginx's own gzip:

- `gzip` is on for the location.
- The status is 200, 403 or 404. On Angie it can also be 207.
- The response has no `Content-Encoding` yet.
- Its length is unknown or at least `gzip_min_length`.
- Its type is in `gzip_types`.
- The client accepts gzip, and `gzip_proxied`, `gzip_http_version` and
  `gzip_disable` allow it.

Unlike nginx's own gzip, the module leaves a response alone if it has one of these
headers, from the upstream or from `add_header`:

- `Cache-Control` with the directive `no-transform`, which forbids a proxy to change
  the body.
- `Content-Digest`, `Repr-Digest`, `Content-MD5` or the older `Digest`. These hold a
  checksum of the body as it was, which would be wrong for the compressed one.

nginx's own gzip then does not compress it either. The response keeps its length,
strong `ETag` and byte ranges, and gets no `Vary` from `gzip`, because every client
gets the same body. A header that nginx removes, for example with `proxy_hide_header`,
does not count, and neither does a checksum in a trailer, after the body. Without the
module, nginx compresses all these responses.

A `HEAD` request gets the same headers as `GET`, without a body. The `zstd` and
`brotli` filter modules, when loaded, take precedence over this module.

nginx refuses to start, and names the directive, if its gzip module has changed
in a way that this module does not understand.

Under a hard address-space limit (`ulimit -v`, `vm.overcommit_memory=2`), running
out of memory normally ends only the request, with "no memory for a compressor" in the
error log. Very rarely it still ends the whole worker, which nginx then replaces.

A slow client costs about 340 KiB for the compressor while the response is being
compressed, plus up to 128 KiB of output buffers, with the default `gzip_window` and
`gzip_buffers`.
Each worker keeps up to 16 idle compressors for the next responses, about 5.4 MiB.
After a peak it frees those it no longer needs, one per 1024 compressed responses; a
worker without traffic keeps them.

Set `gzip off` for responses in which a secret, such as a session or CSRF token,
stands next to text that a visitor controls: the compressed size can then give the
secret away (BREACH). This holds for every gzip, also nginx's own.

## Performance

The target was at most 0.75 times stock gzip's CPU time from 16 KiB up. It is
not met reliably: the run below misses it at 64 and 256 KiB by up to 0.01, and only
one of the eight runs before it met it at every size.

nginx worker CPU time per response and compressed size, without and with the
module, both with `gzip on` and nginx's default settings:

| Body | Size: stock | Size: module | CPU: stock | CPU: module | CPU ratio |
| --- | --- | --- | --- | --- | --- |
| 1 KiB | 556 B | 550 B | 16.5 us | 16.5 us | 1.00 |
| 4 KiB | 1,805 B | 1,751 B | 28.0 us | 25.5 us | 0.91 |
| 16 KiB | 6,405 B | 6,072 B | 118.9 us | 82.2 us | 0.69 |
| 64 KiB | 24,041 B | 22,559 B | 511.5 us | 386.5 us | 0.75 |
| 256 KiB | 93,655 B | 87,365 B | 2,100.2 us | 1,593.6 us | 0.76 |

Conditions: `ci/t/bench.py --rounds 200`, generated HTML, one keep-alive
connection, one worker pinned to a core of an Intel i9-14900HX, nginx 1.31.11,
zlib 1.3.2, zlib-ng 2.3.3. The ratio is the median of paired samples, so it can
differ from the quotient of the two times.

Other work kept this host busy. The nine runs, most of earlier versions, gave
ratios of 0.94 to 1.00 at 1 KiB, 0.76 to 0.91 at 4 KiB, 0.68 to 0.77 at 16 KiB,
0.75 to 0.76 at 64 KiB and 0.73 to 0.76 at 256 KiB. The sizes were the same in
every run.

These runs are from before the default level used zlib-ng's level 1 for bodies of up to
1024 bytes. Both versions were measured in the same run, on the HTML test page:

| file size | worker CPU time old, new | bytes old, new |
| --- | --- | --- |
| 256 B | 14.4, 11.6 us | 204, 242 B |
| 512 B | 15.4, 12.1 us | 334, 426 B |
| 1 KiB | 16.4, 12.4 us | 550, 737 B |

Text that hardly repeats grows more: 1,000 random hex digits take 1,011 bytes instead of
546. With few response headers that still fits one network packet. `gzip_comp_level 2`
gives the old size and time.

## License

BSD-2-Clause. See [LICENSE](LICENSE).
