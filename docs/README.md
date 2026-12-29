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
`gzip_static` sidecars when that module is available. General response decompression is separate work.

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
memory budget and leaves the encoder cache alone. Static sidecars keep their own
strong ETags and range support.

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
at most two seconds of the budget, so plain responses stop at most one second after the last charge, and all
extra steps are gone after one and a half seconds.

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

There is one encoder accounting budget per worker. `autocompress_memory` is set in `http`, defaults to
64 MiB, and accepts a minimum of 1 MiB. It covers reservations and encoder memory rather than everything the
worker allocates. The reservation starts as a size estimate. Once the encoder has run, the accounting reflects
its allocation or, for Brotli, its memory bound. Output and request buffers have separate controls.
Brotli at levels 10 and 11 needs much more than the other levels and can keep a worker busy for a long time, see
[Brotli levels 10 and 11](#brotli-levels-10-and-11).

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

The body filter feeds at most 64 KiB of input per encoder call. After 16 KiB of combined input and output progress in an event-loop turn, slice timing starts. After about 1 ms of timed work the filter can
yield through the connection's write event. A codec call already underway runs to completion. The
`gzip_no_buffer` path suppresses the pause on a live upstream event pipe. In an earlier test with 16 MiB
bodies, the largest observed wait for a small request went from 148 ms to 10 ms for the default gzip case.
The observed wait depends on the workload and test setup.

The response filters catch Rust unwinding panics and report a request error. Codec allocation failures are
tested, and the build requires Brotli's cleanup-on-OOM configuration. The module checks for progress and stops
processing a body after a filter failure. If headers have already gone out, an encoder failure can terminate
the response. Some allocations outside the codec can still exhaust the worker's memory.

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
matters. With nothing else using the default of 64 MiB:

| level | longest body that gets it |
| --- | --- |
| 10 | 32,510 bytes |
| 11 | 16,384 bytes |

A longer body, and a body of unknown length, gets a lower level. Other responses that use the budget can lower
these limits. With a budget below about 40 MB, no body of 530 bytes or more gets level 10 or 11.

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

At the default of 64 MiB, the limits above keep the bodies short, but a crafted body of 32,511 bytes, one byte
more than level 10 takes, needed about 0.8 s at level 10. There is no separate limit on CPU time for these
levels. A higher `autocompress_memory` lets longer bodies reach them and so raises this risk.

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
| `autocompress_memory` | `http` only. Sets the per-worker encoder admission budget. It also decides how long a body can be for [Brotli levels 10 and 11](#brotli-levels-10-and-11). |
| `autocompress_cpu_budget` | `http` or `server`. A [CPU budget](#a-cpu-budget-for-each-server) for each server: `1%` to `100%` of a CPU per worker, or `off`, the default. |
| `gzip_breach_guard` | `http`, `server`, `location`, or `if` in a location. Defaults to on in automatic mode and off in the legacy modes. |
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
  from `add_header`, a static file or another module does not count. `proxy_hide_header` and its kin
  take the header away before this module sees it, and then there is no hint.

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
| `depends_on_request` | What a request or the state of the worker can change here, see below. |

The words in `depends_on_request` are `status`, `type`, `length`, `headers` (headers of the response),
`accept-encoding`, `bypass`, `breach-guard`, `gzip-conditions` (`gzip_http_version`, `gzip_proxied` and
`gzip_disable`), `cache-turbo`, `memory` (the encoder budget), `load`, `cpu-budget` (automatic mode in a server
with [`autocompress_cpu_budget`](#a-cpu-budget-for-each-server)), `dictionary` (the client's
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
location has `gzip_breach_guard` enabled. The notice also covers locations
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
`zstd_dcz_assume_secure_transport on;`. That server listens on loopback so that nothing else can
reach it.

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
key has no cookie and no `Authorization` in it, so another user would get the same copy.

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

1. Add its file and its `zstd_dcz_dict_file` line beside the old ones, and for JSON its
   `location` under `/dictionaries/`. Run `nginx -t`, then reload, on every server behind the cache.
2. Only then publish it: point the `Link` header at the new dictionary, or the pages at the new
   release. Clients with the old, the new and no dictionary are all served.
3. Keep an old version for at least the `max-age` of its response, counted from the last time it was
   offered. The cache in front can offer it after your change too, until its copies of the old
   `Link` header and of the old dictionary or release expire. Then remove its line, and its
   `location` for JSON, and reload. A client that still has it gets the current codings. Copies in
   the cache that were made with it stay correct for that client, so nothing has to be purged.

To roll back, point the `Link` header or the pages at the old version again, and reload. Leave both
lines in place: clients that already fetched the new one can still use it. If the new version must
not be used at all, remove its line, reload, and empty the cache or change `proxy_cache_key`,
because the cache would otherwise go on serving the copies it has.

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
| Cache Turbo policy, compression filter order, and startup and reload notices | `test_cache_turbo.py` |
| Packaged configuration recipes and virtual host routing | `test_readme.py` |
| Legacy configuration, budget, inheritance and loaded-module ownership | `test_legacy.py` |
| Enabled and disabled codings in coverage builds | `test_coverage.py` |
| Dynamic dictionaries, `dcz` and `dcb` | `test_dictionaries.py` |
| Brotli with a shared dictionary (`dcb`): output, limits, sharing and lifetime, and negotiation on a server | `ci/unit/tests/dcb.rs`, `test_dictionaries.py` |
| Dictionary rollout recipes: versions, retirement and a cache over HTTPS | `test_dictionary_rollout.py` |
| Streaming, flushes, upstream failures, several simultaneous HTTP/2 streams, and giving other connections a turn | `test_body.py`, `test_http2.py`, `test_slice.py` |
| Header-based guard, cache variants, sidecar selection, file handling and zstd header checks | `test_autocompress.py`, `test_breach_guard.py`, `test_proxy_cache.py`, `test_static.py` |
| `tools/precompress.py`: written, stale, foreign and interrupted sidecars, served by the static handler | `test_precompress.py` |
| Upstream coding, signed headers and explicit omission | `test_upstream.py` |
| Cache reuse, interrupted requests and client aborts, upstreams that stop halfway, output that fills its buffers exactly, refused allocations, pool memory and output buffers, and reload behavior | `test_cache.py` (`ci/t/test_cache.py`), `test_memory.py`, `ci/unit/tests/allocation.rs`, `ci/unit/tests/reserve.rs`, `ci/unit/tests/share.rs` |
| Angie certificate responses, request flags, C helpers with every allocation refused in turn, and harness controls | `test_acme.py`, `test_flags.py`, `test-flags.sh`, `test_request.py`, `test_harness.py` |
| Installer configuration and expected build failures | `test-config.sh`, `test-no-gzip.sh`, `test-defines.sh` |
| The operator check of a CDN against its origin, without a server build | `test_cdn_check.py` |
| The settings matrix: each required scenario with its cases, expected and actual | `test_matrix.py` |
| The test stage fails when the settings matrix does not run, without a server build | `test_matrix_ran.py` |
| The log dashboard, its sample log and the tool that loads it, without a server build | `test_dashboard.py` |
| Claims exercised by the nginx and zlib-ng patch comparison | `test_comparison.py`, `test_comparison_patch.py` |

`test_matrix.py` names the cases of each settings scenario and fails when a scenario has no case, a named
test no longer loads or is marked to skip, or a case did not run. With `TEST_PROFILE=quick` it runs only its
own cases and prints which part of `ci/run.sh` runs the others. The full profile runs those too, so it needs
the filter modules of `ci/tools/build-filter.sh zstd brotli incompatible incompatible-order`.

The matrix cannot report that nothing runs it, so the test stage of `ci/run.sh` does, in both profiles: the
matrix writes how many scenarios passed a case to `.build/matrix-ran`, and the stage fails without a number
above zero there.

The encoder contract in `ci/unit/src/contract.rs` exercises consumption, output and completion, including
controls with deliberately incorrect encoders. Unit tests also cover weight parsing, modeled choice ordering,
load sampling and zstd frame-header limits. The fuzz targets in `ci/fuzz/` exercise negotiation, encoders,
and use and reuse of partial buffers. Sanitizer and Valgrind workflows exercise the server and its C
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

### CI and releases

| Where | What runs |
| --- | --- |
| Pull requests | `ci.yml` calls `build-test.yml`, `lint.yml` and `security-scanners.yml`. Build and test cover nginx mainline with the quick request suite. For a branch, the mainline job also fails when the unit tests lose coverage against the base or leave new code unrun. The linter self-test includes failure cases. |
| Weekly | `bump.yml` checks advisories and proposes version changes. Runtime crate updates have a separate manually merged review path. |
| Monthly and on demand | `ci-deep.yml` runs full build and test on all four servers, `codeql.yml`, `valgrind.yml`, `asan.yml`, `fuzzing.yml`, comparison, coverage, the clang recipe and the ordinary checks. A run on a branch also compares the whole mainline coverage matrix with the base. |
| Scheduled failures | `notify-scheduled-failure.yml` reports failures in an issue. |
| Before release | `release-check.sh` requires a successful CI Deep run and a successful `Complete run` job for the exact release commit. The workflow requires a full run and at least an hour of fuzzing per target for a manually dispatched run to qualify. |

`ci/run.sh` provides the `build`, `clippy`, `unit`, `test`, `cache_turbo`, `comparison`,
`valgrind`, `asan`, `fuzz`, `coverage` and `clang` stages. `ci/linter/run-all.sh` selects the local checkers.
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
| The dynamic filter bypasses protected bodies. Stock gzip must see the same decision when the module suppresses it. | `src/filter.rs`, `src/request.c` | `ci/t/test_header.py`, `ci/t/test_breach_guard.py` |
| Where admission applies, reserve before committing a header and stay within the reservation when a length arrives late. | `src/filter.rs`, `src/cache.rs`, `src/codec/mod.rs` | `ci/t/test_autocompress.py`, `ci/t/test_legacy.py`, `ci/unit/tests/reserve.rs`, `ci/unit/tests/share.rs` |
| Preserve the legacy directives that affect eligibility, distinguish explicit and inherited settings, and exercise each runtime limit and startup notice. | `src/lib.rs`, `src/legacy.rs`, `src/legacy/values.rs` | `ci/t/test_legacy.py`, `ci/unit/tests/legacy.rs` |
| The dynamic zstd encoder stays within an 8 MiB window. The static path rejects disallowed windows and known dictionary IDs in the first data frame. | `src/codec/zstd.rs`, `src/static_files/zstd_frame.rs` | `ci/unit/src/zstd.rs`, `ci/unit/tests/zstd_frame.rs`, `ci/t/test_static.py` |
| Preserve the build's symbol isolation and allocation failure controls. | `build.rs`, `deny.toml`, `src/lib.rs` | `ci/tools/check-symbols.sh`, `ci/unit/tests/allocation.rs` |

### Source files

| Area | Start with |
| --- | --- |
| nginx integration | `src/lib.rs` for directives, merge and module order, `src/request.c` for nginx macros and flags, `src/filter.rs` for headers, body buffers and variables |
| Compatibility | `src/legacy.rs` for legacy directives, variables and startup notices, `src/legacy/values.rs` for ranges and inheritance, `src/legacy/descriptor.rs` for standalone Zstd directive metadata |
| Dynamic dictionaries | `src/dcz.rs` for request admission, `src/dictionaries.rs` for loading, `src/offer.rs` and `src/no_offer.rs` for location and response selection, `src/codec/dictionary.rs` and `src/codec/with_dictionary.rs` for encoding |
| Negotiation and policy | `src/accept.rs` for weights, `src/types.rs` for the automatic type defaults, `src/hint.rs` for the upstream hint, `src/choose.rs` for the modeled choices, `src/forced.rs` for test overrides |
| Worker state | `src/worker.rs` for clock sampling and worker logging, `src/load.rs` for the load controller, `src/budget.rs` for the CPU budget of a server, `src/cache.rs` for encoder ownership and accounting |
| Encoders | `src/codec/mod.rs` for the streaming contract, `src/codec/gzip.rs`, `src/codec/zstd.rs` and `src/codec/brotli.rs` for codec-specific behavior, `src/codec/brotli_dictionary.rs` and `src/codec/shared_brotli.rs` for Brotli with a shared dictionary (levels 5 to 10) |
| Configuration report | `src/report.rs` for the records of `AUTOCOMPRESS_REPORT=1 nginx -t`, `src/report/json.rs` for JSON strings |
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
| Environment and dependency setup | `env.sh`, `versions-env.sh`, `install-tools.sh` |
| Build and symbols | `build-nginx.sh`, `build-filter.sh`, `build-comparison.sh`, `check-symbols.sh` |
| Coverage builds, source maps and the comparison with the base | `coverage.sh`, `coverage.py`, `coverage_compare.py` |
| Rust coverage compiler flags | `coverage-rustc.sh` |
| Memory checking and choice table | `memcheck.py`, `test_memcheck_env.py`, `cost-table.py` |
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
