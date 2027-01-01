# nginx-autocompress-module

[![CI status](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci.yml)
[![CI Deep](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci-deep.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/ci-deep.yml)
[![AddressSanitizer](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/asan.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/asan.yml)
[![Valgrind](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/valgrind.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/valgrind.yml)
[![CodeQL](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/codeql.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/codeql.yml)
[![Security scanners](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/security-scanners.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/security-scanners.yml)
[![Build and test](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/build-test.yml)
[![Lint](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/lint.yml)
[![Fuzzing](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/fuzzing.yml)
[![Compression benchmark](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/compare.yml/badge.svg)](https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows/compare.yml)

Every web server has the same small argument with itself, thousands of times
an hour. Squeeze this page hard and save bandwidth, or squeeze it lightly and
save CPU time? Most servers settle it once, in a config file, in 2014, and
never speak of it again.

Autocompress is a module for nginx and Angie that asks the question again for
every response. It looks at what the browser accepts, how big the page is and
how busy the worker is. Then it picks Brotli, Zstandard, gzip or deflate, and
a level to go with it. A quiet worker takes its time. A busy one packs faster
and gets back to work.

Two terms before we start:

- **Dynamic compression** happens while the page is being sent, even if nobody
  knows yet how long the page will be. This is what Autocompress mostly does.
- **Static compression** hands out a file somebody squeezed earlier, such as
  `app.js.br`. No encoder runs at request time. The module can
  [do that too](docs/README.md#ready-made-files).

## Quick start

### Before you load it

You need nginx 1.26.3 or newer, or Angie, with its gzip module compiled in.
The module must be built for the server that loads it.
[Build and platform limits](docs/README.md#build-and-platform-limits) has the
details, and [Contributing](CONTRIBUTING.md) has the build commands.

### Roll out on one vhost

Load the module once, at the top level of the server configuration. Use the
path where you installed it.

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
```

Then pick one virtual host, preferably not the one that pays the rent, and put
this line in its `server` block. The other hosts keep their own policies.

```nginx
# Canary vhost
autocompress on;
```

Check with `nginx -t`, reload, and look at the `Content-Encoding` header of a
page. In that server, Autocompress now takes over dynamic compression from
nginx's gzip and from the Brotli and Zstandard filters it recognises.

To roll back, remove the line and restore the previous settings. Writing
`autocompress off;` is something else: it hands control back to the older
`gzip`, `brotli` and `zstd` switches, which can still compress.

## How the worker chooses

1. **May this response be compressed at all?** The filter checks status, media
   type, length and your bypass rules, including the
   [BREACH guard](#secrets-in-compressed-pages). A body known to be shorter
   than 256 bytes is skipped by default. A response that already has a
   `Content-Encoding`, says `Cache-Control: no-transform` or carries a
   supported digest header is left alone. The exception is a Brotli or
   Zstandard body that
   [`autocompress_decompress on;`](#an-upstream-that-sends-brotli-or-zstandard-to-everyone)
   has unpacked first, which it never does with `no-transform` or a digest header.
2. **What does the client prefer?** With
   `Accept-Encoding: gzip;q=1, zstd;q=0.5`, gzip wins when both are eligible.
   A higher weight for `identity` means a plain body. HTTP `deflate` is chosen
   only when the client weights it above gzip.
3. **Which of the favourites is the best deal right now?** The worker looks up
   the response size and its current load step, from 0 (quiet) to 5 (help), in
   a table of estimated sizes and CPU costs. It measures its own CPU use and,
   where the kernel tells it, the time spent waiting for a CPU. It backs off
   under pressure and recovers one step at a time.
4. **Send it.** One encoder handles the body, chunk by chunk. If the load
   changes halfway, that affects the next response and not this one. Every
   response that reaches negotiation gets `Vary: Accept-Encoding`, even when it
   leaves uncompressed, so caches know the answer depended on the question.

These are the default choices for a client that likes all four encodings
equally, with memory to spare:

| Response size | Quiet (step 0) | Busy (step 3) | Swamped (step 5) |
| --- | --- | --- | --- |
| 1,000 bytes | Brotli 5 | Zstandard 1 | Zstandard -1 |
| 64,000 bytes | Zstandard 6 | Zstandard 4 | Zstandard 1 |

Yes, minus one. Zstandard has negative levels, for when "fast" was not fast
enough.

A client that only speaks gzip benefits too. For the 64,000-byte response it
gets levels 6, 2 and 1 at those same steps.
[How the model works](docs/README.md#the-automatic-choice)

## Site policy

Happy with the canary? This turns adaptive compression on for every server.
Merge the lines into your existing `http` block and keep just one
`gzip_proxied` there. The value `any` also allows compression for requests
that came through a proxy and carry a `Via` header. The bypass is optional: it
lets a request such as `/report?nocompress=1` skip adaptive compression, which
is handy when you are debugging at an hour you would rather not discuss.

```nginx
http {
    autocompress on;
    autocompress_bypass $arg_nocompress;
    gzip_proxied any;
}
```

- `autocompress_prefer balanced;` is the default. Use `smaller` to favour
  bandwidth or `faster` to favour CPU time.
- `autocompress_codings all;` allows every available encoding, and is also the
  default. `autocompress_codings zstd gzip -dcz;` allows only plain Zstandard
  and gzip. A child location inherits the list unless it sets its own. `all`
  includes `dcz` and `dcb` for clients with a matching [dictionary](#dictionaries).
  A list of your own offers `dcb` only if it names it, and `all -br` and
  `all -dcz` leave `dcb` out too.
- `autocompress_memory` sets the budget of each worker, in `http`, for encoders
  and for the decoders of `autocompress_decompress`. The default is 64 MiB. When
  an encoder does not fit, the worker picks a lighter one or sends the page
  plain. Other memory the worker uses is not counted.
- `brotli_comp_level 10` and `11`, which adaptive mode never uses, need much more
  memory than the other levels. With the default 512 KiB window and nothing else
  using the 64 MiB budget, only bodies up to 32,510 bytes get level 10 and up to
  16,384 bytes level 11; longer ones, and those of unknown length, get a lower
  level. A different configured window can change these limits. A crafted body
  can keep a worker busy, during which it serves nothing else. At level 10 that
  was about 0.8 s for 32,511 bytes, one more than the default budget and window
  let through, and far longer for the larger bodies that a higher
  `autocompress_memory` lets reach these levels.
  Use them only for content that you trust. See
  [Brotli levels 10 and 11](docs/README.md#brotli-levels-10-and-11).
- `autocompress_cpu_budget 10%;` in `http` or `server` limits the CPU time that
  the compressors of one server may use in each worker. It is off by default,
  and soft: as the budget fills up, new responses get cheaper encodings and
  then none at all. See
  [the details](docs/README.md#a-cpu-budget-for-each-server).
- `autocompress_upstream_hint on;` in a location lets its upstream send
  `X-Autocompress-Hint: low-latency` (cheapest level, flushed at once) or
  `bypass` (plain response). The client never sees the header. Use it only for
  an upstream you trust. To forbid compression altogether, the upstream should
  still send `Cache-Control: no-transform`. See
  [the details and the cache rules](docs/README.md#hints-from-a-trusted-upstream).

A `gzip off;` in a child block turns off inherited adaptive compression for
*every* encoding, not just gzip. Historical reasons; there are always
historical reasons. `brotli off;` removes only `br` and `dcb`, and `zstd off;`
only `zstd` and `dcz`. An explicit `autocompress on;` in the same block wins
over all three.
[Configuration reference](docs/README.md#configuration)

## BREACH and sensitive routes

### Secrets in compressed pages

Compression works by spotting repetition. That is also how it can give a
secret away.

Picture an account page that shows your search term and, further down, a form
with a secret CSRF token. An attacker makes your browser search for guesses
and watches the size of the encrypted answers. When a guess matches part of
the token, there is more repetition, so the page gets a little smaller. HTTPS
hides what was said but not how much was said. Repeat often enough and the
token leaks. This attack is called [BREACH](https://www.breachattack.com/).

**Keep pages that mix secrets and reflected input uncompressed.** That is the
real fix.

The `autocompress_breach_guard` directive is a precaution on top. It reads the
headers of the main request and asks whether another website could have
triggered it:

- No `Cookie` and no `Authorization`: normal compression.
- Either one present: compression only if there is exactly one
  `Sec-Fetch-Site` header, and it says `same-origin` or `none`. If the header
  is missing, repeated or says anything else, the page goes out plain.

The guard covers every dynamic encoding this module handles, and keeps nginx's
built-in gzip away from a response it has blocked. It is on by default in
adaptive mode and off by default in the older modes. It cannot see whether the
page contains a secret. To use it with plain gzip, switch it on yourself:

```nginx
location /account/ {
    autocompress_breach_guard on;
}
```

For a route that must always stay plain, set `autocompress off;` and
`gzip off;` in the location that serves it, plus `brotli off;` and `zstd off;`
where you have them. Then check the other places that compress: precompressed
files, other filters, the application behind nginx and any CDN in front of it.
Clear compressed copies that are already cached.

Proxies further along can compress as well. This `http` example adds
`no-transform`, which tells them not to, for requests with credentials unless
the browser reports `same-origin` or `none`. A location with its own
`add_header` lines may need the rule repeated.

```nginx
map "$http_sec_fetch_site|$http_cookie$http_authorization" $breach_policy {
    default                   "no-transform";
    "~^[^|]*\|$"              "";
    "~^(same-origin|none)\|"  "";
}
add_header Cache-Control $breach_policy always;
```

[Guard behaviour and logging](docs/README.md#logs-and-the-breach-guard)

## Working with Cache Turbo

[nginx-cache-turbo-module](https://github.com/myguard-labs/nginx-cache-turbo-module)
is a page cache that lives inside nginx. The two modules find each other when
both are loaded, and they split the work: Cache Turbo remembers pages,
Autocompress packs them.

### One cached page, every encoding

Cache Turbo stores the plain page. Autocompress then compresses it for each
client, on the first visit and on every cache hit. One stored copy serves the
browser that wants Brotli and the script that has never heard of it.

For that to work:

- set `autocompress on;` for the cached locations;
- keep `Accept-Encoding` out of the cache key;
- ask the application for a plain page with
  `proxy_set_header Accept-Encoding "";`. Cache Turbo does not store a
  response that arrives compressed.

### Presets that help against BREACH

In adaptive mode, Autocompress asks Cache Turbo about each response before it
compresses. Cache Turbo says no when a request bypassed the cache, when the
response was not fit to store for everyone, or when the request carried
`Authorization`. It also says no for a stored page with no record that it may
be compressed. A no means a plain page. Locations where Cache Turbo is not
configured follow the normal rules.

So a backend preset, which teaches the cache about one application, is also a
compression rule. Set `cache_turbo_backend wordpress;` or
`cache_turbo_backend woocommerce;` in the cached location, and these skip both
the cache and dynamic compression:

| Backend preset | Skips, among others |
| --- | --- |
| `wordpress` | `/wp-admin/`, `/wp-login.php`, previews, logged-in visitors |
| `woocommerce` | all of the above, plus cart, checkout, `/my-account` and shop sessions |

The guard and the presets answer different questions. The guard asks where a
request came from, so on its own it lets a logged-in page be compressed when
the browser says `same-origin` or `none`. A sibling subdomain does not count.
The preset asks whose page it is, and keeps that one plain too. Use both.

A preset only knows its own application. Name your own session cookies with
`cache_turbo_bypass` and `cache_turbo_no_store`. For a whole route,
`cache_turbo off;` also makes adaptive mode send it plain. Neither one stops
precompressed files or an application that compresses by itself.

There is a
[complete WordPress, WooCommerce and API example](https://github.com/myguard-labs/nginx-cache-turbo-module/blob/main/docs/autocompress.md)
on the Cache Turbo side, and the
[integration rules](docs/README.md#cache-turbo) are in our operator guide.

## Proxies and caches

### Who does the compressing?

Let one layer do it, so that the client's wishes and the BREACH guard count in
the place where the page is packed.

#### An upstream that compresses by itself

If the application behind nginx has already compressed a page, Autocompress
passes it through untouched and none of the clever choices above happen, unless
`autocompress_decompress` unpacks it. Set the application to send plain pages.
This location also keeps nginx from passing `Accept-Encoding` on to it:

```nginx
location / {
    proxy_set_header Host $host;
    proxy_set_header Accept-Encoding "";
    proxy_pass http://127.0.0.1:8080;
}
```

Some applications compress even when nobody asked, so check. Also note that a
single `proxy_set_header` in a location replaces *all* the inherited ones.
Repeat the ones you need, including any that sign requests.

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
damaged or cut off, to need a window over 8 MiB, or to be a bomb (over 64 MiB
plus 1032 times its packed size), the error log says so and the response
ends without being completed: nginx closes the connection, or in HTTP/2 resets
only that stream. An HTTP/1.0 client cannot tell that from the end of the body.

### Dictionaries

With a dictionary, the encoder can refer to content the client already has.
Version 2 of a script can then be sent as roughly "version 1, except for this".
It comes as `dcz` (Zstandard) or `dcb` (Brotli), both from RFC 9842, and needs a
matching dictionary and a secure connection. One `zstd_dcz_dict_file` serves
both, and the `zstd_dcz_*` safety rules hold for both.

If a cache in front of this server stores the compressed responses, its key
must include `Accept-Encoding`, `Available-Dictionary` and `Sec-Fetch-Site`,
and must keep secure and insecure copies apart. Cache Turbo stores plain pages
and needs none of this.

nginx only sees TLS on its own connection. Behind a proxy that handles TLS,
set `zstd_dcz_assume_secure_transport on;`, but only on a listener where that
trusted proxy guarantees that every client used HTTPS.
[Dictionary configuration](docs/README.md#dictionaries)

To introduce, retire and roll back dictionary versions behind a cache, use the
[recipes for JSON and for versioned JavaScript and CSS](docs/README.md#rolling-out-dictionary-versions).

## Plain gzip with zlib-ng

No interest in adaptive anything? Load the module, leave your `gzip` settings
as they are, and it replaces the engine under them. Both gzip and deflate use
[zlib-ng](https://github.com/zlib-ng/zlib-ng), a modernised fork of zlib,
the library that has been squeezing the internet since 1995. The module brings
its own copy. nginx keeps its zlib for other work, and there is nothing to patch
or replace system-wide.

Browsers notice nothing. They get standard gzip, or standard deflate in its
zlib wrapper.

With only `gzip on;`, nginx's familiar gzip settings stay in charge. This is a
complete configuration. Debian's `nginx.conf` already has `gzip on;`, so when
you copy lines from here, keep that one only once.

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

One quirk: nginx does not tell the module whether you wrote
`gzip_comp_level 1;` or nothing at all. In both cases it uses level 1 for a
body known to be at most 1 KiB, and level 2 otherwise. Adaptive mode ignores
fixed levels and picks gzip levels 1 to 6 itself.

This module succeeds the gzip-only
[nginx-filter-zlibng2-module](https://github.com/myguard-labs/nginx-filter-zlibng2-module).
Load one or the other, never both. If you come from there, rename
`gzip_breach_guard` to `autocompress_breach_guard`; the old name is gone, and
nginx will refuse to start with it.

## Performance

Do not take my word for it. Log what the module did, define this format in
`http`, and select it with `access_log`:

```nginx
log_format compression
    '$status $autocompress_coding $autocompress_level $autocompress_step '
    '$autocompress_bytes_in $autocompress_bytes_out $autocompress_reason';
```

The two byte counters show what went in and what came out. When a page went
out plain, `$autocompress_reason` can say why: the client preferred it
(`client`), your bypass matched (`bypass`), the upstream asked for it
(`upstream-hint`), the BREACH guard stepped in (`guard`), the server had spent
its CPU budget (`cpu-budget`) or the memory budget was full (`memory`). A
nearly full memory budget can also show up as step 5 on a worker that is
otherwise half asleep. `$autocompress_cpu_budget` is `cheaper` when the CPU
budget asked for a cheaper choice than the load did, and `plain` when it left
the page unencoded.

[What the measurements show](docs/README.md#what-the-measurements-show) has
the numbers and their limits, and there is a
[dashboard](docs/README.md#dashboard).

The compression benchmark measures output sizes, speed and CPU cost each month
on GitHub's runners. Only the sizes are exact there.

## Project links

- [Operator guide](docs/README.md), for everything this page skipped
- [Contributing](CONTRIBUTING.md)
- [Changelog](CHANGES)
- [BSD 2-Clause licence](LICENSE)

If you redistribute the module, include the
[licence notices for zlib-ng, Zstandard and Brotli](licenses/).
