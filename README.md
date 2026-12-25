# nginx-autocompress-module

**Adaptive, resource-aware HTTP compression for NGINX.**

One module that compresses every response in the way that fits it best: with gzip, deflate, Brotli
or Zstandard, whichever the browser accepts and the server can afford at that moment. A quiet server
spends some extra CPU time on smaller pages, a busy one switches to something cheaper. One automatic
setting does all of that: set it and forget it. What you set yourself always wins. That is the goal.
The first part of it works today:

| | Status |
| --- | --- |
| gzip, with [zlib-ng](https://github.com/zlib-ng/zlib-ng) 2.x | works, and is what the rest of this page describes |
| Zstandard (`zstd`) | works, with [`autocompress on`](#autocompress) |
| Brotli (`br`) | works, with [`autocompress on`](#autocompress) |
| deflate, for the few clients that take no gzip | works, with [`autocompress on`](#autocompress) |
| The automatic setting, which chooses by browser, traffic, CPU load and your preferences | not implemented yet |

Without `autocompress on` this module does the work of nginx's own `gzip`, with about a
quarter less CPU time for pages of 16 KiB and up, and most of those pages also come out a little
smaller. You do not have to patch nginx or learn new directives: load one file and the `gzip`
settings you already have keep working. Take the file out again and you are back to plain nginx.
Along the way it fixes a few things that nginx's own gzip gets wrong, such as checksums that no
longer match the body and caches that are not told a response depends on the client.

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

It is a dynamic module for nginx and [Angie](https://angie.software/), written in Rust with a
little C.

**This is still early development.** Try it on a test server before you trust it with a busy
site.

It takes the place of
[nginx-filter-zlibng2-module](https://github.com/myguard-labs/nginx-filter-zlibng2-module), which it
started from and which gets no more work. Load one of the two, not both.

- [How it compares](#how-it-compares)
- [Install](#install)
- [Configure](#configure)
- [What gets compressed](#what-gets-compressed)
- [Memory](#memory)
- [Performance](#performance)

## How it compares

There are two ways to get zlib-ng into nginx: this module, or the
[patch from the zlib-ng project](https://github.com/zlib-ng/patches/tree/master/nginx). The
patch links nginx itself to zlib-ng and leaves the rest of nginx's gzip code as it is. Here
is everything that differs, including the few points where plain nginx is the better choice.

| | nginx | nginx with the patch | nginx with this module |
| --- | --- | --- | --- |
| **Getting it** | | | |
| Installation | nothing to do, gzip is built in | build zlib-ng, then patch and build nginx | build one module and load it |
| Library for gzip responses | zlib | zlib-ng | zlib-ng |
| Library for `gunzip` and compressed logs | zlib | zlib-ng | zlib, or [zlib-ng if you link nginx to it](#gunzip-and-compressed-logs) |
| **Speed and size** | | | |
| CPU time, 16 KiB and up | the baseline | not measured | about a quarter less |
| Level 1, the default, runs as | zlib's level 1 | zlib-ng's level 1 | zlib-ng's level 2, or its level 1 up to 1 KiB |
| Default output, text over 1 KiB | the baseline | 20 to 33% larger | 3 to 7% smaller |
| Default output, text of 512 bytes to 1 KiB | the baseline | about 30% larger | about 30% larger; `gzip_comp_level 2` avoids it |
| **Memory** | | | |
| Compressor | a new one for each response | a new one for each response | an idle one is used again |
| Memory per compressor | about 264 KiB, less for a short response of known length | about 422 KiB | about 340 KiB |
| Idle compressors per worker | none | none | up to 16, about 5.4 MiB; fewer after a peak |
| Stream that has no data yet, with `proxy_buffering off` | already holds a compressor | already holds a compressor | holds none until the first data |
| Out of memory | the request ends | the request ends | the request ends, very rarely the worker |
| **Correct responses** | | | |
| `Cache-Control: no-transform` | compressed anyway | compressed anyway | left alone |
| `Content-Digest`, `Repr-Digest`, `Digest`, `Content-MD5` | compressed, so the checksum is wrong | compressed, so the checksum is wrong | left alone, so the checksum stays right |
| `Vary: Accept-Encoding`, also for `gunzip` and `gzip_static` | only with `gzip_vary on` | only with `gzip_vary on` | always where `gzip` is on |
| `gzip_static on` looks for the `.gz` file for a client without gzip | only with `gzip_vary on` | only with `gzip_vary on` | always where `gzip` is on |
| **Directives** | | | |
| `gzip_no_buffer on` | damages larger responses | damages larger responses | works |
| `gzip_window` | works | works, but saves no memory | works |
| `gzip_buffers` | exactly as set | exactly as set | at least 1k each; the first can be smaller |
| `gzip_vary off` | works | works | ignored where `gzip` is on |
| `gzip_hash` | works | no effect at level 1 | ignored |
| `postpone_gzipping` | works | works | ignored |

A `gzip` directive that is not in the table does the same in all three. The comparison comes from
the source code and from tests with nginx 1.31.11 and the patch for nginx 1.30.0. The sizes come
from ten text files of 512 bytes to 256 KiB; other data can turn out differently.

## Install

You need:

- nginx 1.26.3 or later, or Angie, built with its normal gzip module. It is tested on amd64,
  not on arm64.
- Rust 1.85 or later.
- A C compiler, `make`, `cmake`, `clang` with libclang, and the PCRE2 and zlib headers. On
  Debian or Ubuntu:

  ```sh
  apt-get install build-essential cmake clang libclang-dev libpcre2-dev zlib1g-dev
  ```

A module fits only the nginx version it was built for. So take the source of the version you
run and build that first; the module reads its headers. If your nginx was built with
`--with-compat`, as `nginx -V` shows, that one option is enough here. If not, use the same
options as your nginx.

```sh
# In the nginx source directory
./configure --with-compat
make

# In the directory of this module
NGINX_BUILD_DIR=/path/to/nginx-source/objs cargo build --locked --release
```

You now have `target/release/libngx_http_autocompress_filter_module.so`. Copy it to your server and
load it at the top of `nginx.conf`:

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
```

nginx refuses to start with a module that does not fit. It also refuses, and names the
directive, if its own gzip module has changed in a way that this module does not understand.

When you replace the file with a newer one, restart nginx or do a binary upgrade. A reload is not
enough: it keeps the old code, as with every dynamic module.

### Compiler options

GCC is the default, and clang is supported too. If you set `CFLAGS`, as the build tools of distributions
do, add `-flto=auto -ffat-lto-objects` to it. Your `CFLAGS` replace the ones of this project, and without
these two options the module still works but takes up to 4% more CPU time. Cargo does not compile zlib-ng
again when only `CC` or `CFLAGS` change. So run `cargo clean` after you change one of them, and before you
build in a `target` directory from before this project set `CFLAGS` itself.

You can also let clang optimise the C and the Rust code together:

```sh
CC=clang CFLAGS=-flto RUSTFLAGS=-Clinker-plugin-lto NGINX_BUILD_DIR=/path/to/nginx-source/objs \
    cargo build --locked --release --target x86_64-unknown-linux-gnu
```

The module is then in `target/x86_64-unknown-linux-gnu/release/`. This needs amd64, Rust 1.94 or later
from rustup, and a clang that is not newer than the LLVM of your Rust: `clang --version` and `rustc -vV`
show both. Rust 1.94 has LLVM 21, Rust 1.99 has LLVM 23. Older clangs work; 18, 21 and 23 are tested. If
something does not fit, the build stops with an error.

Compared with the GCC build, the CPU time per response changes like this:

| `gzip_comp_level` | 1 KiB | 4 KiB | 16 KiB | 64 KiB | 256 KiB |
| --- | --- | --- | --- | --- | --- |
| 1 | under 1% | under 1% | 5 to 7% less | 5% less | 5 to 6% less |
| 4 | 1% more | under 1% | 2 to 3% less | under 1% | under 1% |
| 6 | 9% more | 14 to 15% more | 2% more | 1% less | 1% less |
| 9 | under 1% | 4 to 5% less | 3% less | 2 to 3% less | 2% less |

So stay with GCC if you use level 6 and send many small responses. These are averages over 32 random
orders of the functions, with clang 21 and 23. A single build can be up to 20% off, most of all at 16 KiB
with level 1 and at 4 KiB with level 9, because it matters where the code lands in memory. We measured on
one Intel processor (i9-14900HX), so measure your own case.

`CC=clang` alone gives a module without this. If that fails at the link step, as with clang 14, set
`CFLAGS=` to nothing.

## Configure

Nothing new is needed. Wherever `gzip` is on, this module does the compressing and follows nginx's
own `gzip_*` directives. It also has directives of its own, all off by default, which nginx does not
know without the module: [`autocompress`](#autocompress) and those that go with it, and
`gzip_breach_guard`, described under [Secrets in compressed pages](#secrets-in-compressed-pages). And it has two that you may know
from other modules, for [ready-made files](#ready-made-files).
This is a good start:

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

The [nginx documentation][gzip] explains most of these directives. A few are worth a closer look:

- `gzip_types` is only `text/html` unless you name more types. This is the one people miss: CSS,
  JavaScript and JSON are not compressed by default.
- `gzip_proxied` is `off` by default. nginx then compresses nothing for requests with a `Via`
  header, which many proxies and content delivery networks add. If you are behind one, use `any`
  or one of the finer choices.
- `gzip_min_length` is 20 bytes by default. Below about 200 bytes gzip makes a response larger, so
  256 is a better value. It only works when the length is known beforehand.
- `gzip_comp_level` goes from 1 to 9, and 1 is the default. zlib-ng's own level 1 is fast but gives
  20 to 33% more bytes than nginx's, so for more than 1024 bytes the module uses level 2 instead. It
  cannot tell a default from a 1 that you wrote yourself. Smaller responses do run at level 1, if
  the length is known or the whole body arrives at once: quicker, but larger. Set
  `gzip_comp_level 2` to get level 2 for everything. Do that too if `add_after_body` adds a large
  file to a small proxied page of unknown length, because all of it can then run at level 1.
- `gzip_window` is `32k` by default. A smaller window saves memory for each response that is being
  compressed: from 128 KiB on, about 120 KiB with `4k` and 140 KiB with `1k`; for a small page, 56
  and 64 KiB. Larger pages then take more CPU time and more bytes. 100 KiB of HTML grows by 9% with
  `4k` and by 21% with `1k`, other text by up to 52%.
- `gzip_buffers` is `32 4k` by default. Number times size is the most compressed data that nginx
  holds for one slow client. A size below 1k counts as 1k. The first buffer is smaller if the
  response is known to be short. If you allow more than one buffer, that also goes for a response of
  unknown length that arrives all at once; for others of unknown length the first is at most 8k.
- `gzip_no_buffer on` sends compressed data on each time the input is used up, instead of waiting
  for a full buffer.
- `gzip_http_version` is 1.1 by default, so HTTP/1.0 clients get plain responses.
- `gzip_disable degradation` exists only in an nginx built with `--with-http_degradation_module`. A
  module built for such an nginx does not load in one without it, not even with `--with-compat`.

The variable `$gzip_ratio` shows in your access log how well a response was compressed. It is `-` if
the module did not compress it with gzip. There are [more variables](#variables).

[gzip]: https://nginx.org/en/docs/http/ngx_http_gzip_module.html

### autocompress

With `autocompress on` the module follows its own directives. nginx's `gzip_*` directives are then the
defaults, and `gzip on` is not needed. It pays off in five cases:

- You want Zstandard or Brotli for the browsers that take them, which is nearly all of them.
- You want settings that nginx does not have: a longest length, or conditions of your own.
- You want the client's `Accept-Encoding` header to be followed to the letter, weights included.
- You want level 1 to be zlib-ng's real level 1.
- You have clients that take `deflate` and no `gzip`.

```nginx
http {
    autocompress on;
    autocompress_types text/css text/javascript application/javascript application/json image/svg+xml;
    autocompress_min_length 256;
    autocompress_gzip_level 4;
    autocompress_bypass $arg_nocompress;
    gzip_proxied any;
}
```

| Directive | Default | Meaning |
| --- | --- | --- |
| `autocompress on \| off` | `off` | `off` leaves the location to `gzip on` or `gzip off`, as if the directive were not there |
| `autocompress_codings coding ...` | `zstd br gzip deflate` | The codings on offer, the preferred one first |
| `autocompress_types type ...` | those of `gzip_types` | The types to compress, next to `text/html`; `*` is every type |
| `autocompress_min_length length` | that of `gzip_min_length` | Shorter responses stay plain, if the length is known beforehand |
| `autocompress_max_length length` | `0`, no limit | Longer responses stay plain, if the length is known beforehand |
| `autocompress_gzip_level level` | that of `gzip_comp_level` | 1 to 9, for bodies of every size, with gzip and with deflate |
| `autocompress_bypass string ...` | none | The response stays plain if one of the strings is not empty and not `0` |
| `autocompress_memory size` | `64m` | The most [memory](#memory) for the compressors of one worker, at least `1m` |

`autocompress_memory` goes in `http`. The others go in `http`, `server` and `location`, and `autocompress` also in `if` in `location`. A block
takes over what it does not set itself from the block around it. nginx does not start with a coding that
the module does not have, or with a wrong level.

What else counts with `autocompress on`:

- `gzip_http_version`, `gzip_proxied`, `gzip_disable`, `gzip_buffers`, `gzip_no_buffer`, `gzip_window` and
  `gzip_breach_guard` work as with `gzip on`. So does the default of `gzip_proxied`: nothing is compressed
  for a request with a `Via` header, unless you say otherwise.
- nginx's own gzip does nothing there, also with `gzip on`.
- `Vary: Accept-Encoding` is sent with every response that some client could get compressed, also with
  those that `autocompress_bypass` keeps plain.

The coding with the highest weight in the client's `Accept-Encoding` header wins. If several share that
weight, as with every browser, it is the first of them in `autocompress_codings`. Between gzip and deflate
it is gzip, unless the client gives deflate more weight or takes no gzip, whatever the order in
`autocompress_codings`. The two compress equally well, but old clients did not agree on what deflate is.
This module sends what the standard says: the zlib format of
[RFC 1950](https://www.rfc-editor.org/rfc/rfc1950). So `autocompress_codings deflate` without `gzip` leaves
the pages plain for every browser, because browsers take both.

The header is read as [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110#section-12.5.3)
says. That differs from `gzip on`, which uses nginx's own rule, in cases that browsers do not send:

| `Accept-Encoding` | `gzip on` | `autocompress on` |
| --- | --- | --- |
| `x-gzip`, or gzip only in a second header line | plain | gzip |
| `*` | plain | the first of `autocompress_codings`, but gzip before deflate |
| `deflate`, or `gzip;q=0.5, deflate` | plain, or gzip | deflate |
| `gzip;q=0.5, identity`: the plain body is preferred | gzip | plain |
| Not a valid list, such as `br gzip` | gzip | plain |

### Variables

These work in your access log, with `gzip on` as well as with `autocompress on`:

| Variable | Value |
| --- | --- |
| `$autocompress_coding` | `zstd`, `br`, `gzip` or `deflate` |
| `$autocompress_level` | The level that the compressor ran at |
| `$autocompress_ratio` | How many times smaller the body became, such as `3.25` |
| `$autocompress_bytes_in`, `$autocompress_bytes_out` | The size of the body before and after |
| `$autocompress_reason` | Why the body is plain, in one word |
| `$autocompress_accept` | The codings that the client accepts, always in the order `zstd,br,gzip,deflate`, also those that you do not offer |

A variable without a value is `-` in the log. So `$autocompress_reason` is `-` for a compressed response, and
the others are `-` for a plain one, except `$autocompress_accept`. The sizes and the ratio are there at the
end of the response. An answer to `HEAD` has no body, so it has no coding, level or sizes either. In a part
that SSI includes, all of them are those of the whole page. The reasons are these; if more than one applies,
you see one of them:

| Reason | |
| --- | --- |
| `off` | Neither `gzip` nor `autocompress` is on |
| `status` | The status is not one that is compressed |
| `header` | It has a `Content-Encoding` already, or one of the headers under [What gets compressed](#what-gets-compressed) |
| `length` | Too short, or too long |
| `type` | The type is not in the list |
| `client` | The client does not want it, or `gzip_http_version`, `gzip_proxied` or `gzip_disable` is against it |
| `bypass` | `autocompress_bypass` |
| `guard` | `gzip_breach_guard` |
| `memory` | `autocompress_memory` is used up |

```nginx
log_format compression '$status $autocompress_coding $autocompress_level '
                       '$autocompress_bytes_in $autocompress_bytes_out $autocompress_reason';
```

### Vary

The same page can go out compressed to one visitor and plain to the next. A cache between you and
them has to know that, or it may hand out a body that the browser cannot read. That is what
`Vary: Accept-Encoding` is for. nginx sends it only if you remember `gzip_vary on`; this module sends
it wherever `gzip` or `autocompress` is on, also with the plain version.

This reaches `gunzip` and `gzip_static` too. Their responses get the header for every type, also for
types outside `gzip_types`. And `gzip_static on` looks for the `.gz` file even when the client does not
want gzip, because if that file exists, the response depends on the client. Where `gzip` is off,
`gzip_vary` works as it always did.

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

With `on`, a request for `file` is answered with `file.br` or `file.zst` if that file exists and the client
accepts it. The weights in `Accept-Encoding` decide; at equal weight the order is zstd, Brotli, gzip. `.gz`
files take part where nginx's `gzip_static` is on, which needs an nginx that was built with it. If a file is
missing the next one counts, and in the end the plain file. `always` sends the file to every client that does not
get another one it accepts, even one that the client does not take; of two such files the client gets the one
that it weighs higher.

`Vary: Accept-Encoding` is sent when the answer depends on the client; `gzip_vary` is not needed.
`gzip_http_version`, `gzip_proxied` and `gzip_disable` count only for `.gz` files.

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

- `gzip` or `autocompress` is on for the location.
- The status is 200, 403 or 404, or on Angie also 207.
- It has no `Content-Encoding` yet.
- Its length is unknown, or at least `gzip_min_length`.
- Its type is in `gzip_types`.
- The client accepts gzip, or with `autocompress on` one of `autocompress_codings`, and `gzip_proxied`, `gzip_http_version` and
  `gzip_disable` allow it.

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

A page that shows a secret, such as a session or CSRF token, next to text that a visitor controls can
give the secret away through the size of the compressed page. This attack is called BREACH, and it works
against every gzip, not only this one. The real repair is a token that is masked anew for each request.
Turning compression off for such pages works too. That takes both `gzip off;` and `autocompress off;`:
neither turns the other one off, also not if that was turned on in a block around the location. An
upstream can compress such a page as well, so turn that off there. If you cannot, put
`proxy_set_header Accept-Encoding "";` next to the `proxy_pass`, and look whether the answers are plain now:
most servers send plain pages then, but they do not have to. nginx takes over no `proxy_set_header` from
outside a block that has one, so repeat the others there, such as `Host`.

If you want to keep compression for them, `gzip_breach_guard` narrows the attack:

```nginx
location /account/ {
    gzip_breach_guard on;
}
```

The syntax is `gzip_breach_guard on | off;`, the default is `off`, and it goes in `http`, `server`,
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

This is the CPU time of the nginx worker for one response, and the size of that response. Both sides
use `gzip on` and nginx's default settings.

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

Pages of up to 1 KiB are a trade-off. By default they take less time but get larger. With
`gzip_comp_level 2` a page of 1 KiB takes about as much CPU time as with plain nginx, and is about the
same size:

| Page | CPU: default | CPU: `gzip_comp_level 2` | Size: default | Size: `gzip_comp_level 2` |
| --- | --- | --- | --- | --- |
| 256 B | 11.6 us | 14.4 us | 242 B | 204 B |
| 512 B | 12.1 us | 15.4 us | 426 B | 334 B |
| 1 KiB | 12.4 us | 16.4 us | 737 B | 550 B |

Text that hardly repeats grows more: 1,000 random hex digits become 1,011 bytes instead of 546. With few
response headers that still fits in one network packet.

With `autocompress on` the same pages come out like this. gzip is there for comparison, and all three run
at the level that they have without further settings: 2 for gzip, 3 for zstd and 4 for Brotli.

| Page | Size: gzip | Size: zstd | Size: Brotli | CPU: gzip | CPU: zstd | CPU: Brotli |
| --- | --- | --- | --- | --- | --- | --- |
| 4 KiB | 1,751 B | 1,749 B | 1,699 B | 26 us | 22 us | 70 us |
| 16 KiB | 6,072 B | 5,952 B | 5,823 B | 80 us | 57 us | 225 us |
| 64 KiB | 22,559 B | 21,075 B | 20,882 B | 395 us | 229 us | 968 us |
| 256 KiB | 87,365 B | 78,964 B | 78,297 B | 1,583 us | 996 us | 3,136 us |

So zstd is smaller than gzip here and takes less time. Brotli saves another 1 to 3%, for three to four
times the CPU time of zstd. These are the lowest of seven samples, because the machine was busy.

A large body does not hold up the other connections of its worker. After about a millisecond of work the
module lets them go first, and then goes on. With pages of 16 MiB under way, a small request over another
connection waited 10 ms at most with zstd and with gzip, and 9 ms with Brotli. It was 148 ms with gzip
before the module did this. A single step cannot be cut short, so very high levels take longer.

All of this was measured with generated HTML, with one worker on one core of an Intel i9-14900HX, using
nginx 1.31.11, zlib 1.3.2 and zlib-ng 2.3.3; the sizes and CPU times over one keep-alive connection. Your
pages and your hardware will give other numbers.

## License

BSD-2-Clause. See [LICENSE](LICENSE). The module contains zlib-ng, zstd and Brotli, so if you pass on the
built file, pass on their licences too: they are in [licenses](licenses). How the module works, and why it is made
this way, is in [docs](docs/README.md). To work on it, start with [CONTRIBUTING.md](CONTRIBUTING.md).
