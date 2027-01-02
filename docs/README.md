# Adaptive compression for nginx

An eligible HTML response may leave as Brotli on a quiet worker and as Zstandard when the worker is busy. An
explicit client preference can choose gzip in both cases. Compression trades network bytes for server work.
The module makes that trade per response while respecting the site's compression rules.

| Part | What you will find |
| --- | --- |
| [1. The case](#1-the-case) | Why compression should adapt, and what the measurements show |
| [2. How it works](#2-how-it-works) | A response through the module, configuration, and the boundaries of each feature |
| [3. How we know](#3-how-we-know) | Test coverage, evidence for this revision, and the CI and release process |
| [4. Reference](#4-reference) | Source files, invariants, and a checklist for changing the implementation |

For a staged migration, follow the [canary rollout and rollback](../README.md#roll-out-on-one-vhost).

See the [installation and configuration guide](../README.md) for the operator's workflow and
[CONTRIBUTING](../CONTRIBUTING.md) for build, test and release commands.

## 1. The case

### The problem

A single compression level can be a good fit for a particular site. Its cost still changes with the body size, the
codings each client accepts, and the amount of time a worker has for compression. A level that buys a smaller
response on an idle worker also takes time away from other connections on a busy one.

The adaptive mode lets an operator start with `autocompress on;`. For an eligible response, it looks at the
client's coding weights first and uses size, worker load and site preference to choose among the available
options. An existing `Content-Encoding`, a response marked `no-transform`, or a site rule can take the response
out of that decision. The [configuration examples](#configuration) show both the default and a location override.

### What the measurements show

A 64 KiB generated HTML fixture illustrates the trade. The gzip baseline is nginx's own filter at level 1. The
module rows use fixed levels.

| Filter and level | Encoded bytes | CPU time per response |
| --- | ---: | ---: |
| nginx gzip 1 | 24,041 | 511.5 µs |
| Module gzip 2 | 22,559 | 386.5 µs |
| Module zstd 3 | 21,075 | 229 µs |
| Module Brotli 4 | 20,882 | 968 µs |

The gzip comparison and the Brotli/zstd measurements came from separate local runs. Module gzip in the latter run
took 395 µs. Zstd used fewer bytes and less CPU time than gzip on this fixture. Brotli saved another 193 bytes
relative to zstd and took about four times as much CPU time. These figures describe one body and one Intel host.
The [performance notes](../README.md#performance) cover more sizes and the cases where nginx's own gzip fares
better.

#### An example under load

An earlier AC-53 build at `8b0ddda` was observed with nginx 1.31.11, one worker, and an 82,553-byte article on
loopback without TLS. The Intel i9-14900HX host was also doing other work. The probe offered gzip, deflate,
Brotli and zstd at equal weight. A 15-second `wrk` burst with 32 connections produced the following samples.

| Probe time | Worker step | Coding and level | Encoded bytes |
| --- | ---: | --- | ---: |
| Before the burst | 0 | zstd 6 | 20,617 |
| 1.2 s after it began | 1 | zstd 4 | 22,122 |
| 2.2 s after it began | 5 | zstd 1 | 23,564 |
| 9.5 s after it ended | 3 | zstd 4 | 22,122 |
| 24.6 s after it ended | 0 | zstd 6 | 20,617 |

During the burst the body grew by about 14%. In separate two-round, four-second comparisons on the same setup,
the adaptive configuration reached about 5,600 requests/s, fixed zstd 3 about 4,560, and fixed zstd 6 about 1,450.
Fixed gzip 6 reached about 1,290 and fixed Brotli 5 was below 800. The result illustrates adaptation for this
workload. Timing, recovery and the comparison with the best fixed level across a wider corpus remain to be
measured. The repository has a [comparison harness](#performance-evidence) for that work.

### What works today

The module supports adaptive gzip, deflate, Brotli and zstd, legacy gzip/Brotli/zstd configuration,
static Brotli and zstd sidecars, and dynamic zstd and Brotli dictionaries (`dcz` and `dcb`). The static handler can also select nginx's
`gzip_static` sidecars when that module is available. It has bounded decoders for Brotli and zstd
in `src/decode/`, which `autocompress_decompress` uses.

## 2. How it works

### Modules in the shared object

One `load_module` line loads the filter, a configuration module and a static content handler. The
configuration module in `src/legacy.rs` sees settings before nginx's gzip merge, while it can still distinguish
an explicit `off` from an unset flag. The filter uses the merged values in `src/lib.rs`; the content handler in
`src/static_files.rs` handles files compressed in advance.

The response order is deliberate. The filter follows the listed transformation filters such as SSI, sub_filter
and charset, and any separately loaded Brotli and zstd filters that the module order identifies. nginx's gzip
filter sees the response afterward. Configuration merge order and response filter order serve different purposes.
See the registration and ordering tables in `src/lib.rs`.

`src/request.c` wraps nginx macros and request or buffer bit-fields using the server headers used to
build the module. Negotiation, the load controller, type matching, encoder work and cache accounting can be
tested from Rust without linking a server. `src/filter.rs` documents the request, pointer and buffer
lifetime assumptions at the Rust and nginx boundary.

### A response, step by step

```mermaid
flowchart LR
    a["Response headers"] --> b{"Eligible to compress?"}
    b -->|Yes| c["Choose coding and level"]
    b -->|No| d["Pass response onward"]
    c --> e{"Admitted for compression?"}
    e -->|No| d
    e -->|Yes| f["Send coding in headers"]
    f --> g["Acquire encoder in body filter"]
    g --> h["Stream output to nginx"]
```

In the flow shown here, the header filter checks status, an existing content coding, length and media type. For the common dynamic path
the eligible statuses are 200, 403 and 404, plus 207 on Angie. The legacy zstd mode also admits 201–203, 207–299
and 410. Eligibility by status still leaves the other filters and rules in effect.

Dynamic compression leaves the body alone when it finds `Cache-Control: no-transform`, `Content-Digest`,
`Repr-Digest`, `Digest` or `Content-MD5`. For responses that reach client negotiation, the module asks nginx
to emit `Vary: Accept-Encoding` even for a request that gets the plain body. It enables nginx's Vary handling
in active locations. When a body is selected for dynamic compression, it advertises `Content-Encoding`, clears
the original length and range support, and weakens an existing ETag. When the module must suppress built-in gzip,
it supplies a temporary internal `identity` marker while calling the next header filter.

An eligible `HEAD` takes the header path without a compressor or a reservation.
Under memory pressure that can produce different coding headers from a `GET`,
which must pass admission. For conditional requests, `src/not_modified.rs` saves
the length and type after the slice filter and before nginx evaluates conditions
against the original validators. If nginx makes a 304, the compression filter
temporarily restores those fields and the status to evaluate the same
negotiation and admission rules. It sets `Vary` and weakens the `ETag` when
dynamic compression would apply. The headers that rule out compression, such as
`Cache-Control: no-transform` and `Content-Digest`, are those that nginx's
headers filter gives the 200. An `add_header` whose value depends on `$status`
can give the 304 other ones, which do not count. This check uses the current
memory budget and leaves the encoder cache alone. Where `autocompress_decompress`
is on, the coding of the page is saved too, and the filter that unpacks does the
same as the compression filter. If it would unpack the page, the compression
filter evaluates a page without a coding and of unknown length, as for the 200.
Static sidecars keep their own strong ETags and range support.

An upstream 304 carries the metadata supplied by the upstream. Body transforms
such as SSI and sub_filter can change the length of a 200 or remove its
validators. The 304 uses the length available before those transforms. A charset
added by a later filter can also affect a content-type-based bypass on the 200.

A bypass condition on a 304 is evaluated with the state that nginx's headers
filter leaves for the 200, for example the captures of a map in `add_header`.
That needs this module's two filters directly next to the headers filter. If the
filter of another module is between them, the bypass still reads the state from
before that filter and the headers filter, so it can decide otherwise than for
the 200. The headers that rule out compression are then those of the 304.

A plan reserves encoder memory where required before the headers promise a coding. The encoder is opened or
reused when the body filter first needs it. A response waiting on its upstream can therefore have a reservation
while it waits to allocate an encoder. If the first body chain supplies a trustworthy length, the filter can
refine the level at the selected step and shrink the window within the reservation. The advertised coding is
already fixed.

The body filter gives an encoder input, room for output, and a `Run`, `Flush` or `End` operation. The
encoder reports consumed bytes, produced bytes and completion. Unread input stays in the chain, and flushing or
finishing continues until the operation completes. A step that makes no progress and has yet to complete
returns an error. When downstream buffers are busy, nginx drives the filter again as output drains. This is
why the body tests check both the decoded bytes and how the stream ends.

### Which coding a client gets

The parser reads every `Accept-Encoding` field as part of one list. It matches whole names without regard to
case, recognizes `x-gzip`, keeps the first entry for a duplicate coding, and applies `*` to unspecified codings.
Weights are stored in thousandths. An invalid weight gets zero. With no header the module's parser treats all compression codings as unoffered. HTTP itself permits any
coding in that case. [HTTP Semantics, Accept-Encoding](https://www.rfc-editor.org/rfc/rfc9110.html#section-12.5.3)

In automatic mode the highest positive weight among the offered and eligible codings determines the candidate
set. A strictly higher `identity` weight selects the plain body. Equal weights among codings allow the module to
choose. Deflate is eligible only when its weight exceeds gzip's, even at a site that has disabled gzip as an
offered coding. It uses the zlib wrapper. Request restrictions and the budget can still leave the response plain.

For example, on an otherwise eligible automatic route with both codings offered, `gzip;q=1, zstd;q=0.5`
selects gzip. The same route may use zstd when the two weights are equal. A gzip-only location follows nginx's
own gzip acceptance test. The legacy multi-codec mode ranks eligible entries by weight, breaking ties in the
order zstd, Brotli, gzip. Legacy gzip retains nginx's acceptance rule, which can accept a header the module's
parser gives zero for gzip. This legacy selector does not compare the parsed `identity` weight, and can try a
lower-ranked coding when an earlier one cannot fit the budget. The static handler has its own `always` rule.

### The automatic choice

At configuration time `src/choose.rs` builds a table for each distinct set of applicable settings.
For an accepted set of codings, it compares predicted bytes plus a price for CPU time. The price doubles per load
step. The site preference adjusts the starting price. Among options within 3% of the lowest total, it uses the
configured coding order and the modeled CPU cost constraint. Raising the step for the same size class and
candidate set cannot increase the CPU cost **in the table**.

There are five known-length classes with boundaries at 2, 8, 32 and 128 KiB, and a sixth for an unknown length.
The response path indexes the precomputed table after forming the eligible set. The costs were measured on one
Intel P-core. They are checked into `ci/tools/codec-costs.csv` and translated into Rust by `cost-table.py`.
The table is a model of those measurements and does not sample the content of a live response.

The following entries are modeled choices for `balanced`, with the default coding order, equal client weights
and no other site restrictions or memory pressure.

| Offered by the client | Body size | Step 0 | Step 1 | Step 3 | Step 5 |
| --- | ---: | --- | --- | --- | --- |
| gzip, deflate, br, zstd | 1,000 B | Brotli 5 | zstd 5 | zstd 1 | zstd -1 |
| gzip, deflate, br, zstd | 64,000 B | zstd 6 | zstd 4 | zstd 4 | zstd 1 |
| br, gzip | 64,000 B | Brotli 5 | Brotli 3 | Brotli 1 | Brotli 1 |
| gzip | 64,000 B | gzip 6 | gzip 4 | gzip 2 | gzip 1 |

A worker uses `/proc/thread-self/schedstat` for running and waiting time when the sample is available. If that
source is unavailable, the meter uses thread CPU time, and waiting on other processes or CPU limits can be
invisible. At worker startup the module logs a notice when waiting time is unavailable. The evidence for CPU limits comes from a specific Linux host and kernel.
[Linux kernel scheduler statistics](https://www.kernel.org/doc/html/latest/scheduler/sched-stats.html#proc-pid-schedstat)

The filter checks for a sample at the beginning of an automatic response that reaches negotiation, at least 250 ms apart. There
is no periodic sampling job. A step up needs both the smoothed demand and the latest sample above 80%. It can
take two steps when smoothed demand is above 95%. A step down is one at a time, initially at least five seconds
after a change, and only when predicted demand at the lower step is below 50%. The controller can double the
hold after a reversal, up to 600 seconds, and reduce it again after a stable interval. The look-ahead uses a
default modeled workload across locations.

`$autocompress_step` reports the step used for an automatic response when its facts are available. It can report
step 5 for a lighter memory-pressure plan even when the worker's measured load is lower. The coding stays with
the response. The final level may reflect a length learned at the start of the body. It is also the step that
the server's CPU budget asks for, when that is higher.

### A CPU budget for each server

`autocompress_cpu_budget 10%;` limits the CPU time that the compressors of one server spend on automatic
responses. It is off by default. The value is a whole percentage of one CPU, from `1%` to `100%`, or `off`.
It goes in `http` or `server`; the locations of a server share its budget. In `http` it gives each server
without a value of its own a budget of that size, not one budget for all of them. Legacy modes are not affected.

The budget is per worker, so N workers may use N budgets. A reload starts with an empty one. The module counts
the CPU time of the worker thread around taking a compressor and each encoder call. It is not wall time, so
waiting for a busy CPU is not charged. If that clock cannot be read, nothing is charged.

The account holds one second of the budget (100 ms of CPU for `10%`) and drains at the rate of the budget. Below
half full nothing changes. From half full a new response gets at least step 1, one step more for each further
tenth, and step 5 from 90%, within the codings the client likes best. When it is full, a client that accepts an
unencoded body gets one, with `cpu-budget` as the reason. A client that refuses it, with `identity;q=0` or
`*;q=0`, gets the step 5 coding. A response that already started keeps its coding and level. The account holds
at most two seconds of the budget, so plain responses stop about one second after the last charge at the latest,
and all extra steps are gone after about one and a half seconds.

This is a soft limit. In T seconds a server can spend the budget times T + 1 second, plus what responses in
progress still need and what clients that refuse an unencoded body cost. Each encoder call of a server with a
budget reads the thread CPU clock twice, about 150 ns for each read on one x86-64 host in a container.

### Encoders, memory and scheduling

The ranges and admission paths below describe this implementation.

| | gzip and deflate | zstd | Brotli |
| --- | --- | --- | --- |
| Encoder | zlib-ng through `flate2` | libzstd through `zstd-safe` | Brotli through `brotlic` |
| Level range in the default automatic model | 1 to 6 | -1 to 6 | 1 to 6 |
| Automatic window ceiling | 32 KiB | 512 KiB | 512 KiB |
| Legacy runtime level range | gzip 1 to 9, with special handling of 1 | -7 to 19 | 0 to 11 |
| Legacy runtime window ceiling | 32 KiB | 8 MiB | 16 MiB |
| Encoder reuse | Yes, when safe to reset | Yes, when safe to reset | A fresh encoder per response |

These are range bounds. The adaptive table uses measured choices within those bounds. Brotli and zstd encoders
are optional Cargo features, both enabled by default. A build without an encoder excludes its codings from
the default offer and rejects positive names for them in `autocompress_codings`. It also rejects enabling
that encoder through the module in legacy mode. The static content handler serves precompressed bytes and
needs no encoder for those files. `dcb` needs both encoders, because the zstd part loads the dictionaries.

Encoders and decoders share one accounting budget per worker.
`autocompress_memory` is set in `http`, defaults to 64 MiB, and accepts a
minimum of 1 MiB. It covers reservations and encoder and decoder memory rather
than everything the worker allocates. An encoder reservation starts as a size
estimate. Once the encoder has run, the accounting reflects its allocation or,
for Brotli, its memory bound. Output and request buffers have separate controls.
Brotli at levels 10 and 11 needs more memory than the lower levels and can
keep a worker busy for a long time. See [Brotli levels 10 and 11](#brotli-levels-10-and-11).

- **Automatic mode.** If the initial plan would take more than three quarters of the budget, the filter checks
  step-5 options of equally preferred codings and takes one only if it is lighter. It sends a plain response if
  admission still fails.
- **Legacy Brotli and zstd.** The filter first tries the configured level and window within the remaining budget.
  It can reduce the window and then lower the level, or try the next coding. `zstd_max_cctx_memory`, when set
  to a positive value, adds a per-encoder limit to that decision. For Brotli at 10 and 11 the length of the body
  decides most of this, see [Brotli levels 10 and 11](#brotli-levels-10-and-11).
- **Legacy gzip.** It counts when an encoder is in use, but bypasses budget admission. The budget limits the
  adaptive and legacy Brotli/zstd admission paths. Worker residency also includes gzip exceptions, buffers and
  other allocations.

The worker can keep up to 16 resettable idle encoders, with idle memory capped at one quarter of the budget.
New reservations can evict idle entries. A return counter periodically frees an unused entry. A reused encoder
must match the codec, wrapper, level and window. Each active response has exclusive use of its encoder.

When the client of a compressed or unpacked response has gone, or has taken nothing for `send_timeout`, the
module gives back the memory of its compressor or decompressor, and the share of `autocompress_memory`,
within about a second. That is so also while nginx goes on reading the upstream for `proxy_cache` or
`proxy_store`, and the stored copy stays complete. There are two cases where the module cannot know that the
client has left, because nginx itself does not know and keeps its own buffers and the upstream connection:

- Over HTTP/1, with `proxy_store` or with `proxy_ignore_client_abort on`, nginx does not watch the client
  connection. A client that closes without a sound is noticed only when the next send to it fails.
- Over HTTP/1, a page that waits for an included part has nginx watch the client through the part that it is busy
  with. A proxied part does that, unless `proxy_store` or `proxy_ignore_client_abort on` is set for it. Where
  nginx does not watch, the client is noticed at the next output.

The body filter feeds at most 64 KiB of input per encoder call. After 16 KiB of combined input and output progress in an event-loop turn, slice timing starts. After about 1 ms of timed work the filter can
yield to nginx's event loop, and goes on in its next round with an event of its own. nginx's write event would not do: while an
upstream waits, nginx may not call the filters on it. A codec call already underway runs to completion. The
`gzip_no_buffer` path suppresses the pause on a live upstream event pipe. In an earlier test with 16 MiB
bodies, the largest observed wait for a small request went from 148 ms to 10 ms for the default gzip case.
The observed wait depends on the workload and test setup.

The response filters catch Rust unwinding panics and report a request error. Codec allocation failures are
tested, and the build requires Brotli's cleanup-on-OOM configuration. The module checks for progress and stops
processing a body after a filter failure. After an error the encoder and its reservation are given back at
once, also when nginx reads the rest of the response for its cache; after a panic, when the request ends. If
headers have already gone out, an encoder failure can terminate the response. Some allocations outside the
codec can still exhaust the worker's memory.

Three codec details matter when changing the loop. zlib-ng uses a small intermediate buffer when flush output
has very little room. Brotli checks for a latent allocation error with an empty follow-up call before reporting
completion. Zstd receives a pledged length only when the filter can establish it. A transformation such as SSI
can invalidate a length from the response headers.

#### Brotli levels 10 and 11

Only `brotli_comp_level 10` and `11` give these levels (`dcb` runs a level of 11 as 10). The automatic mode
never uses them. Use them only for content that you trust.

**Memory.** For a part of each compression step they need much more memory than the response keeps between steps,
and the longer the body, the more. A worker does one step at a time, so this temporary part counts once in each
worker, for the response that needs most of it, not once for each response. A level is used only if the whole
need fits in what is left of `autocompress_memory`, so the announced length (`Content-Length`) of the body
matters. With the default 512 KiB window and nothing else using the default budget of 64 MiB:

| level | longest body that gets it |
| --- | --- |
| 10 | 32,510 bytes |
| 11 | 16,384 bytes |

A longer body, and a body of unknown length, gets a lower level. Other responses that use the budget can lower
these limits. A different configured window can also change them. With the default window and a budget below
about 40 MB, no body of 530 bytes or more gets level 10 or 11.

**Time.** A crafted body can make the compressor at these levels very slow. A worker compresses in one call at a
time and serves nothing else until that call returns. These times are for the compressor alone, not for a running
server, on a shared and loaded host, for bodies made to be slow:

| bytes | level 10 | level 11 |
| --- | --- | --- |
| 8,192 | 0.06 s | 0.04 s |
| 32,511 | 0.81 s | 0.41 s |
| 65,536 | 2.9 s | 0.83 s |
| 131,072 | 9.4 s | 2.7 s |
| 262,000 | 24 to 27 s | 5.6 to 5.7 s |
| 524,288 | 54 to 63 s | 12 to 13 s |

The longest single call was 27 s at level 10 and 5.7 s at level 11 for 262,000 bytes, and 33 s and 6.7 s for
524,288 bytes. The figures for these two sizes were taken with a window of 256 KiB at a host load of 4 to 6,
where ordinary JSON of the same size took 0.1 to 0.2 s at level 10 and 0.3 to 0.6 s at level 11. Level 9 took at
most 0.016 s on the crafted bodies up to 131,072 bytes. Not measured: a running server, `dcb`, other windows for
the two largest sizes, and larger bodies.

With the default window and an otherwise unused default budget of 64 MiB, the limits above keep the bodies short,
but a crafted body of 32,511 bytes, one byte more than level 10 takes, needed about 0.8 s at level 10. There is
no separate limit on CPU time for these levels. A higher `autocompress_memory` lets longer bodies reach them and
so raises this risk. A smaller `brotli_window` can also let a longer known-length body reach these levels.

### Ready-made files

Use the static directives to select sidecars that already exist next to the files nginx would serve. This is a
fragment for a `server` block. The third line inside the location requires the server's own gzip static module.

```nginx
location /assets/ {
    zstd_static on;
    brotli_static on;
    gzip_static on;
}
```

The handler considers `.zst`, `.br` and, with nginx's `gzip_static` enabled, `.gz`. Use a single owner
for the Brotli and zstd static directive names. A separately loaded static module can claim those names first. For acceptable
files it uses client weights, with ties in that order. It tries the next candidate when a file is absent or
skipped, then lets the normal response path run. Static `on` requires acceptance of the coding. `always` can
serve a file to a client that did not accept it when no acceptable file wins. Both static directives default
to `off`. Use `brotli_static` and `zstd_static` in `http`, `server` or `location`.
[nginx gzip static documentation](https://nginx.org/en/docs/http/ngx_http_gzip_static_module.html#gzip_static)

No static handler is installed unless one of the module's two static directives enables it somewhere. Configuring
dynamic compression, bypass or the BREACH guard controls the dynamic filter. Static selection uses the static
switches. With `gzip_static on`, the selector checks nginx's gzip request rules for `.gz` files. With
`gzip_static always`, it skips that check even when the client accepts gzip. In an automatic location
with no explicit `gzip_proxied`, requests with `Via` are eligible for `gzip_static on`. Explicit
`gzip_proxied` settings still apply. [nginx gzip proxy policy](https://nginx.org/en/docs/http/ngx_http_gzip_module.html#gzip_proxied)

The zstd check reads the header of the first data frame after at most four skippable frames. It skips a file
when it detects a window over 8 MiB, a nonzero dictionary ID, or an invalid first frame header. That check
cannot detect a dictionary whose ID was omitted. It does not validate the compressed payload or the headers of
later data frames in a concatenated file. Prepare and validate the sidecars when publishing them.
[HTTP zstd window sizing](https://www.rfc-editor.org/rfc/rfc9659.html#section-3)

#### Writing the sidecars at deploy time

`tools/precompress.py` writes `.br`, `.zst` and `.gz` files for every regular file of a tree. It needs
Python 3.11 or later and the `brotli`, `zstd` and `gzip` programs.

```sh
tools/precompress.py /srv/www/assets
tools/precompress.py --check /srv/www/assets
```

Point it at a tree of static assets only. Every regular file is a source, and the location rules that
guard a script or a hidden file by its name may not match the name of its sidecar: nginx would then send
what that file holds.

The levels are Brotli 11 with a 4 MiB window, zstd 19 on one thread and gzip 9. The same input and the
same program versions give the same bytes. Each sidecar takes the modification time, the permission bits
and the POSIX access control list of its source, and the group where the group bits differ from those
for others. Run as root, the command also gives each one the owner of the source. Another user cannot,
so the sidecars of a source that only its owner may read are then readable to the deploying user alone.
Each sidecar is decoded and compared with the source, and then replaces the old one by a rename. A
variant that is not smaller than the source gets no file. Names that end in `.br`, `.zst` or `.gz` are
never treated as sources. Symlinks in the tree are not followed. If a source is a symlink, it gets no
sidecars.

`.precompress.json` in the tree records the source, encoder and sidecar hashes. A sidecar is the command's
own only while its bytes match that record. The command never replaces or removes any other sidecar. It
reports one that does not decode to its source. Keep the record with the tree, or the sidecars count as
somebody else's. It lists file names, so only its owner can read it. If nginx runs as that user, deny
access to it, or keep it elsewhere with `--manifest PATH`. The command refuses a record that belongs to
neither the running user nor root: run it as the same user every time.

Use one manifest for each tree. A run that is killed can leave `.precompress.<hex>.tmp` files: the next
run reports them, and you can remove them. Do not change the tree during a run: the command reports a
source or sidecar that it sees changed, but its lock does not hold off other programs.

`--check` writes nothing. In either mode, exit status 1 means that a sidecar is stale or missing, and 2
means that the command could not do its work. Run one command at a time on a tree.

### Configuration

#### Adaptive recipe

Set the module path for the server build and the document root for your site. The child location uses the
module's gzip replacement with nginx's gzip configuration. The inline MIME map is a small example; use your
site's complete `mime.types` map for other file types. Adaptive defaults include HTML, CSS and JavaScript.

```nginx
load_module /path/to/libngx_http_autocompress_filter_module.so;
events {}
http {
    types {
        text/html html;
        text/css css;
        text/javascript js;
    }
    autocompress on;
    autocompress_codings all;
    server {
        listen 127.0.0.1:8080;
        root /srv/www;
        location /gzip-compat/ {
            autocompress off;
            gzip on;
            gzip_comp_level 2;
        }
    }
}
```

#### Adaptive directives

| Directive | Where and what it changes |
| --- | --- |
| `autocompress` | `http`, `server`, `location`, or `if` in a location. `on` enables adaptive selection. `off` returns the location to its independently enabled gzip, Brotli and zstd filters. |
| `autocompress_codings` | `http`, `server` or `location`. Selects dynamic codings in adaptive mode. An unset child inherits its parent's selection. |
| `autocompress_prefer` | `http`, `server` or `location`. `smaller`, `balanced` or `faster`. The default is `balanced`. |
| `autocompress_bypass` | `http`, `server` or `location`. A predicate with a value other than empty or `0` bypasses automatic compression. |
| `autocompress_upstream_hint` | `http`, `server` or `location`. `on` or `off`, default `off`. The upstream of the location may ask for low latency or for a plain response, see below. |
| `autocompress_memory` | `http` only. Sets the per-worker admission budget of encoders, and of the decoders of `autocompress_decompress`. It also decides how long a body can be for [Brotli levels 10 and 11](#brotli-levels-10-and-11). |
| `autocompress_cpu_budget` | `http` or `server`. A [CPU budget](#a-cpu-budget-for-each-server) for each server: `1%` to `100%` of a CPU per worker, or `off`, the default. |
| `autocompress_breach_guard` | `http`, `server`, `location`, or `if` in a location. Defaults to on in automatic mode and off in the legacy modes. |
| `autocompress_decompress` | `http`, `server` or `location`. Off by default. Unpacks a br or zstd response for a client that does not accept that coding. |
| `autocompress_test` | Test builds only, via the `test-directive` feature. Forces settings for repeatable tests. |

An unset directive at `http` scope has the same effect as `all`. This enables every built-in coding,
with plain codings in `zstd br gzip deflate` order and `dcz` and `dcb` for eligible requests. Start with `all`
and append exclusions such as `all -br -dcz`. An exclusion may name an encoder absent from the build.
A positive allowlist keeps its configured order for near-ties among the plain codings. For compatibility,
`zstd` in an allowlist also permits `dcz` unless the list includes `-dcz`. A positive `dcz` can appear
on its own or with other codings. Eligible `dcz` keeps its existing priority when it ties the highest
client weight among the offered codings. `all -zstd` allows `dcz` and `dcb`, while `all -zstd -dcz`
omits zstd, `dcz` and `dcb`. `all -br`, `all -dcz` and `all -dcb` each leave `dcb` out. An allowlist
offers `dcb` only if it names it, and `-dcb` is accepted only after `all`. See
[Brotli with a shared dictionary](#brotli-with-a-shared-dictionary-dcb).
Unknown names, duplicate or conflicting switches, and positive names after `all` are configuration errors.

An explicit child `all` replaces its inherited coding list. Build availability,
legacy opt-outs, `autocompress_bypass`, and request and response eligibility
still apply. If no static handler serves an accepted sidecar, a client that
accepts only an excluded coding and permits identity gets a plain response. With
`autocompress off`, the legacy filters follow their own settings. The `*_static`
directives continue to select precompressed files independently.

#### Compatibility with nginx, Brotli and zstd settings

The filter selects one of four modes. `Off` passes through. `Gzip` uses nginx's gzip rules when gzip is the
only enabled filter the module takes over. `Old` applies per-coding eligibility and settings when a legacy
Brotli or zstd filter is enabled through this module. `On` uses the adaptive selector. The compatibility
module leaves an old filter's coding, directives and variables with that filter if it is loaded separately.
The startup log identifies it.

In automatic mode, a child `gzip off` excludes all dynamic codings handled here. A child `brotli off`
excludes `br` and `dcb`, and a child `zstd off` excludes plain zstd and `dcz` but not `dcb`. A same-block
`autocompress on` takes precedence over a legacy
`off`. See `test_legacy.py` for inheritance, re-enabling in a deeper
location and coexistence. With `autocompress off` the legacy switches can still enable compression.

An applied configuration disables the built-in gzip and recognized standalone Brotli and Zstd dynamic
filters where `autocompress on` applies. The error log records a `notice` for each filter that was
enabled in at least one of those contexts. It appears once at startup and once per applied reload.
A suppressed Brotli filter produces this line.

```text
autocompress: ngx_http_brotli_filter_module dynamic compression is disabled where autocompress on applies
```

The notice covers only dynamic compression in those contexts. The legacy filters can still serve other
locations and static sidecar selection continues as configured. Absent filters, filters that remain
enabled only outside automatic mode, and configuration tests (`nginx -t`) produce no suppression notice.

The built-in minimum for a known body is 256 bytes. The shortest explicitly configured `gzip_min_length`,
`brotli_min_length` or `zstd_min_length` replaces that default. The built-in type list includes HTML, CSS,
JavaScript, WebAssembly, uncompressed fonts and subtypes ending in `+json` or `+xml`. Of the image, audio
and video types, the built-in list includes only SVG. It also omits ZIP, WOFF2 and `text/event-stream`.
Explicit `gzip_types`, `brotli_types` and `zstd_types` can add types. A known body larger than
`zstd_max_length` removes zstd and `dcz` as candidates, not `dcb`. An
unknown-length body that starts compression is allowed to finish. `zstd_bypass` applies to all codings in
automatic mode and to zstd and `dcz` in legacy mode, not to `dcb`. `zstd_bypass_vary` can name a single field for a header-dependent
bypass. In automatic mode nginx's `gzip_http_version`, `gzip_disable` and explicit `gzip_proxied` also
apply to all offered codings.

The configuration checks native `$http_*`, `$cookie_*` and `$content_type` references in `zstd_bypass`
and in any `autocompress_bypass` sharing the legacy Vary policy. Dedicated header variables use their
canonical field. Generic header variables can also match underscore spellings when a server on the
same listener accepts them. If the named field leaves a direct dependency
uncovered, nginx warns at startup and the module emits `Vary: *` on affected responses, including plain
responses. A stored response with that wildcard fails cache selection without validation. Operators
set the cache policy for standalone `autocompress_bypass`, `map` results, custom variables and other
derived inputs such as `$host` or `$content_length`.
[HTTP Semantics, Vary](https://www.rfc-editor.org/rfc/rfc9110.html#section-12.5.5) and
[HTTP Caching, cache key selection](https://www.rfc-editor.org/rfc/rfc9111.html#section-4.1).

Here are the compatibility directives and the parts of their behavior that matter when moving a configuration.

| Directives | What the module does |
| --- | --- |
| `brotli`, `brotli_types`, `brotli_min_length` | Enable and define eligibility for legacy Brotli. |
| `brotli_comp_level`, `brotli_window`, `brotli_buffers` | Apply level and window in legacy mode. `brotli_buffers` is accepted for compatibility and has no effect on legacy output buffering. Read [Brotli levels 10 and 11](#brotli-levels-10-and-11) before you set 10 or 11. |
| `zstd`, `zstd_types`, `zstd_min_length`, `zstd_max_length`, `zstd_bypass`, `zstd_bypass_vary` | Enable and define eligibility and client-dependent bypass for legacy zstd. |
| `zstd_comp_level`, `zstd_window_log`, `zstd_long`, `zstd_target_cblock_size` | For legacy zstd, level 0 means the default level 3. Parsed values can be wider than runtime values. Runtime clamps levels to -7 through 19 and window size to 8 MiB. The long-distance and target block options have no effect. |
| `zstd_buffers`, `zstd_buffers_unsafe`, `zstd_max_cctx_memory` | Buffer settings and a context limit for legacy zstd. The budget can force a lower level or another coding. |
| `zstd_dict_file`, `zstd_dict_file_unsafe`, `zstd_dict_strict_path`, `zstd_dcz_dict_file`, `zstd_dcz_dict_trust_hashes`, `zstd_dcz_assume_secure_transport` | Configure dynamic dictionary compression; see [dictionaries](#dictionaries) and the [operator guide](../README.md#dictionaries). |
| `zstd_static_dict_bypass` | When enabled, this module skips the zstd and Brotli sidecars for an eligible dictionary request. A `gzip_static` sidecar follows the gzip selection rules described above, including the automatic-mode `Via` exception. |

Explicit tuning settings from the recognized list are ignored in automatic mode and reported together at
startup. Some names such as `gzip_vary` and `brotli_buffers` have their own compatibility semantics.
In gzip-only mode, nginx presents its explicit level 1 the same way it presents the default. The module uses
zlib-ng level 1 when it knows before starting compression that the body is at most 1 KiB. Otherwise it uses level 2.
On nginx builds that provide `gzip_hash` and `postpone_gzipping`, existing
configurations can still use those directives. They have no effect on the
module's gzip compression or buffering.

#### Hints from a trusted upstream

`autocompress_upstream_hint on;` says that the upstream of this location is trusted to set one response
header, `X-Autocompress-Hint`, with one of two values, in any letter case:

| Value | Effect |
| --- | --- |
| `low-latency` | The cheapest level of the coding that the client likes best, and a flush of the compressor whenever nginx has passed on all the data that it has. |
| `bypass` | The response stays plain, with the reason `upstream-hint`. If the client refuses the plain body (`identity;q=0`), the hint counts for nothing. |

```nginx
location /api/ {
    autocompress_upstream_hint on;
    proxy_pass http://127.0.0.1:8080;
}
```

With the option on, every header of that name is taken out of the response, also where it does not
count, for example with `autocompress off`. With the option off, the header is not read and passes
unchanged. The hint counts only if

- `autocompress on` holds for the location,
- exactly one such header would be sent, with one of the two values, and
- nginx copied it from the upstream of this request (proxy, FastCGI, uwsgi, SCGI or gRPC). A header
  from `add_header`, a static file or another module does not count, nor does one whose name or value
  another module has replaced or cut off. `proxy_hide_header` and its kin take the header away before
  this module sees it, and then there is no hint.

A hint cannot turn compression on. The status, `no-transform`, digest, length, type and q-value rules,
`autocompress_bypass`, the BREACH guard and the Cache Turbo policy are applied first and keep their own
reasons. A response that must never be compressed should send `Cache-Control: no-transform`, which does
not depend on this option. A `HEAD` and a 304 of nginx are treated as the `GET` would be. A 304 of the
upstream passes as it is. The header is also taken out of a 103 that nginx passes on with `early_hints`,
where it is no hint for the response that follows. Trailers are left alone. The hint of a subrequest,
such as an SSI include, says nothing for the page.

nginx's own caches (`proxy_cache` and its kin) store the header as the upstream sent it, so a hit answers
as the miss did, and the client never sees the header. A cache key zone that two locations with different
upstreams share also shares that trust.

With buffering on, nginx passes the data on when a proxy buffer is full or the upstream ends. An upstream
that sends less than that at a time and wants it delivered at once also has to send
`X-Accel-Buffering: no`, or the location needs `proxy_buffering off`. A `low-latency` response is logged
with the last load step in `$autocompress_step`, and the dashboard counts it as such.

#### Logs and the BREACH guard

The module provides `$autocompress_coding`, `$autocompress_level`, `$autocompress_ratio`,
`$autocompress_bytes_in`, `$autocompress_bytes_out`, `$autocompress_reason`, `$autocompress_accept`,
`$autocompress_step` and `$autocompress_cpu_budget`. The last is `cheaper` when the server's CPU budget asked
for a higher step than the load did, `plain` when it left the body unencoded, and unavailable otherwise. Log
coding, level and step together. A plain response can have a `reason` such as `client`, `bypass`, `guard`,
`upstream-hint`, `cpu-budget` or `memory`. A bodyless `HEAD` can advertise compression headers without
reporting encoder facts. Legacy variables include `$gzip_ratio`, `$brotli_ratio`, `$zstd_ratio`, `$zstd_bytes_in` and
`$zstd_bytes_out`; dictionary variables include `$zstd_dcz_dicts_hashed` and `$zstd_dcz_dict_hit`.

For example, define this format in `http` and select it with `access_log`:

```nginx
# Autocompress JSON access log format
log_format autocompress_json escape=json
    '{"coding":"$autocompress_coding",'
    '"level":"$autocompress_level",'
    '"step":"$autocompress_step",'
    '"bytes_in":"$autocompress_bytes_in",'
    '"bytes_out":"$autocompress_bytes_out",'
    '"reason":"$autocompress_reason"}';
```

All values are JSON strings. With `escape=json`, nginx writes an unavailable
variable as an empty string. A `HEAD` response can advertise a coding without
running an encoder, so its encoder fields are empty. Select the format on an
access log, for example
`access_log /var/log/nginx/autocompress.json autocompress_json;`.

The guard defaults to on in adaptive mode and off in legacy modes. It suppresses dynamic compression for a
request with `Cookie` or `Authorization` unless exactly one `Sec-Fetch-Site` field has the exact value
`same-origin` or `none`. It uses the main request's headers and applies to the codings the module handles,
including suppression of nginx's built-in gzip for that response.

The guard has no inspection of application secrets. It leaves ready-made files, already encoded upstream
responses, and responses already compressed by a separately loaded filter unchanged. Consider these paths
when you configure a sensitive route. See [the configuration guide](../README.md#secrets-in-compressed-pages)
for the operator examples and what the guard covers.

##### Dashboard

`dashboard/autocompress.json` is a Grafana dashboard over these logs. It shows for each virtual host
the codings, the measured bytes in and out, the savings, the bypassed and memory-fallback responses and
the load steps. It reads an SQLite database with the
[SQLite datasource plugin](https://grafana.com/grafana/plugins/frser-sqlite-datasource/), and
`tools/log-to-sqlite.py` (Python 3.11 or newer, standard library only) makes that database from the logs.
The module itself needs nothing of this.

The dashboard needs two fields more than the format above: the time and the virtual host. Use
`$server_name`, which is the first name in the configuration. `$host` comes from the request, so a
client could make up any number of them.

```nginx
# Autocompress dashboard log format
log_format autocompress_dashboard escape=json
    '{"time":"$msec",'
    '"vhost":"$server_name",'
    '"coding":"$autocompress_coding",'
    '"level":"$autocompress_level",'
    '"step":"$autocompress_step",'
    '"bytes_in":"$autocompress_bytes_in",'
    '"bytes_out":"$autocompress_bytes_out",'
    '"reason":"$autocompress_reason"}';
```

1. Define the format in `http` and add, in `http` or in each server,
   `access_log /var/log/nginx/compression.json autocompress_dashboard;`. An `access_log` in a block
   replaces the ones of the blocks around it, so keep your other logs there.
2. Build the database, and run this again from cron or a timer for fresh figures:

   ```sh
   mkdir -p /var/lib/autocompress
   tools/log-to-sqlite.py /var/lib/autocompress/compression.db /var/log/nginx/compression.json*
   ```

3. In Grafana install the plugin (`grafana-cli plugins install frser-sqlite-datasource`), add a SQLite
   datasource with the path of the database, and import `dashboard/autocompress.json` with that
   datasource. The `grafana` user must be able to read the file and its directory.

Each run builds the database anew from the files given, so the history is as long as the logs that you
keep, and a run takes longer the more there are. A log rotation during a run can make that run miss or
double count lines, until the next one. Files that end in `.gz` are read too. A line that is
not of the format is skipped and counted on the dashboard. If there are lines and none is of the format,
the old database stays and the command exits with 1. Logs without any line give an empty database. A new
database gets mode 0644 less the umask. One that is there keeps its owner, group, mode and ACL. If the user
who runs the command cannot give the new file that owner and group, the command fails and the old database
stays. So it does when the first argument is a file that is not an SQLite database, also an empty one. Only the eight fields above are used; the level is not
stored.

What the figures mean:

- **Measured** responses are those with both byte counters. Bytes and savings cover these only. A
  `HEAD`, a plain response and any other response without counters is counted as a response, and its
  bytes are unavailable, not zero.
- **Savings** are 1 minus the sum of bytes out over the sum of bytes in, so large responses weigh more
  than small ones. It is negative when encoding made the responses larger.
- **Codings** shows `none recorded` for a response without a coding in the log: a plain one or a `HEAD`.
- **Bypass** counts the reason `bypass`, **memory fallback** the reason `memory`: a plain response
  because no encoder fit the memory budget. A lighter level or coding that was taken for the same reason
  is not logged as such.

To try it without a server, load `dashboard/sample.jsonl` and set the time range of the dashboard to
1 December 2026. It has 16 usable lines and 2 bad ones:

| Virtual host | Responses | Measured | Bytes in | Bytes out | Savings | Bypass | Memory fallback | Load steps |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `a.example` | 7 | 3 | 10100 | 4830 | 52.2% | 2 | 1 | step 1: 2, step 3: 1 |
| `b.example` | 8 | 3 | 80200 | 11260 | 86.0% | 1 | 2 | step 2: 2, step 5: 1 |
| `c.example` | 1 | 0 | unavailable | unavailable | unavailable | 0 | 0 | none |

#### Configuration report

`AUTOCOMPRESS_REPORT=1 nginx -t` prints what holds in each server, location, `if` and `limit_except` block,
after inheritance and after all modules have merged their settings. It writes one JSON object on each line of
stdout, in the order of the configuration; the usual messages of `nginx -t` stay on stderr. Use `-t`: with
`-T`, nginx also writes the configuration to stdout. An empty value or `0` means no report, and a start or a
reload never prints one. A configuration that nginx refuses gets no report. A module whose `init_module` runs
after this one can still fail the test after the report was printed, so read the exit status too. If the report
cannot be written, the test fails. Keep stdout open: if it is closed, nginx can give its descriptor to a file
that it opens, such as the error log, and the report goes there.

The report does not have the values of `autocompress_bypass` or `zstd_bypass`, the names of bypass headers,
dictionary paths or hashes, or type lists. It does have server names, location names and configuration file
paths as written. A location name can hold a token or another secret; check the output before you share it.

| Field | Meaning |
| --- | --- |
| `report` | Format version, `1`. |
| `server` | The server name, `""` if it has none. |
| `at` | File and line of the `server` block, as `file:line`. |
| `location` | The location name, `null` for the server itself and an `if` directly in it. |
| `match` | `prefix`, `exact`, `no-regex` (`^~`), `regex`, `named`, `variable` (`location $name`) or `null`. |
| `block` | `server`, `location`, `if` or `limit_except`. |
| `mode` | `off`, `gzip` (only gzip is on), `legacy` (the old Brotli or zstd settings) or `automatic`. |
| `switches` | For `autocompress`, `gzip`, `brotli` and `zstd`: `["on" or "off", origin]`, where the origin is `here`, `above` or `default`. `null` if another module has the directive. |
| `codings` | The codings that this module can give a response here while it is sent: first `dcz` and `dcb`, in the order that the location prefers, then the others in order of preference. Not those of a standalone filter, which is `active` in `filters`, nor those of ready-made files, see `static`. |
| `codings_from` | Origin of `autocompress_codings` in automatic mode, else `null`. |
| `excluded` | For each coding that is not in `codings`, one reason: `gzip-off`, `brotli-off`, `zstd-off`, `not-built`, `other-module`, `not-listed`, `no-dictionary` or `not-enabled`. `no-dictionary` means that the location has none, or for `dcb` none that Brotli could prepare. `dcz` has the reasons of zstd and `dcb` those of Brotli; `dcb` is also `not-built` without zstd, and with the old settings it needs both of them on. |
| `static` | `gzip`, `br` and `zstd` say `off`, `on` or `always`; `dictionary_bypass` is `true` or `false`. If a static module that is loaded before this one has the directive, they say `other-module` and `null`: the report does not know what that module does here, and `depends_on_request` leaves it out. |
| `filters` | For `gzip`, `brotli` and `zstd`: `suppressed` (on, but `autocompress on` takes over), `replaced` (gzip is on and this module does it), `active` (the standalone filter runs), `off`, `unrecognized` or `absent`. |
| `decompress` | `autocompress_decompress`: `["on" or "off", origin]`, as in `switches`. |
| `depends_on_request` | What a request or the state of the worker can change here, see below. |

The words in `depends_on_request` are `status`, `type`, `length`, `headers` (headers of the response),
`accept-encoding`, `bypass`, `breach-guard`, `gzip-conditions` (`gzip_http_version`, `gzip_proxied` and
`gzip_disable`), `cache-turbo`, `memory` (`autocompress_memory`), `load`, `upstream-hint` (automatic mode in a
location with [`autocompress_upstream_hint on`](#hints-from-a-trusted-upstream)), `cpu-budget` (automatic mode
in a server with [`autocompress_cpu_budget`](#a-cpu-budget-for-each-server)), `dictionary` (the client's
`Available-Dictionary`) and `block` (whether nginx takes this `if` or `limit_except` block at all). The list
names what can change the response; it does not say which value a given request gets. Use the log variables
for that.

#### Cache Turbo

Automatic mode discovers Cache Turbo's internal request variables when both integrated modules are
loaded. The cache captures identity before the compressor runs and remembers the eligibility of each
stored response. On a hit, AutoCompress negotiates again for the current client. The conditional 304
uses the original media type and length so its `Vary` and `ETag` match the selected response.

Cache Turbo can veto compression for a bypass, an uncaptured response, a cookie-keyed variant or an
entry without eligibility evidence. The normal header and BREACH guards still apply. The compression
log reason is `cache-policy` when the cache policy prevents an otherwise eligible coding. Locations
with no Cache Turbo configuration follow the standard standalone rules.

Cache Turbo stores the response before this module sees it, so it keeps a header
`X-Autocompress-Hint` too. On a hit there is no upstream, so the hint does not count: the header is taken
out and the configured policy applies, while the miss followed the hint. To keep responses with a hint
out of the cache, add

```nginx
cache_turbo_no_store $upstream_http_x_autocompress_hint;
```

Startup and each successful reload log one notice if the Cache Turbo
compression policy is detected and at least one effective automatic
location has `autocompress_breach_guard` enabled. The notice also covers locations
that inherit the guard or use its default setting.

Configuration contract for a recipe that uses both modules:

- Load both as dynamic modules. Either `load_module` order works: AutoCompress
  places itself below Cache Turbo, which therefore stores the identity body. A
  build that places Cache Turbo below AutoCompress is not supported, because a
  MISS then stays plain while the HIT is compressed.
- Set `autocompress on;` for the cached locations and keep one Cache Turbo entry
  per public object. Do not add `Accept-Encoding` or `Available-Dictionary` to
  the cache key.
- Keep the upstream on identity, with `proxy_set_header Accept-Encoding "";`.
  A response that arrives encoded passes through unchanged, also to clients
  that did not ask for that coding, and Cache Turbo does not store it.
- Use `cache_turbo off;`, the bypass and no-store predicates, or
  `Cache-Control: private`, `no-store` or `no-transform` for responses that
  have to stay plain.
- Dictionary clients need the usual `zstd_dcz_dict_file` settings. The cache
  still holds the identity body.

`ci/run.sh cache_turbo` tests this with Cache Turbo
[`a6b4d25b`](https://github.com/myguard-labs/nginx-cache-turbo-module/commit/a6b4d25b06c11f8ca64c8b4bffe695b8e295a34a)
(the pin in `ci/tools/build-filter.sh`) and one server, nginx mainline unless `NGINX` names
another. CI Deep runs it on nginx mainline, stable and oldest, and on Angie, in the versions of
`.github/versions.env`. The quick checks of a pull request leave it out.

#### Unpacking br and zstd

`autocompress_decompress on;` puts a second filter of this module next to nginx's `gunzip`: after the caches,
the header rules and `gunzip`, and before `sub_filter`, SSI and the compressor. Without a location that has it
on, the filter is not in the chain. It takes a proxied or static response with one `Content-Encoding`, `br` or
`zstd`, that the build can unpack.

| Request | What it gets |
| --- | --- |
| The client accepts the coding, with any weight but 0 | The bytes and headers as they came, and `Vary: Accept-Encoding`. |
| The client does not accept it | The plain body, or that body in another coding if `autocompress on` or `gzip on` chooses one. No `Content-Length` or `Accept-Ranges`, a weak `ETag`, and `Vary: Accept-Encoding`. |
| A subrequest, such as an SSI include | The plain body, whatever the client accepts: the page around it has a coding of its own. |

A 304 that nginx makes, for example of a page in `proxy_cache`, has the `Vary` and `ETag` of its 200. The
filter leaves alone a 204, a 206, a 304 of the upstream, an empty body, a part of a `slice` response, a
response with several codings, and one with `no-transform` or a digest header. As a part of an SSI page, such
a response brings its packed bytes into the page, as it does without this directive. `bypass` of the
[hint from a trusted upstream](#hints-from-a-trusted-upstream) is about compression only: the response is
unpacked all the same for a client that does not accept its coding. The time to unpack does not count for
`autocompress_cpu_budget`. A decoder reserves the most that its format can take, about 15 MiB for br and 8 MiB
for zstd, from `autocompress_memory` before the header goes out. Without room for that the response goes on as
it came, with its `Content-Encoding`, and the error log has a warning. A subrequest cannot do that, because
the page around it does not have that header: the page is cut off there, like one with a bad body. A `HEAD`
and a 304 of nginx reserve nothing, but have the headers of a `GET` at that moment, with or without room. Once the
window of the body is known, the decoder counts for its real size. In zstd a later frame can have a larger
window than the first. If there is no room for that, the response is cut off, so many that were small when
they began cannot grow past the limit together.

The headers are out before the body is read, so a bad body can only be cut off. The error log says
`cannot unpack the response` and the reason, and the client never gets the end of the body: no last chunk in
HTTP/1.1, a stream reset in HTTP/2 and HTTP/3. Over HTTP/2, nginx by itself would keep that reset back until
something else is sent on the connection; the module makes it go out as soon as nginx has ended the request.
If nginx reads the rest of the response for its cache, it ends the request only after that.

#### pagespeed

This module and pagespeed can be loaded in either order. pagespeed puts handlers of its own in front of
nginx's for `gzip`, `gzip_types`, `gzip_http_version`, `gzip_vary` and `gzip_proxied`. The values still go
where nginx keeps them, and this module reads them there.

- With `pagespeed on` and no gzip directive, pagespeed turns gzip on itself. An explicit gzip directive makes
  it take that back. Either way this module compresses, not nginx's gzip filter.
- Put `pagespeed on` after the gzip directives. When it came before them, `gzip_http_version 1.0` with
  `gzip_proxied any` had no effect for HTTP/1.0 clients behind a proxy. That is so without this module too.
- pagespeed compresses some of its optimized CSS and JavaScript itself, also with `gzip off`. This module
  passes those responses on as they are.

At startup this module checks that an entry with a foreign handler still looks like nginx's directive: its
name, level, arguments and extra data, and the place and first value of its setting. Otherwise nginx refuses
to start. The check cannot see what the foreign handler does: one that stores something other than its entry
says is not detected.

`test_gzip_handlers.py` tests this with a small stand-in for pagespeed. pagespeed itself is not in the tests;
it was checked once by hand, with the module of nginx 1.31.11 from deb.myguard.nl on Debian trixie.

#### Dictionaries

`zstd_dcz_dict_file` configures a dictionary for eligible clients that offer `dcz` and identify it. The
module requires secure transport unless `zstd_dcz_assume_secure_transport` is explicitly enabled for a trusted
TLS-terminating proxy. Separately from module configuration, publish the dictionary with the
`Use-As-Dictionary` header on that dictionary's HTTP response. Request selection
also varies with `Available-Dictionary` and `Sec-Fetch-Site`; preserve these fields in cache keys.

For legacy zstd, `zstd_dict_file` requires `zstd_dict_file_unsafe on` and a pre-shared dictionary. The
`zstd_dict_strict_path` and `zstd_dcz_dict_trust_hashes` controls affect file loading and hash verification.
Files are read at configuration time and reloaded on nginx reload. Each must be a nonempty regular file no
larger than 10 MiB. Prepared dcz dictionaries share a 64 MiB limit, excluding their original bytes.
Dictionaries that do not fit remain usable but need more work per response. Enable strict paths before
loading dictionaries. By default supplied hashes are verified. Enable trusted hashes before loading dictionaries
with supplied hashes only when a trusted process has already verified them. Trusting a wrong hash can give
clients undecodable responses.
With `zstd_static_dict_bypass` enabled, a request that is eligible for `dcz` or `dcb` skips Brotli and zstd
sidecars; `gzip_static` can still serve a gzip sidecar under the gzip selection rules described above. If
adaptive coding switches disable both, dictionary bypass does not apply. The type and length of the
file do not count for this: a file too short for the dictionary coding skips the sidecars too. See the [operator guide](../README.md#dictionaries) and `test_dictionaries.py` for
configuration, request admission, reload and TLS cases.

##### Brotli with a shared dictionary (`dcb`)

The same `zstd_dcz_dict_file` dictionaries also serve `dcb`, the Brotli coding of RFC 9842. A client
gets it under the same conditions as `dcz`: it offers `dcb` by name (`*` does not count), names the
dictionary in one `Available-Dictionary` header, is allowed by `Sec-Fetch-Site`, arrives over secure
transport (or `zstd_dcz_assume_secure_transport` says so), and asks for the page itself rather than
a subrequest. The build must have both Brotli and zstd. Cache keys need the same fields as for
`dcz`, `Accept-Encoding` included.

Where `dcb` is offered:

- With `autocompress on` it is part of the default and of a bare `all`. `all -br`, `all -dcz` and
  `all -dcb` leave it out, so lists written before `dcb` keep their meaning. An allowlist offers it
  only if it names `dcb`, with or without `br`. To have `dcb` without plain Brotli or without `dcz`,
  use such an allowlist.
- Without `autocompress on` it needs both `brotli on` and `zstd on`: the dictionary directives are
  zstd's, so a location with only Brotli keeps its answers and its `Vary`. `brotli_types`,
  `brotli_min_length`, `brotli_comp_level` and `brotli_window` apply to it.
- `brotli off` in a child block takes out `br` and `dcb` and leaves `dcz`. `zstd off` with
  `autocompress on` in a child block takes out zstd and `dcz` and leaves `dcb`. An `off` in the
  same block as `autocompress on` does not count, so `autocompress on; zstd off;` still serves `dcz`.
- `zstd_max_length` does not stop `dcb`. `zstd_bypass` does not stop it either without
  `autocompress on`; with it, `zstd_bypass` stops every coding.

The client's weights go first. At equal weight a dictionary coding goes before a plain one, and `dcz`
before `dcb`, unless an allowlist names `dcb` before both `zstd` and `dcz`.

Brotli with a dictionary runs at levels 5 to 10: a lower configured or chosen level becomes 5, and
11 becomes 10 (see [Brotli levels 10 and 11](#brotli-levels-10-and-11)). A busy worker therefore still spends level 5 on `dcb`. The prepared Brotli
dictionaries have a 64 MiB limit of their own, next to the one for `dcz`, and the same file named in
two blocks counts twice. A dictionary that does not fit gives no `dcb` (nginx warns once at
configuration time); it still serves `dcz`.

`$autocompress_coding` shows `dcb`. `$zstd_dcz_dict_hit` reports `dcz` only and stays empty for a
`dcb` response. It goes by the request alone, not by the type or length of the response: without
`autocompress on`, a client that prefers `dcb` can get `dcz` for a page that only zstd's rules admit,
and the variable stays empty. `$autocompress_coding` tells what was sent. `$brotli_ratio` does not count the 36 bytes that start a `dcb` body.

##### Rolling out dictionary versions

Dictionaries are off until a `zstd_dcz_dict_file` line names one. The two recipes below put a
server with this module behind an nginx cache that terminates HTTPS. Both show the middle of a
rollout, with version 2 introduced and version 1 still served.

The cache does not compress and does not need the module, but it must be nginx 1.23.0 or later.
Older versions use only the last `Vary` line of a response, so they could send a compressed copy to a
client that cannot read it. The cache accepts HTTPS only, which is why the server behind it may say
`zstd_dcz_assume_secure_transport on;`. That server listens on loopback, so only programs on the same
machine can reach it. It treats every request from them as one that came over HTTPS. If you do not
trust every user of that machine, connect the two over a Unix socket instead, in a directory that
only the cache may enter.

```nginx
# Dictionary cache in front
proxy_cache_path /var/cache/nginx/dictionaries keys_zone=dictionaries:10m;

server {
    listen 443 ssl;
    server_name example.com;
    ssl_certificate /etc/nginx/tls/example.com.crt;
    ssl_certificate_key /etc/nginx/tls/example.com.key;

    location / {
        proxy_pass http://127.0.0.1:8081;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_cache dictionaries;
        add_header X-Cache-Status $upstream_cache_status;
    }
}
```

A cache in front needs these:

- **`Vary`.** Responses from a location with a dictionary carry
  `Vary: Accept-Encoding` and `Vary: Available-Dictionary, Sec-Fetch-Site`. nginx keeps a copy for
  each combination of those request headers, so never add `Vary` to `proxy_ignore_headers`.
- **`Available-Dictionary`.** Pass it, `Accept-Encoding` and `Sec-Fetch-Site` on to the server
  behind, which nginx does by default. A cache or CDN that does not honor `Vary` must have all
  three in its cache key, or must not cache these responses.
- **A key per version.** `Available-Dictionary` is the hash of the client's dictionary, so each
  version has its own copy. Give every dictionary and every release a URL of its own too, and never
  change the bytes behind a published one.

For recurring JSON, a dictionary is a file of typical response data. It is public: put no secrets
and nothing about a user in it. The `Link` header tells a client which dictionary to fetch, and
`Use-As-Dictionary` on that response tells it which requests to use it for.

```nginx
# Dictionary recipe: recurring JSON
server {
    listen 127.0.0.1:8081;

    autocompress on;
    zstd_dcz_assume_secure_transport on;

    location /api/ {
        zstd_dcz_dict_file /etc/nginx/dictionaries/api-v1.dict;
        zstd_dcz_dict_file /etc/nginx/dictionaries/api-v2.dict;
        add_header Link '</dictionaries/api-v2.dict>; rel="compression-dictionary"';
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Accept-Encoding "";
    }

    location = /dictionaries/api-v1.dict {
        alias /etc/nginx/dictionaries/api-v1.dict;
        add_header Use-As-Dictionary 'match="/api/*"';
        add_header Cache-Control "public, max-age=604800";
    }

    location = /dictionaries/api-v2.dict {
        alias /etc/nginx/dictionaries/api-v2.dict;
        add_header Use-As-Dictionary 'match="/api/*"';
        add_header Cache-Control "public, max-age=604800";
    }
}
```

The cache keeps an API response only as long as the application's own `Cache-Control` or `Expires`
allows. A response for one user must say `Cache-Control: private` or `no-store`: the default cache
key has no cookie and no `Authorization` in it, so another user would get the same copy. If a URL
has a public response too, that one can already be in the cache: add `proxy_cache_bypass` and
`proxy_no_cache` for requests with a session cookie or `Authorization`.

For versioned JavaScript and CSS, an earlier release is the dictionary for the next one. A
returning visitor already has that file, so there is nothing extra to download. Keep a copy of each
release that visitors may still have, and name it in the location of its file type.

```nginx
# Dictionary recipe: versioned JavaScript and CSS
server {
    listen 127.0.0.1:8081;
    root /var/www/example;

    autocompress on;
    zstd_dcz_assume_secure_transport on;

    location ~ ^/assets/app-[^/]*\.js$ {
        zstd_dcz_dict_file /etc/nginx/dictionaries/app-v1.js;
        zstd_dcz_dict_file /etc/nginx/dictionaries/app-v2.js;
        add_header Use-As-Dictionary 'match="/assets/app-*.js"';
        add_header Cache-Control "public, max-age=2592000";
    }

    location ~ ^/assets/app-[^/]*\.css$ {
        zstd_dcz_dict_file /etc/nginx/dictionaries/app-v1.css;
        zstd_dcz_dict_file /etc/nginx/dictionaries/app-v2.css;
        add_header Use-As-Dictionary 'match="/assets/app-*.css"';
        add_header Cache-Control "public, max-age=2592000";
    }
}
```

To introduce a new version:

1. Put the new file in the dictionary directory, separate from the public document root. Add its
   `zstd_dcz_dict_file` line beside the old ones, and for JSON its `location` under
   `/dictionaries/`. Run `nginx -t`, then reload, on every server behind the cache. Keep new
   JS and CSS files out of the public root during this step: the wildcard locations advertise
   any matching files that are already there, even before pages link to them.
2. Only after every encoder is ready, install the new JS and CSS files in the public root and
   update the pages, or point the JSON `Link` header at the new dictionary. Clients with the old,
   the new and no dictionary are all served.
3. For retained JS and CSS URLs, add exact locations that serve the old files without
   `Use-As-Dictionary`, as below, and reload while retaining the old encoder line. Keep an old
   version for at least the `max-age` of its response, counted from the last time it was offered.
   The cache in front can offer it after your change too, until its copies of the old `Link`
   header and of the old dictionary or release expire. After that interval, remove its encoder
   line and, for JSON, its `location`, and reload. Keep the exact asset locations in place.
   A client that still has the old dictionary gets the current codings after removal. Copies in
   the cache that were made with it stay correct for that client, so nothing has to be purged.

For example, when retiring version 1 while retaining its asset files, add these inside the server:

```nginx
# Retire versioned assets
location = /assets/app-v1.js {
    add_header Cache-Control "public, max-age=2592000";
}
location = /assets/app-v1.css {
    add_header Cache-Control "public, max-age=2592000";
}
```

Exact locations take precedence over the asset regex locations, so retained old files keep their
cache lifetime but no longer advertise a dictionary from the origin. Cached old responses can
continue to advertise it until they expire. Remove the corresponding exact location if that
version is offered as a dictionary again.

To roll back, point the `Link` header or the pages at the old version again, and reload. Leave both
lines in place: clients that already fetched the new one can still use it. The cache in front keeps
offering the new version until its copies with the new `Link` header or the new pages expire; to end
that at once, empty the cache or change `proxy_cache_key`. If the new version must not be used at
all, remove its encoder line and stop new origin offers before reloading. For retained JS and CSS
files, add exact locations without `Use-As-Dictionary` as above. For JSON, point the `Link` at the
old dictionary and remove or disable `Use-As-Dictionary` on the new dictionary's location. Reload,
then empty the cache or change `proxy_cache_key` for both cached offers and cached responses encoded
with the removed dictionary. Removing the encoder alone does not stop origin offers, and cached
responses can still offer the new version or be encoded with it.

### Build and platform limits

The module is a Rust shared object with the enabled encoders linked in and C helpers compiled against
`NGINX_BUILD_DIR`. Use the source and build options for the server that will load it, following the installation
guide. The server must include gzip. nginx 1.26.3 is the enforced nginx version floor and Rust 1.85 is the declared
Rust minimum. The matrix at the inspected revision pins nginx 1.31.11, 1.30.9 and 1.26.3, and Angie 1.12.7.
The available server-test evidence is amd64. Real arm64 and wider kernel coverage for the load reader are pending.
[Matrix inputs](../.github/versions.env), [nginx release downloads](https://nginx.org/en/download.html),
[Angie 1.12.7 release](https://en.angie.software/news/releases/angie-1-12-7/).

The build checks required compressor symbols and C options, including the Brotli OOM setting and `ZSTD_TRACE=0`.
`ci/tools/check-symbols.sh` checks the resulting exports, detected compressor imports and absence of the
test directive in the normal module. The `nginx-sys` and `ngx` dependencies are pinned for the Angie build.
See [build.rs](../build.rs), [Cargo.toml](../Cargo.toml) and the [compiler configuration](../.cargo/config.toml).
[nginx build options](https://nginx.org/en/docs/configure.html),
[Angie source builds](https://en.angie.software/angie/docs/installation/sourcebuild/).

## 3. How we know

### The tests

The process tests in `ci/t/harness.py` run a real server with isolated configuration and inspect the wire
response and logs. Unit tests in `ci/unit/` include the nginx-independent Rust sources. Each of these checks
establishes a particular behavior.

| Coverage | Tests |
| --- | --- |
| Content coding, headers, HTTP status, and conditional and bodyless responses | `test_autocompress.py`, `test_header.py`, `test_protocol.py` |
| Automatic choices across types, sizes, clients and protocols. Forced steps and a real load-and-recovery scenario | `test_automatic.py` |
| Configuration parsing and coexistence with stock gzip | `test_config.py`, `test_coexist.py` |
| Another module's handlers in front of nginx's gzip directives, and directives that really differ | `test_gzip_handlers.py` |
| Cache Turbo policy, compression filter order, and startup and reload notices | `test_cache_turbo.py` |
| Packaged configuration recipes and virtual host routing | `test_readme.py` |
| Legacy configuration, budget, inheritance and loaded-module ownership | `test_legacy.py` |
| Enabled and disabled codings in coverage builds | `test_coverage.py` |
| Dynamic dictionaries, `dcz` and `dcb` | `test_dictionaries.py` |
| Brotli with a shared dictionary (`dcb`): output, limits, sharing and lifetime, and negotiation on a server | `ci/unit/tests/dcb.rs`, `test_dictionaries.py` |
| Dictionary rollout recipes: versions, retirement and a cache over HTTPS | `test_dictionary_rollout.py` |
| Streaming, flushes, upstream failures, several simultaneous HTTP/2 streams, and giving other connections a turn | `test_body.py`, `test_http2.py`, `test_slice.py` |
| Over HTTP/3: flushed NDJSON records in every coding, streams side by side, a cancelled stream, the reset of a failed response, and record latency next to HTTP/2 | `test_http3.py`, with the client in `h3client.py` |
| Header-based guard, cache variants, sidecar selection, file handling and zstd header checks | `test_autocompress.py`, `test_breach_guard.py`, `test_proxy_cache.py`, `test_static.py` |
| `tools/precompress.py`: written, stale, foreign and interrupted sidecars, served by the static handler | `test_precompress.py` |
| Upstream coding, signed headers and explicit omission | `test_upstream.py` |
| br and zstd responses unpacked for clients that do not accept them, damaged bodies and their memory | `test_decompress.py` |
| Cache reuse, interrupted requests and client aborts, upstreams that stop halfway, output that fills its buffers exactly, refused allocations, pool memory and output buffers, and reload behavior | `test_cache.py` (`ci/t/test_cache.py`), `test_memory.py`, `ci/unit/tests/allocation.rs`, `ci/unit/tests/reserve.rs`, `ci/unit/tests/share.rs` |
| Angie certificate responses, request flags, C helpers with every allocation refused in turn, and harness controls | `test_acme.py`, `test_flags.py`, `test-flags.sh`, `test_request.py`, `test_harness.py` |
| Installer configuration and expected build failures | `test-config.sh`, `test-no-gzip.sh`, `test-defines.sh` |
| The operator check of a CDN against its origin, without a server build | `test_cdn_check.py` |
| The offline replay of a configuration change against the real selector, with a changed table as its control, without a server build | `test_offline_replay.py` |
| The settings matrix: each required scenario with its cases, expected and actual | `test_matrix.py` |
| The test stage fails when the settings matrix does not run, without a server build | `test_matrix_ran.py` |
| The benchmark refuses a CPU pair that is not two IDs before it starts a server, without a server build | `test_bench.py` |
| The log dashboard, its sample log and the tool that loads it, without a server build | `test_dashboard.py` |
| Verdicts and recommendations of the comparison matrix, and a run with a failed decoding, without a server | `test_compare.py` |
| The verdict on a new cost table, its documents and its limits, without a server | `test_selector.py` |
| Claims exercised by the nginx and zlib-ng patch comparison | `test_comparison.py`, `test_comparison_patch.py` |
| Worker replacement and decoded gzip before and after reload, with the standalone Testkit reference probe | `test_testkit_lifecycle.py` |

For this manual probe, build `t/module` from Testkit commit `c5c40506e100b4487bfa467874562ff61cb9882e`
against the same nginx headers as AutoCompress. The `testkit.sh` adapter prepares and runs the
required PR check. For a manually built reference module, run:

```sh
NGINX_BIN=/path/to/nginx MODULE_SO=/path/to/autocompress.so \
  TESTKIT_MODULE_SO=/path/to/ngx_http_test_ref_module.so \
  python3 -B ci/t/test_testkit_lifecycle.py
```

`test_matrix.py` names the cases of each settings scenario and fails when a scenario has no case, a named
test no longer loads or is marked to skip, or a case did not run. With `TEST_PROFILE=quick` it runs only its
own cases and prints which part of `ci/run.sh` runs the others. The full profile runs those too, so it needs
the filter modules of `ci/tools/build-filter.sh zstd brotli incompatible incompatible-order`.

The matrix cannot report that nothing runs it, so the test stage of `ci/run.sh` does, in both profiles: the
matrix writes how many scenarios passed a case to `.build/matrix-ran`, and the stage fails without a number
above zero there.

`ci/run.sh http3` is the only part that uses HTTP/3. It builds a second nginx with `--with-http_v3_module`
in `.build/<release>-quic`, leaving the other builds as they are, a module against it, and a virtual
environment with the client, aioquic, pinned by version and hash in `ci/t/http3-requirements.txt`. It needs
`python3 -m venv` and access to PyPI. `test_http3.py` writes first-record and record-to-record times over
HTTP/3 and HTTP/2, both over TLS, to `target/http3-latency.json`; CI Deep keeps that file of each server.
The numbers carry no pass or fail verdict. A cancelled HTTP/3 response gives its compressor back when nginx
next writes to it, while a reset HTTP/2 stream does so at once.

The encoder contract in `ci/unit/src/contract.rs` exercises consumption, output and completion, including
controls with deliberately incorrect encoders. Unit tests also cover weight parsing, modeled choice ordering,
load sampling and zstd frame-header limits. `ci/unit/tests/decode.rs` gives the decoders bodies that are split
at every byte, cut off, damaged, followed by other data, or made to grow without end. The fuzz targets in
`ci/fuzz/` exercise negotiation, encoders, decoders, and use and reuse of partial buffers. Sanitizer and Valgrind workflows exercise the server and its C
dependencies via `ci/tools/memcheck.py`.

**AC-53 local test snapshot, 2026-12-26.** The run reported passing automatic, legacy, autocompress,
static, coexistence and slice suites with mainline, stable, nginx 1.26.3 and Angie. The autocompress suite
recorded one skip on each of stable, nginx 1.26.3 and Angie. Clippy, unit and lint passed. The run recorded
19 failing negative controls. The gzip byte-for-byte comparison against master and the complete CI Deep run
were outside this run's scope.

### Performance evidence

`ci/t/bench.py` measures CPU time and encoded size against nginx's own gzip. The ordinary CI run uses
`--rounds 0` for size checks on its fixtures. `ci/t/compare-modes.py` compares an automatic configuration
and fixed nginx configurations under quiet and busy conditions. Measurements depend on sample data, connection
count, host conditions and the modeled link speed. Allow the worker controller to settle when measuring
sustained load. See the [64 KiB comparison and local load trial](#what-the-measurements-show) for the context
of the figures in this guide.

#### Comparison matrix

`ci/t/compare-modes.py --matrix full --out DIR` measures the policies in `ci/t/compare_matrix.py` (automatic
modes, fixed gzip, Brotli and zstd levels, and a compression-free control) over JSON, HTML, JS/CSS and other
fixtures, on a quiet and a full server, over HTTP/1.1. Time over the link is modeled. It writes `result.json`
(figures per round and the inputs to run it again) and `summary.md`. `--matrix smoke` is a run of seconds
without a performance verdict. The [Compression benchmark](../.github/workflows/compare.yml) workflow runs the
full set monthly and by hand.

A performance verdict compares each policy with zstd 3 with a gzip 1 fallback. There is none if a response did
not decode, the baseline is not that one or did not send the codings, the worker of the full server was under
90% busy or the quiet server got under 90% of the requests, the rounds spread more than 10% or their
differences more than their median is away from the 5% margin, there are fewer than five rounds, or the host
is not named `--dedicated`. GitHub's runners are shared, so the scheduled run gives measurements and output
sizes only. A recommendation says whether the held-out fixtures confirm it, and none of them changes a
default. Each kind of response (file, `Accept-Encoding`, coding) is decoded once per policy and load, not
every response. Smaller output is claimed only if the output under load is not more than 2% larger than the
baseline's. A policy whose verdict under full load is "does not hold" on either set of fixtures is not
recommended for that workload.

`--dimension` says what varies, and the workflow runs each one into a directory of its own:

- `sizes` (the default): the response sizes over HTTP/1.1.
- `http2`: a shortlist of the policies with several streams of each connection in flight. It also streams
  NDJSON records through `auto-balanced`, whatever `--policy` says, over HTTP/1.1 and HTTP/2, each sent only
  after the client decoded the one before, and writes `records` in `result.json`: the time to the first
  record, from record to record and from the upstream to the client, without a verdict. It needs the Python
  package `hpack`.
- `stream`: the shortlist on responses of unknown length. A small upstream sends each fixture chunked, and nginx
  proxies it unbuffered; a response with a length makes the run invalid. The upstream is a Python program, so
  under full load it can be the limit, and then there is no verdict.
- `dcz`: fixed zstd 3 and the automatic mode, each with and without a dictionary, for a mix of clients with
  and without it. The dictionary is a separate sample of the JSON the fixtures are made of, so the gain is an
  upper case for data that repeats like this. Each kind of dcz body is decoded, as above, and a run in which
  the dictionary policy sent none is invalid. TLS is not measured: `zstd_dcz_assume_secure_transport` is on.
- `burst`: the shortlist with one client at the quiet rate all along, and `--clients` more for `--seconds` in
  the middle. The table `burst` is what those got. The table `recovery` is what the one client got in three
  times `--seconds` after it, with `recovery ms`: the time from the end of the burst to the first response
  that was within 10% of the time and 2% of the size of the same request before it, and so were the 20 from it
  on, by the median of their times and the mean of their sizes. Only requests that were also sent before the
  burst count. A run that never got there gives `not in every round` and no verdict. The verdict of `recovery`
  compares the response times after the burst, not `recovery ms`. On loopback an idle worker is back at once
  unless the load controller still holds a lighter level.
- `sweep`: the automatic modes and zstd 3 on a full server with 2 and 16 connections, and with 16 under
  `autocompress_memory 1m`. Under the budget a policy gets no verdict if its share of plain responses differs
  from the baseline's by more than 1%. Few responses are in flight at once on loopback, so whether the budget
  was reached shows in the fallbacks, bytes and peak RSS of the table, not in the setting. The shortlist is
  fixed in `ci/t/compare_matrix.py`, not taken from an earlier run.
- `static`: zstd 3 and the automatic modes against `.zst`, `.br` and `.gz` sidecars that
  `tools/precompress.py` wrote at its levels before the server started, so their CPU time has no encoding in it.
  A run in which the sidecars were not served is invalid. The files are in the page cache; a cold one and
  reloads are not measured.

Not measured yet: HTTP/3, bandwidth shaping, cold or reloaded sidecars, Cache Turbo reuse, mixed virtual hosts, and offline algorithms other than bzip2 below.

#### bzip2 as an offline reference

The module does not serve bzip2, and neither it nor its dependencies include it. The
[IANA HTTP Content Coding Registry](https://www.iana.org/assignments/http-parameters/http-parameters.xhtml#content-coding)
registers no bzip2 coding (checked on 2026-12-29). Its entries are `aes128gcm`, `br`, `compress`, `dcb`,
`dcz`, `deflate`, `exi`, `gzip`, `identity`, `pack200-gzip`, `x-compress`, `x-gzip` and `zstd`.

The table is a one-time offline measurement, without a server, of the 49 distinct files of the explore
fixtures of the `json`, `html`, `jscss` and `media` workloads in `ci/t/compare_matrix.py`, 2,447,984 bytes.
Seven of them are random bytes named `.png`. Each file is compressed whole, without a flush. Bytes and
CPU times are sums over the files; times are the median of 31 rounds of one thread, with the first and third
quartile in parentheses. The codecs took turns in each round.

| Codec and level | Compressed bytes | Encoder CPU, ms | Decoder CPU, ms | CPU to first decoded byte, ms | Input needed for first output: all files / 256 KiB files |
| --- | ---: | ---: | ---: | ---: | ---: |
| bzip2 -9 | 721,579 | 236 (231-250) | 80 (77-85) | 84 (81-89) | 100% / 100% |
| bzip2 -1 | 747,433 | 237 (229-247) | 78 (77-83) | 45 (44-48) | 55% / 38% |
| gzip 6 | 914,810 | 103 (100-107) | 9.3 (9.0-9.7) | 0.27 (0.26-0.29) | 0.4% / 0.1% |
| zstd 3 | 931,081 | 12 (11-13) | 2.9 (2.7-3.3) | 3.6 (3.4-3.8) | 40% / 32% |
| br 5 | 902,411 | 67 (64-72) | 8.2 (8.0-8.6) | 2.1 (2.1-2.2) | 0.6% / 0.2% |

The input share is compressed bytes fed, 64 at a time, until the decoder gave output, over all compressed
bytes. It does not depend on the host's speed. The CPU time to the first byte includes those calls, so it
is not a part of the decoder CPU column. Every stream decoded to its fixture; a stream with one changed
byte, a cut stream and the stream of another file each failed that check for every codec.

Host: Intel i9-14900HX, one performance core, shared with other work (1-minute load about 25 to 30), so only
large differences count: the two bzip2 levels do not differ in encoder or decoder CPU. Versions, in
`eilandert/goldenimage:ci`: Python 3.14.4 with its `bz2`, zlib 1.3.1, libzstd 1.6.0 and Brotli 1.2.1.
Brotli and zstd use the module's window of 512 KiB. gzip 6 is zlib, as in nginx's own gzip; the module's
zlib-ng was not measured.

**Decision: bzip2 is not served.** No registered coding would carry it. On these files bzip2 -9 was 20% to 23%
smaller than br 5, gzip 6 and zstd 3, but took about 20 times the encoder CPU of zstd 3 (3.5 times br 5) and
about 27 times its decoder CPU (10 times br 5). At -9 its 900 kB block is larger than any of these files, so
the client gets no byte before the whole body arrived; -1 still needed more than a third of the 256 KiB
files.

#### Refresh of the adaptive selection

The cost table in `src/choose.rs` comes from measurements of one CPU and one set of documents. These tools
measure them again and decide whether a new table is better than the current one. They change no table, and no
new figures are part of the repository yet.

- `ci/tools/adaptive_corpus.py` makes six training and six held-out documents of API JSON, HTML and JS/CSS, each
  264 KiB. `ci/fixtures/adaptive.json` fixes their hashes, and a run of 64 bytes that both sets have is refused.
  Curves come from the training set; the held-out set only judges.
- `ci/tools/measure-costs.py --out DIR` builds `ci/tools/codec_costs.rs`, which uses the encoders of the module,
  and measures the CPU time, output and encoder memory of each coding and level on one CPU. `cost-table.py
  --data DIR/costs.csv` prints the table of each class and refuses measurements of the held-out set.
  `--trial` only shows that it runs.
- `ci/t/compare-modes.py --matrix full --dimension adaptive` measures the held-out documents end to end with the
  three `autocompress_prefer` settings: on a quiet and a full server, in a burst and the recovery after it, and
  full under `autocompress_memory 1m`. The scheduled workflow does not run it.
- `ci/t/compare_selector.py` compares the runs of the current and the candidate module of one host, taken in
  turn, and with `--hosts` joins the verdicts of two different CPU types.

Each class of body gets `win`, `no-go` or `no verdict`. A win means that no limit is passed in latency, CPU,
bytes, memory or recovery, and that the default setting clearly gains at least 2% in bytes or 5% in CPU time
under full load. A table that only keeps within the limits is no reason for a change. A cell that cannot be
judged (a shared runner, fewer than five rounds, noise, a server that was not busy or not fast enough) rules
out a win, and a class goes into the selector only with a win on both CPU types.

The limits are the candidate over the current figure, fixed in `ci/t/compare_selector.py` before any
measurement:

| Figure | Limit | Reason |
| --- | --- | --- |
| Median response time, modeled time over the link | 1.05 | the margin that the comparison matrix already accepts as no change |
| 95th and 99th percentile of the response time | 1.10 and 1.15 | few responses make up the tail, so it varies more |
| Requests per second (current over candidate), CPU time per response | 1.05 | as for the median |
| Bytes sent | 1.02 | they do not depend on the host; 2% is what the matrix calls no difference in size |
| Peak worker memory | 1.05 | about what one level costs |
| Responses sent plain | 0.01 more | another 1% without compression is a loss of its own |
| Recovery after a burst | 10% of the current time later, at least 200 ms | two requests of a probe at 100 requests/s and the 20 responses the measure is taken over |

Run it on each of the two CPU types, on a quiet host, with `A` the current module and `B` the candidate.
Build the two module `.so` files once and copy the same two files to both hosts: `--hosts` joins the
verdicts on their sha256 and refuses other modules or other run settings. Give each `result.json` once.

```sh
ci/tools/measure-costs.py --out curves --cpu CPU
# Three times each, in the order A B, B A, A B, with OUT one of A1 to A3 and B1 to B3.
MODULE_SO=MODULE NGINX_BIN=NGINX python3 ci/t/compare-modes.py --matrix full --dimension adaptive \
  --dedicated --rounds 2 --seconds 5 --out OUT
python3 ci/t/compare_selector.py --current A1/result.json A2/result.json A3/result.json \
  --candidate B1/result.json B2/result.json B3/result.json --out HOST.json
# With the verdicts of both hosts.
python3 ci/t/compare_selector.py --hosts HOST1.json HOST2.json
```

### CI and releases

| Where | What runs |
| --- | --- |
| Pull requests | `ci.yml` calls `build-test.yml`, `lint.yml` and `security-scanners.yml`. Lint and security scans run on every PR. Changes confined to Markdown files and `CHANGES` skip the nginx mainline build and quick request suite. The linter self-test includes failure cases. |
| Weekly | `bump.yml` checks advisories and proposes version changes. Runtime crate updates have a separate manually merged review path. |
| Monthly and on demand | `ci-deep.yml` runs full build and test on all four servers, `codeql.yml`, `valgrind.yml`, `asan.yml`, `fuzzing.yml`, comparison, coverage, the clang recipe, HTTP/3 on all four servers and the ordinary checks. A run on a branch also compares the whole mainline coverage matrix with the base, and fails when it loses coverage or leaves new code unrun. |
| Monthly on the 20th and on demand | `compare.yml` measures the comparison matrix and keeps the result as an artifact. It is not a required check. |
| Scheduled failures | `notify-scheduled-failure.yml` reports failures in an issue. |
| Before release | `release-check.sh` requires a successful CI Deep run and a successful `Complete run` job for the exact release commit. The workflow requires a full run and at least an hour of fuzzing per target for a manually dispatched run to qualify. |

`ci/run.sh` provides the `build`, `clippy`, `unit`, `test`, `cache_turbo`, `comparison`,
`http3`, `valgrind`, `asan`, `fuzz`, `coverage` and `clang` stages. `ci/linter/run-all.sh` selects the local checkers.
The GitHub workflows specify the toolchain, server matrix, permissions and dispatch behavior. See
[CONTRIBUTING](../CONTRIBUTING.md) for the pinned inputs, exceptions, and the release procedure.

## 4. Reference

### Rules that must hold

Use the rule next to the code you are changing, then run the checks that can expose a regression. Paths in the tables are relative to the root of this source tree.

| Rule | Where to verify | Checks |
| --- | --- | --- |
| A complete encoded body decodes to the original. An encoder failure or a stalled operation must take the error path. | `src/filter.rs`, `src/codec/mod.rs` | `ci/t/test_body.py`, `ci/unit/src/contract.rs` |
| Each encoder has one active owner. A reused encoder must match the plan and be safe to reset. | `src/cache.rs`, `src/codec/mod.rs` | `ci/t/test_cache.py`, `ci/fuzz/` |
| A Brotli encoder keeps its shared dictionary until its body ends. | `src/codec/shared_brotli.rs` | `ci/unit/tests/dcb.rs`, `ci/fuzz/` |
| Automatic selection applies its cost model after selecting the highest eligible coding weight. | `src/accept.rs`, `src/choose.rs`, `src/filter.rs` | `ci/unit/tests/accept.rs`, `ci/unit/tests/choose.rs`, `ci/t/test_automatic.py` |
| Dynamic negotiation sets Vary on the eligible code paths, including a negotiated plain response. Check transformed metadata, conditional responses and static handling separately. | `src/filter.rs`, `src/request.c`, `src/static_files.rs` | `ci/t/test_header.py`, `ci/t/test_proxy_cache.py`, `ci/t/test_static.py` |
| A response gives its compressor and its memory back soon after its client has gone, also while nginx still reads the upstream for its cache. After a pause it goes on without waiting for the upstream. | `src/filter.rs`, `src/watch.rs`, `src/request.c` | `ci/t/test_memory.py`, `ci/t/test_request.py` |
| The dynamic filter bypasses protected bodies. Stock gzip must see the same decision when the module suppresses it. | `src/filter.rs`, `src/request.c` | `ci/t/test_header.py`, `ci/t/test_breach_guard.py` |
| Where admission applies, reserve before committing a header and stay within the reservation when a length arrives late. | `src/filter.rs`, `src/cache.rs`, `src/codec/mod.rs` | `ci/t/test_autocompress.py`, `ci/t/test_legacy.py`, `ci/unit/tests/reserve.rs`, `ci/unit/tests/share.rs` |
| Preserve the legacy directives that affect eligibility, distinguish explicit and inherited settings, and exercise each runtime limit and startup notice. | `src/lib.rs`, `src/legacy.rs`, `src/legacy/values.rs` | `ci/t/test_legacy.py`, `ci/unit/tests/legacy.rs` |
| The dynamic zstd encoder stays within an 8 MiB window. The static path rejects disallowed windows and known dictionary IDs in the first data frame. | `src/codec/zstd.rs`, `src/static_files/zstd_frame.rs` | `ci/unit/src/zstd.rs`, `ci/unit/tests/zstd_frame.rs`, `ci/t/test_static.py` |
| A decoder takes a window of at most 8 MiB, and refuses a larger one before it has memory for it. It limits the output of a step and of a body. A body that is damaged, cut off or followed by other data never passes for a whole one, and a decoder without memory is an error, not a panic. | `src/decode/mod.rs`, `src/decode/brotli.rs`, `src/decode/zstd.rs` | `ci/unit/tests/decode.rs`, `ci/unit/tests/allocation.rs`, `ci/fuzz/src/decode.rs` |
| Preserve the build's symbol isolation and allocation failure controls. | `build.rs`, `deny.toml`, `src/lib.rs` | `ci/tools/check-symbols.sh`, `ci/unit/tests/allocation.rs` |

### Source files

| Area | Start with |
| --- | --- |
| nginx integration | `src/lib.rs` for directives, merge and module order, `src/request.c` for nginx macros and flags, `src/filter.rs` for headers, body buffers and variables, `src/watch.rs` for the timer that looks at the client of a response each second, `src/request.c` and `on_event()` in `src/filter.rs` for going on after a pause |
| Compatibility | `src/legacy.rs` for legacy directives, variables and startup notices, `src/legacy/values.rs` for ranges and inheritance, `src/legacy/descriptor.rs` for standalone Zstd directive metadata |
| Dynamic dictionaries | `src/dcz.rs` for request admission, `src/dictionaries.rs` for loading, `src/offer.rs` and `src/no_offer.rs` for location and response selection, `src/codec/dictionary.rs` and `src/codec/with_dictionary.rs` for encoding |
| Negotiation and policy | `src/accept.rs` for weights, `src/types.rs` for the automatic type defaults, `src/hint.rs` for the upstream hint, `src/choose.rs` for the modeled choices, `src/forced.rs` for test overrides |
| Worker state | `src/worker.rs` for clock sampling and worker logging, `src/load.rs` for the load controller, `src/budget.rs` for the CPU budget of a server, `src/cache.rs` for encoder ownership and accounting |
| Clients that leave | `src/watch.rs` for the event that looks at the client and gives memory back |
| Encoders | `src/codec/mod.rs` for the streaming contract, `src/codec/gzip.rs`, `src/codec/zstd.rs` and `src/codec/brotli.rs` for codec-specific behavior, `src/codec/brotli_dictionary.rs` and `src/codec/shared_brotli.rs` for Brotli with a shared dictionary (levels 5 to 10) |
| Configuration report | `src/report.rs` for the records of `AUTOCOMPRESS_REPORT=1 nginx -t`, `src/report/json.rs` for JSON strings |
| Decoders | `src/decode/mod.rs` for the streaming contract and the limits, `src/decode/brotli.rs` and `src/decode/zstd.rs` for each format. `src/decompress.rs` has the filters of `autocompress_decompress`, and `src/no_decompress.rs` is for a build without a decoder. |
| Static serving | `src/static_files.rs` for ranking and sidecars, `src/static_files/zstd_frame.rs` for the bounded zstd frame-header check |

To change the modeled choice, start with the corpus measurements in `ci/tools/codec-costs.csv` and regenerate
the table with `cost-table.py`. A load-controller change belongs in the rules and tests in `src/load.rs` and
`ci/unit/tests/load.rs`, with fresh workload evidence for any performance claim. Put static selection regressions
next to `ci/t/test_static.py`. A change to a codec should exercise boundary buffers, incomplete input and
allocation failures as well as a successful response.

### CI script map

These scripts are in `ci/tools/`.

| Area | Scripts |
| --- | --- |
| Documentation-only pull requests | `docs_only.py` |
| Environment and dependency setup | `env.sh`, `versions-env.sh`, `install-tools.sh` |
| Build and symbols | `build-nginx.sh`, `build-filter.sh`, `build-comparison.sh`, `check-symbols.sh` |
| Coverage builds, source maps and the comparison with the base | `coverage.sh`, `coverage.py`, `coverage_compare.py` |
| Rust coverage compiler flags | `coverage-rustc.sh` |
| Memory checking and choice table | `memcheck.py`, `test_memcheck_env.py`, `cost-table.py` |
| Refresh of the adaptive selection | `adaptive_corpus.py`, `measure-costs.py` |
| Version updates | `bump-actions.sh`, `bump-tools.sh`, `bump-cargo.sh`, `bump-pr.sh` |
| Workflow dispatch, release gate and scheduled failures | `dispatch-run.sh`, `release-check.sh`, `notify-failure.sh` |

The `test_memcheck_env.py` fixture checks that instrumented server wrappers do not inherit nginx's CI
profile. It also reads the test files, without running them, and fails when a test class of a file that
`memcheck.py` checks is in none of its groups and not left out there, or when its tables name what does not
exist. The test stage of `ci/run.sh` runs it, for a pull request too.

### Compare a CDN with its origin

`tools/cdn-check.py` takes the URL of one stable resource at the origin and its URL at the CDN.
It needs Python 3.11 or newer; br and zstd also need the system libraries `libbrotlidec` and `libzstd`.

```sh
tools/cdn-check.py https://origin.example/app.js https://cdn.example/app.js
```

Both URLs are asked for identity, gzip, br and zstd with GET, HEAD and a conditional GET that carries
that endpoint's own validator. Each endpoint and coding gets one line, and the decoded bytes are compared
with the origin's identity response.

| Verdict | Meaning | Exit status |
| --- | --- | --- |
| `pass` | Legal coding and headers, same decoded bytes, validator honoured | 0 |
| `expected-transformation` | The CDN sent another coding, other encoded bytes or another ETag | 0 |
| `mismatch` | Coding the client did not ask for, missing `Vary`, other or damaged body, unexpected status, ignored validator | 1 |
| `inconclusive` | Timeout, connection or TLS failure, redirect, 408, 429, 502 to 504, size limit, missing decoder or validator, or a resource that changed during the check | 3 |

A usage error exits with 2. Only the two given URLs are contacted: redirects are reported and not
followed, and proxy environment variables are ignored. `--timeout` (seconds per request, default 10),
`--max-bytes` (body as sent, default 16 MiB) and `--max-decoded` (default 64 MiB) bound the work.
A run makes at most 26 requests; name lookup and connecting come before the
per-request time and are bounded by the system and per address. A warm cache that holds only the identity response passes with
`sent unencoded`, so read the lines, not only the result.

### Replay a configuration change offline

`tools/offline-replay.py` says what a change of settings would do before a canary gets it. It needs no
server. It asks the selector of this checkout: it builds `ci/unit/examples/replay-choose.rs`, which holds
`src/choose.rs`, with `rustc`, so a new cost table counts at once. It needs Python 3.11 or newer and
Rust. Run it from the checkout of the version that serves the site.

```sh
tools/offline-replay.py config.json buckets.json
tools/offline-replay.py config.json buckets.json --measured result.json --json
```

The configuration names the settings of today and each canary with the directives that decide the choice:
`autocompress_codings`, `autocompress_prefer` and `gzip_min_length`. One that is left out has its default.
If the site sets `brotli_min_length` or `zstd_min_length`, write the shortest of the three lengths that are
set as `gzip_min_length`, as the module does.

```json
{"schema": "autocompress-replay-config/1",
 "baseline": {},
 "canaries": {"faster": {"autocompress_prefer": "faster"},
              "no-br": {"autocompress_codings": "all -br"}}}
```

A bucket counts alike requests: the MIME class (`json`, `html`, `css`, `js`, `svg`, `xml`, `text`, `image`
or `binary`), the body size in bytes or `"unknown"`, the codings that the client takes, the load step and
how many there were. Nothing else is accepted, so an identifier cannot travel along.

```json
{"schema": "autocompress-replay-buckets/1",
 "buckets": [{"mime": "json", "size": 4096, "codings": ["zstd", "br", "gzip"], "step": 1, "count": 120}]}
```

For each canary the report lists the buckets whose coding or level changes, with the CPU and the bytes
that the change costs, and the totals. A canary without a difference says so. These figures are a
**MODEL ESTIMATE**: the cost table has one body per size class, measured on one CPU, and the tool scales
its CPU time and bytes linearly to the size of the bucket. Use them for the direction and the rough size
of a change. With `--measured`, the report adds **MEASURED** figures from a `result.json` of the
[comparison matrix](#comparison-matrix) for the policies that have the same settings as your baseline and
canary. Those are medians over the workloads of the matrix for your MIME classes, not over your buckets,
and there are none if the matrix has no such policy.

The replay counts every client coding as equally wanted, and it does not model dictionaries, memory
pressure, `autocompress_bypass`, `autocompress_breach_guard`, `gzip_types` or other modules. It takes the MIME
classes from the built-in types. The exit status is 0 with or without differences, 2 for an input that
it refuses and 1 if it could not build or ask the selector. `ci/t/test_offline_replay.py` tests the tool,
with a changed cost table as its control.

#### Buckets from the access log

Log the class, not the type, and no address, URL, host or header. `$autocompress_accept` is the list of
codings that the module read, not the header. Define both in `http` and add the log where you want the
sample:

```nginx
# Autocompress replay log format
map $sent_http_content_type $autocompress_mime {
    default "";
    ~*^application/json json;
    ~*^text/html html;
    ~*^text/css css;
    ~*^(application|text)/javascript js;
    ~*^image/svg\+xml svg;
    ~*^(application|text)/xml xml;
    ~*^text/plain text;
    ~*^image/ image;
    ~*^application/octet-stream binary;
}

log_format autocompress_replay escape=json
    '{"status":"$status",'
    '"mime":"$autocompress_mime",'
    '"bytes_in":"$autocompress_bytes_in",'
    '"sent":"$body_bytes_sent",'
    '"codings":"$autocompress_accept",'
    '"step":"$autocompress_step"}';
```

This turns such a log into buckets. It drops responses that are not 200, have no class or sent no body. A
plain response reports no step, so it counts as step 0. Sizes over 1 KiB are rounded up to a power of
two, which keeps the size class and says less about a single page. A size below a `gzip_min_length` of the
configuration stays below it, so give the script the configuration that you replay, and run it again when a
length in it changes. Responses that an upstream encoded count with the size as sent.

```sh
python3 buckets.py config.json <replay.log >buckets.json
```

```python
# Buckets from the replay log, read from standard input, for the configuration in the argument.
import collections, json, sys

with open(sys.argv[1]) as file:
    config = json.load(file)
settings = [config["baseline"], *config["canaries"].values()]
minimums = sorted(setting.get("gzip_min_length", 0) for setting in settings)
counts = collections.Counter()
for line in sys.stdin:
    entry = json.loads(line)
    size = int(entry["bytes_in"] or entry["sent"])
    if entry["status"] != "200" or not entry["mime"] or size < 1:
        continue
    if size > 1024:
        rounded = 1 << (size - 1).bit_length()
        # Not past a minimum length that the size is below.
        size = next((least - 1 for least in minimums if size < least <= rounded), rounded)
    codings = tuple(filter(None, entry["codings"].split(",")))
    counts[entry["mime"], size, codings, int(entry["step"] or 0)] += 1
names = ("mime", "size", "codings", "step", "count")
buckets = [dict(zip(names, (*key, count))) for key, count in sorted(counts.items())]
json.dump({"schema": "autocompress-replay-buckets/1", "buckets": buckets}, sys.stdout)
```

### Check a change

Run the guide and spelling checks from the repository root.

```sh
ci/linter/lint-docs.sh
ci/linter/lint-spelling.sh docs/README.md
git diff --check "$(git merge-base HEAD origin/master)"
```

With a matching test server and module already built, check the complete configuration example in this guide.
The recipe reads the first `nginx` fence with an events block and runs `nginx -t`, with a misspelled directive
as a control. Test each additional configuration fragment in its intended nginx context when you change it.

```sh
README="$PWD/docs/README.md" ci/t/test-config.sh
```

For changes to module behavior, also run the affected tests with their normal prerequisites built through
`ci/run.sh`. A change to behavior, configuration, a file or a CI stage should update the affected section here
in the same pull request. The [documentation checker](../ci/linter/lint-docs.sh) checks names and paths.
The tests and source establish what those names mean.
