# Adaptive compression for nginx

**A technical paper on nginx-autocompress-module: what it does, how it works, why it is made this way, and how we
know that it does what it says.**

Every web server compresses its pages, and nearly every one does it with a setting that somebody chose once: one
format, one level, for every visitor, at every hour. This module replaces that setting. It speaks gzip, deflate, Brotli
and Zstandard, picks for each response what the browser prefers, and stays within limits that keep the server
healthy. The goal is one line of configuration that never has to be looked at again.

| At a glance | |
| --- | --- |
| Page of 64 KiB, against nginx's own gzip | 6% smaller with gzip, 12% with zstd, 13% with Brotli |
| CPU time for that page | a quarter less with gzip, about half with zstd, about twice with Brotli |
| To install | one file to load; nginx is not patched, and existing `gzip` settings keep working |
| Longest wait of others behind a body of 16 MiB | 10 ms, was 148 ms |
| Memory of all compressors | one limit per worker |
| Runs in | nginx 1.26.3 and later, and Angie |
| Written in | Rust, with a little C |
| Not finished | choosing the level by itself, see [What works today](#what-works-today) |

The numbers are explained under [What it brings](#what-it-brings).

**How to read this.** The four parts can be read apart:

| Part | For whom | Answers |
| --- | --- | --- |
| [1. The case](#1-the-case) | anybody who runs a web server | Why this exists, and what it brings |
| [2. How it works](#2-how-it-works) | developers, and curious administrators | The way of a response, and the reason for each choice |
| [3. How we know](#3-how-we-know) | who has to trust it | Tests, CI and releases |
| [4. Reference](#4-reference) | who changes it, people and coding agents alike | Rules that must hold, where to change what, file by file |

Other documents have what is left out here: the [README](../README.md) how to install and configure it,
[CONTRIBUTING](../CONTRIBUTING.md) the commands to build, test and release it.

## 1. The case

### The problem

Compression is a trade: CPU time of the server against bytes on the line. The best deal is different for each response.

- **It depends on the browser.** Nearly all of them take Brotli and most take Zstandard, which beat gzip. nginx
  itself only has gzip, and the modules that add the others each have settings of their own.
- **It depends on the page.** For 1 KiB the format hardly matters. For 256 KiB it is the difference between 1 and 3
  milliseconds of CPU time.
- **It depends on the moment.** On a quiet night a server can spend more on smaller pages. At the
  peak the same setting makes everybody wait.

A fixed level cannot follow any of that. In practice it is left at the default, or at a number from an old article.

And there is more to go wrong than speed. A cache that is not told that a page has two forms hands the wrong
one to a visitor. A checksum of the plain page is false for the compressed one. A large file that is being compressed
makes all other visitors of that worker wait. A lack of memory can end the worker.

### The answer

```mermaid
flowchart LR
    page["Page from a file<br/>or an application"] --> q1{"May it be<br/>compressed?"}
    q1 -- no --> plain["Plain page"]
    q1 -- yes --> q2{"What does the<br/>browser prefer?"}
    q2 -- nothing --> plain
    q2 -- "zstd, br, gzip<br/>or deflate" --> q3{"Room within the<br/>memory limit?"}
    q3 -- no --> plain
    q3 -- yes --> comp["Compress in slices<br/>of a millisecond"]
    comp --> out["Smaller page"]
```

One module does all of it, so there is one place that decides. Whatever goes wrong on the way, the visitor gets the plain
page, or an error that is visible as one. Never a damaged page.

### What it brings

One page of 64 KiB, with the settings that each has by itself:

```mermaid
xychart-beta
    title "Size of a 64 KiB page, in bytes (lower is better)"
    x-axis ["nginx gzip", "module gzip", "module zstd", "module Brotli"]
    y-axis "bytes" 0 --> 26000
    bar [24041, 22559, 21075, 20882]
```

```mermaid
xychart-beta
    title "CPU time for a 64 KiB page, in microseconds (lower is better)"
    x-axis ["nginx gzip", "module gzip", "module zstd", "module Brotli"]
    y-axis "microseconds" 0 --> 1100
    bar [512, 387, 229, 968]
```

| | Bytes | Against nginx | CPU time | Against nginx |
| --- | --- | --- | --- | --- |
| nginx's own gzip, level 1 | 24,041 | | 512 us | |
| this module, gzip | 22,559 | 6% less | 387 us | 24% less |
| this module, zstd | 21,075 | 12% less | 229 us | 55% less |
| this module, Brotli | 20,882 | 13% less | 968 us | 89% more |

zstd is the best deal of these: smaller than gzip and quicker. Brotli saves about 1% more for four times the time. That
is why zstd goes first when a browser likes both equally.

**What these numbers are worth.** They are of generated HTML, on one Intel processor, with one connection. The gzip rows
and the other two come from different runs, in which the module's gzip took 387 and 395 us, so read the
last two CPU rows as "about half" and "about twice". Other pages and machines give other numbers. The
[README](../README.md#performance) has all sizes, and the few cases where this module does worse.

### The principles

Four goals decide most questions. If two of them clash, the first one wins:

1. **Never a wrong response.** Every body unpacks to exactly what the site made, and every cache is told
   when the answer depends on the client. A response that cannot be finished ends with an error, never
   as a short one that looks complete.
2. **Never bring the server down.** A lack of memory, a slow client or an odd configuration may cost one
   response its compression, not the worker its life.
3. **Set and forget.** The defaults must be good enough to leave alone, and an existing configuration
   must keep its meaning.
4. **Fast and small**, in that light.

That explains choices that would look odd on their own: the module refuses to compress a response with a
checksum, sends `Vary` without being asked, and gives up on memory it could still have taken.

### What works today

| Part | State |
| --- | --- |
| gzip in the place of nginx's own, with `gzip on` | works |
| gzip, deflate, zstd and Brotli, with `autocompress on` | works, at fixed levels |
| Memory budget, time slices, variables, `gzip_breach_guard` | works |
| Ready-made `.br` and `.zst` files, with `brotli_static` and `zstd_static` | works |
| Choosing the coding and the level by size, load and preference | the logic is written and tested, but not in the module yet |

Everything in this paper is about what works, unless the text says otherwise.

## 2. How it works

### Two halves

The module has two halves. One talks to nginx, the other knows nothing of it:

```mermaid
flowchart TB
    subgraph A["Knows nginx"]
        lib["lib.rs<br/>directives, start and end"]
        filter["filter.rs<br/>header and body filter"]
        static["static_files.rs<br/>ready-made files"]
        c["request.c<br/>request flags"]
    end
    subgraph B["Plain Rust, tested without a server"]
        accept["accept.rs<br/>what the client takes"]
        cache["cache.rs<br/>memory and idle compressors"]
        codec["codec/<br/>zlib-ng, zstd, Brotli"]
        frame["zstd_frame.rs<br/>can a browser read it"]
    end
    lib --> filter
    lib --> static
    filter --> c
    static --> c
    filter --> accept
    filter --> cache
    cache --> codec
    static --> accept
    static --> frame
```

**Why half of them know nothing of nginx.** A test program cannot link against nginx: the functions that a
filter calls exist only inside a running server. Whatever is free of nginx can be unit tested and fuzzed as
ordinary Rust. So the decisions and the compressors are on that side, and `src/filter.rs` keeps what truly
needs a request.

**Why Rust.** The module replaces C code that reads data from strangers. The compressors, the parser and the
budget need almost no `unsafe`. Talking to nginx does, so each `unsafe` block has a comment that says why it
is right, and the head of `src/filter.rs` has the assumptions that all of them share.

**Why there is still C.** The flags of a request are bit-fields, and the generated Rust bindings put those in
the wrong place. In C the compiler places them, with the headers of the nginx that the module is built for.
nginx macros are easier there too. `src/request.c` has nothing else.

### A response, step by step

nginx passes every response through a chain of filters: first its headers, then its body in any number of
pieces. This module is a link in both chains.

```mermaid
sequenceDiagram
    participant S as Site or upstream
    participant H as Header filter
    participant B as Body filter
    participant E as Compressor
    participant C as Client
    S->>H: status, type, length
    H->>H: compress, how, and is there memory?
    H->>C: headers with Content-Encoding and Vary
    S->>B: first bytes
    B->>E: made now, or an idle one taken
    loop until the body ends
        S->>B: piece
        B->>E: Run, Flush or End
        E->>B: bytes read, bytes written, done
        B->>C: compressed piece
        Note over B: after 1 ms, others go first
    end
    B->>E: back to the idle ones, or freed
```

#### The header

`header_filter()` first tests whether the module is on for the location. If it is not, that test is all the
module costs. If it is, `choose()` goes through these questions, and the first "no" ends it:

1. Is the response one that is compressed at all: status, no coding yet, length, type? These are nginx's rules
   in nginx's order.
2. May its body be changed? Not with `Cache-Control: no-transform` or a checksum of the body.
3. From here on the client decides, so `Vary` is set, also if this client gets the plain body.
4. Which coding does the client get, and do `gzip_proxied`, `gzip_http_version` and `gzip_disable` allow it?
5. Do `autocompress_bypass` and `gzip_breach_guard` allow it?
6. Is there memory for it within `autocompress_memory`? This is last, because it takes the memory.

A "no" is remembered as a `Reason`, for `$autocompress_reason`. It is stored as a small number where the
pointer to the request's context would be, so a plain response needs no memory for it.

A "yes" gives a `Plan`: coding, level, window, length if that is certain, and the share of the memory. The
response gets `Content-Encoding`, loses its length and its byte ranges, and its `ETag` becomes weak.

**The compressor is not made here.** An upstream can send its header long before its body, for example a
stream of events. The compressor comes with the first bytes, so a thousand waiting streams cost no
compressor memory.

#### The body

`body_filter()` works in a loop: take an input buffer (`load`), find an output buffer (`make_room`), run the
compressor once (`compress`), and send what is ready (`send`). What each part has to get right:

- **Input is used in parts.** The compressor says how much it read. The rest of the buffer stays, however
  large it is. A library that calls a size "recommended" gives advice, not a limit; code that mixes up the two
  cuts large responses short.
- **Only the compressor knows when it is done.** A flush or an end is repeated until the compressor says so. A
  buffer that is full, or not full, says nothing.
- **No progress is an error.** A step that reads nothing, writes nothing and is not done would be repeated for
  ever, with a worker at 100% CPU. `progress()` ends the request instead.
- **A flush without data** goes out in a buffer of its own that only has the flush mark. nginx logs an alert
  for an empty data buffer.
- **After an error nothing more is compressed.** `failed` is set before each call and cleared after success,
  so it also stays set after a panic.

`gzip_buffers` limits how much output waits for a slow client. When all buffers are on their way, the filter
stops, and nginx calls it again when the client has read some.

**The first buffer is small if the response is.** nginx takes small buffers from the memory of the request,
but calls `malloc()` for 4 KiB and up. For a body that is known to be short, or that is completely there, the
first buffer has the size that it needs at most (`most_output()`).

**Small bodies run at another level.** With `gzip on` and the default level, a body of up to 1024 bytes runs
at zlib-ng's level 1 and everything else at level 2. zlib-ng's level 1 is quick, but gives 20 to 33% more
bytes than the level 1 of nginx's zlib. Up to 1 KiB that rarely costs a network packet. Above it, users who
switch would see their pages grow. `autocompress_gzip_level` is taken literally.

### Which coding a client gets

`src/accept.rs` reads all `Accept-Encoding` lines as one list, by
[RFC 9110](https://www.rfc-editor.org/rfc/rfc9110#section-12.5.3), into a weight from 0 to 1000 per coding.
Names must match completely, so `zstdx` is not zstd. Weight 0 is a refusal.

**The highest weight wins, always.** Between codings of the same weight the site decides, by default in the
order zstd, Brotli, gzip, deflate. The standard would allow a server to put its own order first. This one does
not: a client that bothers to send weights has a reason.

**With `gzip on` nginx's own test counts instead**, also where it differs from the standard, because there the
module promises to do what nginx does. The [README](../README.md#autocompress) lists the differences.

**deflate is last, and only used if the client prefers it to gzip.** HTTP's deflate means the zlib format of
RFC 1950, but some old clients expect the bare data of RFC 1951. gzip has the same data and no such doubt.

**A client without the header gets the plain body.** The standard allows any coding then. In practice such
clients are scripts that cannot unpack one.

### The compressors

All of them are behind `Encoder` in `src/codec/mod.rs`. The filter gives input, room for output, and one of
three operations: `Run`, `Flush` or `End`. It gets back how much was read and written, and whether the
operation is done. The four rules at the head of that file are the contract, and every compressor goes through
the same tests of it (`ci/unit/src/contract.rs`). Those tests are run on broken compressors as well, to prove
that they notice.

It is an enum and not a trait object, so the compiler sees through the calls.

A step reads 64 KiB at most. That bounds how long one step takes, and it keeps Brotli from taking memory for
input that it has not worked on yet.

| | gzip, deflate | zstd | Brotli |
| --- | --- | --- | --- |
| Library | zlib-ng, through `flate2` | libzstd, through `zstd-safe` | Google's encoder, through `brotlic` |
| Levels | 1 to 9, default 2 | -7 to 19, default 3 | 0 to 11, default 4 |
| Largest window | 32 KiB | 8 MiB, default 512 KiB | 16 MiB, default 512 KiB |
| Can be used again | yes | yes | no |

What is special about each:

- **zlib-ng does not say whether a flush is complete** if that filled the buffer. Asking again writes another
  empty block, and in a buffer of under 7 bytes that never ends. A flush with little room goes through a small
  buffer of its own (`Tail`).
- **zstd windows over 8 MiB are refused.** [RFC 9659](https://www.rfc-editor.org/rfc/rfc9659) forbids them in
  HTTP, and browsers reject the body. libzstd would accept such a setting without a word.
- **zstd is told the length only if it is certain.** That saves memory and bytes, but a wrong length makes it
  fail. If a filter such as SSI rewrites the body, the length in the header is no longer certain.
- **Brotli ends the process when memory runs out**, unless it is compiled with
  `BROTLI_ENCODER_CLEANUP_ON_OOM`. The build stops without that define, and `ci/tools/check-symbols.sh`
  refuses a module that can call `exit`.
- **Brotli can hide a failed allocation**: it drops the input, reports success, and writes an empty body at the
  end. Only the next call fails. So there is always one more call that does nothing else.
- **Brotli has no reset**, so its compressors are never used again.

zstd and Brotli are cargo features, both on by default. A module without one refuses its name in the
configuration.

### Memory

With the default levels and windows a compressor takes from 0.1 to 10 MiB, and far more with higher levels
and larger windows, for as long as the response takes. Many slow clients at once would add up, so there are
two rules, both in `src/cache.rs`.

**A budget per worker** (`autocompress_memory`, 64 MiB). A response reserves its share before the client is
promised a coding. After that there is no way back, because the header is gone. If the share does not fit, the
response goes out plain. Until the compressor exists the share is an estimate, `most_memory()`, taken from
measurements that a unit test repeats against real allocations. Responses of `gzip on` count, but are never
refused: nginx's own gzip has no such limit, and the module promises to behave like it.

**Idle compressors are kept.** Making one costs time and memory, about 340 KiB for gzip. A worker
keeps up to 16, in a quarter of the budget at most, and frees one per 1024 responses if nobody needed it, so
memory comes back slowly after a peak.

A compressor belongs to one response from its first step to its last. Responses that are under way at the same
time never share one. It is only used again for the same codec, format, level and window, and only if a reset
leaves nothing behind. If a response was cut off, a gzip compressor that a reset does not clean is freed.

There are no locks: nginx runs all filters of a worker on one thread, and the list belongs to that thread.

### One response must not hold up the others

A worker serves many connections with one thread. While it compresses, all others wait. For a body of 16 MiB
from a fast disk that was 148 ms.

After about a millisecond of compressing, the filter stops and posts the write event of its connection.
nginx handles whatever else is waiting, and comes back in the next round. The same test then showed 10 ms.

- The clock is only read after 16 KiB. Most responses never get there, and pay nothing.
- The pause uses nginx's own write event, because nginx removes that when the connection closes. A timer or an
  event of our own would need a clean-up of its own, and a mistake there is a use after free.
- With `gzip_no_buffer`, a response from an upstream does not pause. nginx's event pipe would hold back data
  that must go out at once.

### Ready-made files

`brotli_static` and `zstd_static` send `page.html.br` or `page.html.zst` in the place of `page.html`. That is not a
filter but a content handler, so it is a second nginx module. Both are in one shared object, and one
`load_module` line loads them.

- **The choice includes nginx's own `gzip_static`.** That knows only gzip, and once it has its turn it does not look
  at other files. nginx asks loaded modules before built-in ones, so this handler comes first, compares all three
  by the client's weights, and sends the `.gz` file itself if that wins.
- **Without the directives there is no handler**, so other sites do not pay for it.
- **Everything else is as `gzip_static` does it**: the cache of open files, `directio`, `disable_symlinks`, byte ranges,
  conditional requests and the lines in the log. The tests compare whole answers with those of `gzip_static`.
  Unlike a body that is compressed on the fly, such a file is the same every time, so ranges are allowed.
- **A `.zst` file that needs a window over 8 MiB, or a dictionary, is skipped**, with a line in the error log.
  Tools that compress from a pipe with a large window make such files, and no browser unpacks them. The header of
  the file tells, unless the dictionary's number was left out (`zstd --no-dictID`): such a file goes out. If
  somebody joined several `.zst` files into one, only the first is looked at: finding the others would take a read
  for every block, for each request.

### HTTP rules

- **`Vary: Accept-Encoding` goes with every response that some client could get in another form**, also with the
  plain one. nginx sends it only with `gzip_vary on`, and forgetting that makes a cache hand compressed pages
  to clients that cannot read them. There is no way to turn it off.
- **`no-transform`, `Content-Digest`, `Repr-Digest`, `Digest` and `Content-MD5`** keep the body as it is. The
  checksums are of the body after coding, so compression would make them wrong.
  nginx's own gzip has no such rule, so the module also has to stop that: while the header passes it, it sees
  a content coding `identity` that is never sent (`pass_unchanged()`).
- **`ETag` becomes weak**, because the compressed bytes are another form of the same page.
- **Byte ranges are dropped** for a body that is compressed on the fly. A part of it would mean nothing the next
  time, when it could come out differently.
- **`HEAD` gets the headers of `GET`**, without a compressor.
- **Statuses** are a short list: 200, 403 and 404, and 207 on Angie. "Everything from 200 to 299" would include
  204 and 205, which have no body, and 206, which is a part.

### Security

**Input.** `Accept-Encoding` comes from strangers. Its parser goes over the header once, allocates nothing, and
is fuzzed. What the compressors read can be chosen by an attacker as well, so they are fuzzed with
AddressSanitizer.

**A panic stays in its request.** The filters run inside `catch_unwind()`. A panic is logged as an alert and
ends the response. It must not leave an `extern "C"` function, since that would end the worker.

**BREACH.** A compressed page that holds both a secret and text from an attacker gives the secret away
through its length. No compressor can prevent that. `gzip_breach_guard` closes the usual way in: a request with
cookies or a password gets no compression unless the browser itself says that it comes from the same site. The
[README](../README.md#secrets-in-compressed-pages) says what that does not cover.

**Memory** is limited per worker, see above, so slow clients cannot use it up with compressors.

**Libraries.** `deny.toml` lets in only known sources and licences, and `cargo-deny` checks every pull request
and every week for known vulnerabilities.

### Configuration

nginx's own `gzip_*` directives keep working, because people have them already. The module does not define
them again. It reads the values of nginx's gzip module after nginx has merged them, by looking up each
directive in the table of that module and reading the place that the table names. If a directive is missing
or has another handler, nginx does not start and the message names the directive. Guessing would be worse
than not starting.

The directives of the module itself are:

| Directive | Why it exists |
| --- | --- |
| `autocompress` | Turns on what nginx's `gzip` cannot express: several codings, and weights |
| `autocompress_codings` | Which codings may be used; the order decides between equals |
| `autocompress_types`, `autocompress_min_length`, `autocompress_max_length` | What to compress; without them the `gzip_*` values count |
| `autocompress_gzip_level`, `autocompress_zstd_level`, `autocompress_br_level` | The level per coding; the numbers of one mean nothing for another |
| `autocompress_zstd_window`, `autocompress_br_window` | The most that a compressor looks back, which is most of its memory |
| `autocompress_bypass` | Conditions of the site: the body stays plain, and `Vary` is still sent |
| `autocompress_memory` | The budget of a worker, see [Memory](#memory) |
| `gzip_breach_guard` | See [Security](#security) |
| `brotli_static`, `zstd_static` | The names of the older modules, so that a site can switch without a change, see [Ready-made files](#ready-made-files) |

A location is in one of three modes. `Off` does nothing. `Gzip` decides as nginx's gzip does, as a
replacement for it, but for the [HTTP rules](#http-rules) below, such as `Vary` without `gzip_vary on`.
`On` follows the rules of this module. `off` in a deeper block wins over `on` around it, as everywhere in
nginx.

Wrong values stop the start, with the file and the line. Each value is checked against its range before it is
converted, so no number can wrap around on its way to a C library.

**Why the plan is to have fewer directives.** Levels, windows and types are things that the module should
know better than a busy administrator. When the automatic choice is in, the directives for them go, and
`autocompress on` is meant to be the only line that a site needs.

### Living in nginx

**Place in the chain.** `ngx_module_order` puts the module after everything that changes text (SSI, `sub_filter`,
charset, `gunzip`) and after the separate zstd and Brotli filter modules, if they are loaded. Those go first,
and this module leaves alone what already has a coding. nginx's own gzip comes later and sees the same.

**Symbols.** nginx, OpenSSL and other modules bring their own zlib in the same process. The module exports only
the tables that nginx needs, uses zlib-ng under its own names (`zng_`), and imports no function of a compressor
from outside. `ci/tools/check-symbols.sh` tests this on the built file. The crate `libz-sys` is forbidden
in `deny.toml`, because it would bring the names of zlib.

**Other nginx versions.** The module is tested with nginx mainline, stable and 1.26.3, the oldest that it
accepts, and with Angie. `ci/t/test-flags.sh` builds against an nginx with other flags in the request, one of them
invented, to show that nothing depends on their place.

**Angie** merges some blocks of its own with themselves. Two mutable references to one configuration would
be undefined behaviour in Rust, so `merge()` looks for that first.

**Reload.** Configuration lives in nginx's pools and goes with them. Idle compressors belong to the worker and
are freed when it ends. A new module file needs a restart: a reload keeps the old code, for every module.

### The automatic choice

Not in the module yet. Both halves are written, and tested without a server.

```mermaid
flowchart LR
    k["Kernel: how long the worker<br/>ran and waited"] --> load["load.rs<br/>step 0 to 5"]
    csv["Measured costs<br/>of every level"] --> table["choose.rs<br/>table per location"]
    load --> pick["Coding and level"]
    table --> pick
    size["Size of the body"] --> pick
    client["What the client takes"] --> pick
```

**What to choose** (`src/choose.rs`). Every option, a coding at a level, has a measured CPU time and size for six
classes of body size. The option with the lowest total wins, where the total is the bytes plus a price times the
CPU time. A busier worker has a higher price, which doubles with each of six steps. All combinations are
worked out when nginx reads its configuration, into 608 bytes per location, so a response only reads one byte.
The numbers come from `ci/tools/codec-costs.csv`, and `ci/tools/cost-table.py` puts them in the source.

Why a price and not a list of rules such as "level 6 if the load is under 40%": there is one number to
understand, and it cannot contradict itself. A higher price never chooses an option that takes more CPU time.
Unit tests check that.

**How busy it is** (`src/load.rs`). The kernel tells how long the worker ran and how long it waited for a CPU
(`/proc/thread-self/schedstat`). Together that is the load. The waiting part shows a neighbour that takes the
CPU, and a CPU limit of a container, which the load average of the machine does not.

Going up is quick and going down is slow, and before it goes down it works out what that would cost. A step down
that soon has to be undone doubles the time before the next one. Without that, the choice would swing back and
forth around the limit.

It will only be the default if measurements show it to be about as good as the best fixed setting, on a quiet
server and on a full one. `ci/t/compare-modes.py` makes that comparison.

### The build

`cargo build` makes one shared object with all libraries inside. Nothing has to be installed on the server.

- **`build.rs`** compiles `src/request.c` with the options of the nginx in `NGINX_BUILD_DIR`, and checks what would
  otherwise fail later: an nginx without gzip, a missing define, link-time optimisation that cannot work. A shared
  object may have undefined symbols, so a module without its compressors would link, and only fail in nginx.
  The build asks the linker for one function of each library.
- **`.cargo/config.toml`** has the compiler options. Link-time optimisation over the C code saves up to 4% CPU
  time. The two defines for Brotli and zstd are apart, so that they stay when a distribution sets `CFLAGS`.
- **`ZSTD_TRACE=0`**: libzstd otherwise calls two functions if any library in the process happens to have
  their names.
- **`panic = "unwind"`** is needed to keep a panic in its request.
- **`nginx-sys` and `ngx` are pinned to a commit.** The releases do not compile for Angie.
- **Rust 1.85** is the oldest supported version, and CI builds with it.

## 3. How we know

A compressor that is wrong once in a million responses looks fine in every demonstration. So the claims in this paper are
held by tests, and the tests are tested too.

### Tests

Every test must fail if the code that it covers is broken, and says what makes it fail. A test that cannot
fail proves nothing.

#### Against a real server

`ci/t/` starts a real nginx and talks to it over sockets, with a client of its own (`ci/t/harness.py`). An HTTP library
would hide what matters: the exact bytes, their timing, and how a response ends. Any alert in the error log
fails the test, and so does a worker that died.

| Test | What it proves |
| --- | --- |
| `test_body.py` | Bodies up to 50 MiB come back whole; flushes, slow clients, broken upstreams, TLS |
| `test_header.py` | Which responses are compressed, and what their headers say |
| `test_protocol.py` | 204, 304 and `HEAD`: answers without a body |
| `test_autocompress.py` | Which client gets which coding, all directives, all variables |
| `test_config.py` | How the `gzip_*` directives arrive: defaults, inheritance, override |
| `test_cache.py` | Idle compressors: reuse, limits, aborted requests |
| `test_memory.py` | No growth over 10,000 requests; reload under load |
| `test_slice.py` | A large body lets the other connections go first |
| `test_breach_guard.py` | Who gets no compression because of a secret |
| `test_coexist.py` | Next to nginx's gzip, `gzip_static`, `gunzip`, SSI, and the zstd and Brotli modules |
| `test_static.py` | Ready-made files: the choice, the same answers as `gzip_static`, files that no browser can read |
| `test_proxy_cache.py` | The first client does not decide what the next one gets from the cache |
| `test_http2.py` | Several streams, resets, small windows |
| `test_acme.py` | Angie's answers to a certificate authority stay as they are |
| `test_request.py` | `src/request.c` by itself (`request_test.c`) |
| `test_comparison.py`, `test_comparison_patch.py` | Every claim in the comparison table of the README |
| `test_harness.py` | The harness itself: it cleans up, and it notices errors |
| `test_flags.py` with `test-flags.sh` | The right request flags in other builds of nginx |
| `test-no-gzip.sh`, `test-defines.sh` | A build that cannot work stops, and says why |
| `test-config.sh` | `nginx -t`, also with the configuration in the README |

The tests of the body, the header, the protocol, HTTP/2 and the time slice run again for the other codings, with the
decoders of `ci/t/codings.py`.

`bench.py` compares CPU time and size with nginx's own gzip. In CI only the sizes count: they are the same on
every machine, and the time is not.

#### Without a server

- **Unit tests** (`ci/unit/`) are in a crate of their own that includes the source files. One of them has its own
  `malloc()`, to count what the libraries take and to make each allocation fail once.
- **Fuzzers** (`ci/fuzz/`) send several responses in a row through one cache, cut off at random places and with
  random buffer sizes. Whatever came before, a complete response must unpack to its own body. That is how a
  compressor that keeps something of its last response is found. A fourth one feeds the parser of
  `Accept-Encoding`. An input that once failed is replayed for ever.
- **Valgrind and AddressSanitizer** run the server tests again (`ci/tools/memcheck.py`). They need an nginx that
  gives every small piece of memory its own block, or an overflow stays inside a larger one, unseen.

### CI

`ci/run.sh` has every build and test stage, and `ci/linter/run-all.sh` the linters and security scanners; the
workflows call them. So a failure in them can be repeated on any machine with the same command. CodeQL runs on
GitHub only.

```mermaid
flowchart LR
    pr["Every pull request<br/>ci.yml"] --> t["Tests on four servers<br/>linters, scanners, CodeQL"]
    week["Every week<br/>bump.yml"] --> v["New versions<br/>new advisories"]
    v --> pr
    month["Every month and<br/>before a release<br/>ci-deep.yml"] --> t
    month --> deep["Valgrind, AddressSanitizer<br/>fuzzing, coverage"]
    deep --> rel["Release allowed for<br/>exactly this commit"]
    t --> rel
```

| Stage | What it does |
| --- | --- |
| `build` | nginx, the module, and the check of its symbols |
| `clippy` | Rust's own linter, which needs a built nginx |
| `unit` | The tests without a server |
| `test` | All server tests, side by side |
| `valgrind`, `asan` | The server tests with memory checking |
| `fuzz` | Old failures first, then new inputs |
| `comparison` | nginx with the zlib-ng patch, for the table in the README |
| `coverage` | A report of what the tests reach; no threshold, it is there to be read |
| `clang` | The README's build with clang |

#### On a pull request

`ci.yml` is the only workflow that a pull request starts. It calls four others:

| Workflow | What |
| --- | --- |
| `build-test.yml` | Build and test on nginx mainline, stable and oldest, and on Angie |
| `lint.yml` | The checkers of `ci/linter/`, after a test that they can fail |
| `security-scanners.yml` | Semgrep, flawfinder, cppcheck, cargo-deny |
| `codeql.yml` | CodeQL over the Rust code; also monthly, because its rules change |

One workflow that calls the others means one place that decides what a pull request needs. If each started by
itself, a run of everything would do the work twice.

#### Every month, and before a release

`ci-deep.yml` runs everything: the four above on all servers, and also `valgrind.yml`, `asan.yml`, `fuzzing.yml` with an
hour for each compressor, the comparison, the coverage report and the build with clang.

Those are not part of a pull request because they take too long for every change, on machines that are
shared with other projects. The price is that a fault which only they see can be on `master` until the next
run. That is why a release needs a complete run on its exact commit, which `ci/tools/release-check.sh` checks. A run of one part, or
with less fuzzing, does not count, and does not look as if it did: only a complete run has the job "Complete run".

#### Every week

`bump.yml` opens two pull requests, because their risks differ:

- **nginx, Angie, actions and linters**, which merges by itself when all checks are green. None of it is in the
  module. A new nginx is taken only with a good PGP signature.
- **Crates**, which a person merges after a complete CI Deep. They contain zlib-ng, libzstd and Brotli, the code that
  users run, and the checks of a pull request do not include the fuzzers and memory checks.

It also looks for new security advisories, since those appear without any change here.

`notify-scheduled-failure.yml` opens an issue when a scheduled run fails. Otherwise nobody would see it.

#### Choices behind it

- **Everything is pinned**: actions by commit, tools and tarballs by version and checksum
  (`.github/versions.env`). A run of today and one of next month test the same thing, unless a pull request
  says otherwise. CodeQL is the exception: its rules change.
- **Checks are checked.** `ci/linter/selftest.sh` breaks things on purpose and looks whether the checks notice. A
  linter that is not installed is an error, not "nothing found".
- **Rules for workflows are code** (`ci/linter/workflow_policy.py`): no `pull_request_target`, no secret for a called
  workflow, and CI Deep has every stage and every server. Forgetting to start a test looks exactly like a
  test that passes.
- **Rights are small.** Workflows can read, and only a job that needs more gets more. The step that updates
  the crates has no token.
- **There is no run after a merge.** The pull request had it. The exception, a `master` that moved in the
  meantime, is for CI Deep.
- **Jobs do not stop each other.** If one server fails, the others go on, because the difference between them is
  often the answer.

## 4. Reference

This part is for looking things up. It is written so that a coding agent can work from it too: every rule has a
number and a place in the code, names are exact, and a linter keeps the names right.

### Rules that must hold

A change that breaks one of these is wrong, however good the reason seems. When one of them fails, look in the column
"Kept in"; the column "Tested by" says what notices it.

| Rule | | Kept in | Tested by |
| --- | --- | --- | --- |
| R1 | A complete response unpacks to exactly the original body | `src/filter.rs`, `src/codec/mod.rs` | `ci/t/test_body.py`, `ci/fuzz/` |
| R2 | A response that cannot be finished ends with an error, never with a clean end | `src/filter.rs` | `ci/t/test_body.py` |
| R3 | A step without progress ends the request; it is never repeated | `src/filter.rs` | `ci/unit/src/contract.rs` |
| R4 | A compressor belongs to one response at a time | `src/cache.rs` | `ci/t/test_cache.py`, `ci/fuzz/` |
| R5 | The highest weight in `Accept-Encoding` wins; weight 0 is a refusal | `src/accept.rs`, `src/filter.rs` | `ci/t/test_autocompress.py`, `ci/unit/tests/accept.rs` |
| R6 | `Vary: Accept-Encoding` goes with every form of a response that has more than one | `src/filter.rs`, `src/lib.rs` | `ci/t/test_header.py`, `ci/t/test_proxy_cache.py` |
| R7 | A body with a checksum or `no-transform` is not changed | `src/filter.rs` | `ci/t/test_header.py` |
| R8 | No zstd window over 8 MiB reaches a client, but for the later parts of a joined `.zst` file | `src/codec/zstd.rs`, `src/static_files/zstd_frame.rs` | `ci/unit/src/zstd.rs`, `ci/t/test_static.py` |
| R9 | Memory is reserved before the client is promised a coding | `src/filter.rs`, `src/cache.rs` | `ci/t/test_autocompress.py` |
| R10 | No library can end the worker, and a panic ends one request only | `build.rs`, `src/filter.rs` | `ci/tools/check-symbols.sh`, `ci/unit/tests/allocation.rs` |
| R11 | With `gzip on` alone, nginx's rules decide who gets gzip | `src/request.c`, `src/filter.rs` | `ci/t/test_autocompress.py`, `ci/t/test_config.py` |
| R12 | The module exports only `ngx_` symbols and takes no compressor from outside | `src/lib.rs`, `deny.toml` | `ci/tools/check-symbols.sh` |

### Where to change what

| To change | Start in | Do not forget |
| --- | --- | --- |
| Add or change a directive | `src/lib.rs` | inheritance and errors in `ci/t/test_autocompress.py`; the README |
| Which responses are compressed | `incompressible()` and `fixed()` in `src/filter.rs` | `Vary` for the plain form as well (R6) |
| How a client's wishes are read | `src/accept.rs` | unit tests and the fuzzer; the table of differences in the README |
| Add a compressor | a file in `src/codec/`, and `src/codec/mod.rs` | the contract tests, a fuzzer, `most_memory()`, a licence in `licenses/` |
| How much memory is kept or allowed | `src/cache.rs` | `ci/unit/tests/allocation.rs` |
| Costs of the levels | `ci/tools/codec-costs.csv`, then `ci/tools/cost-table.py` | never edit the table in `src/choose.rs` by hand |
| Ready-made files | `src/static_files.rs` | the comparison with `gzip_static` in `ci/t/test_static.py` |
| A test against a server | `ci/t/` | the lists in `ci/run.sh` and `ci/tools/memcheck.py` |
| A check in CI | a stage in `ci/run.sh`, then the workflow | `ci/linter/workflow_policy.py` tells what else |
| A version that CI uses | `.github/versions.env` | version and checksum together |

### Check a change

```sh
source ci/tools/env.sh          # where the test server and the module are
ci/run.sh build clippy unit     # quick
ci/run.sh build test            # all tests against a server
NGINX=angie ci/run.sh build test
ci/linter/run-all.sh            # this page is checked here too
```

Each command ends with 0 if all is well. A linter that ends with 2 did not run: a tool is missing.

### Source files

| File | What it does | Knows nginx |
| --- | --- | --- |
| `src/lib.rs` | The module as nginx sees it: directives, merging of blocks, start and end of a worker, the tables that nginx looks up | yes |
| `src/filter.rs` | The header filter, the body filter and the variables | yes |
| `src/static_files.rs` | Sends files that were compressed before: a second nginx module in the same file | yes |
| `src/static_files/zstd_frame.rs` | Whether a browser can unpack a `.zst` file | no |
| `src/request.c` | One-line functions for request flags and nginx macros | yes |
| `src/accept.rs` | Reads `Accept-Encoding` into a weight per coding | no |
| `src/cache.rs` | Idle compressors, and the memory budget of the worker | no |
| `src/codec/mod.rs` | One interface for every compressor, and its rules | no |
| `src/codec/gzip.rs` | gzip and deflate, with zlib-ng | no |
| `src/codec/zstd.rs` | zstd, with libzstd | no |
| `src/codec/brotli.rs` | Brotli, with Google's encoder | no |
| `src/choose.rs` | Coding and level by size, load and preference; not in the module yet | no |
| `src/load.rs` | How busy the worker is, in six steps; not in the module yet | no |

### Scripts of CI

| Script | What it does |
| --- | --- |
| `env.sh`, `versions-env.sh` | Settings that all scripts share, and the check of the pinned versions |
| `install-tools.sh` | Installs what a bare machine lacks |
| `build-nginx.sh`, `build-filter.sh`, `build-comparison.sh` | The servers and modules to test with |
| `check-symbols.sh` | What the module exports, imports and contains |
| `memcheck.py` | The server tests under Valgrind or AddressSanitizer |
| `cost-table.py` | Makes the table in `src/choose.rs` from measurements |
| `bump-actions.sh`, `bump-tools.sh`, `bump-cargo.sh`, `bump-pr.sh` | The weekly updates |
| `dispatch-run.sh` | Starts a workflow as a run of its own and waits for it, for CI Deep |
| `release-check.sh` | Whether a commit has the complete run that a release needs |
| `notify-failure.sh` | The issue for a failed scheduled run |

The checkers are described in [ci/linter/README.md](../ci/linter/README.md).

### Known limits

- A 304 has the strong `ETag` and no `Vary`, where its 200 has a weak one and `Vary`. nginx's own gzip does the same.
- `autocompress_max_length` looks at a length that is known beforehand. A body of unknown length is compressed
  to its end: cutting it off halfway would break the response.
- A step of a very high level can take longer than a millisecond, and cannot be interrupted.
- Values of `gzip_*` that equal nginx's default cannot be told from no directive at all.
- If memory runs out completely, Rust's own small allocations can still end a worker. This is very rare.
- It is tested on amd64 only.
- A `.zst` file that cannot be used is checked again, and logged, on every request for it.
- If an older Brotli or zstd static module is loaded before this one, it gets the directives and makes the choice.
- An upstream that compresses by itself bypasses the module.

### Words used here

| Word | Meaning |
| --- | --- |
| coding | The format of a compressed body: gzip, deflate, zstd or br (Brotli) |
| weight | The number after `q=` in `Accept-Encoding`, from 0 to 1; without it, 1 |
| level | How hard a compressor tries. The numbers of one coding mean nothing for another |
| window | How far back a compressor looks for text that it has seen, and how much a client must keep |
| flush | Send on what there is, without waiting for more |
| filter | A step that every response passes in nginx |
| upstream | The application or server behind nginx that makes the page |
| worker | A process of nginx; each serves many connections with one thread |

### Keeping this page right

A change of behaviour, a directive, a file or a part of CI comes with its change of this page, in the same pull
request. `ci/linter/lint-docs.sh` fails if this page does not name a source file, a directive, a stage, a
workflow, a server test or a script, or if it names a file that is not there.

If this page and the code disagree, the code is right and this page has a fault.

The check sees names, not meaning. Whether the reasons still hold is for the person who makes the change and
the one who reviews it.
