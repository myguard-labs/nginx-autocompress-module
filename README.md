# nginx-filter-zlibng2-module

A small nginx dynamic module, written in Rust, that compresses HTTP responses
to gzip with [zlib-ng](https://github.com/zlib-ng/zlib-ng) 2.x.

**Status: early development.**

## Goals

- Works with an unpatched nginx. The stock gzip module stays compiled in and
  can stay enabled; it still handles whatever this module does not.
- Faster than stock gzip for typical web responses, without larger output at
  the default level. See [Performance](#performance).
- Small: a handful of directives and as little custom code as possible.

## Out of scope

Decompression (`gunzip`), compressed access logs and `gzip_static` keep using
nginx's own code.

## Build

Install Rust 1.85 or later, a C compiler, `make`, `cmake`, `curl`, `clang` with
libclang, and the PCRE2 and zlib headers. On Debian or Ubuntu, all but Rust:

```sh
apt-get install build-essential cmake curl clang libclang-dev libpcre2-dev zlib1g-dev
```

`ci/install-tools.sh` installs these, a pinned Rust and what the tests need.

The module needs an nginx built with `http_gzip` (the default). It reads
nginx's own headers, so build nginx first and point `NGINX_BUILD_DIR` at its
`objs` directory.

```sh
# Download, check and build the pinned test nginx (1.31.11) in .build/.
./ci/build-nginx.sh

# Build the module against that nginx.
export NGINX_BUILD_DIR="$PWD/.build/nginx-1.31.11/objs"
cargo build --locked --release
```

The result is `target/release/libngx_http_zlibng_filter_module.so`. Load it
with `load_module` in the main context of `nginx.conf`:

```nginx
load_module /path/to/libngx_http_zlibng_filter_module.so;
```

The module loads only into the nginx version it was built for. Both must be
configured with `--with-compat`, as the pinned test nginx is, or with the same
arguments. nginx refuses a module that does not fit. Versions 1.26.3 to 1.31.11
are supported; the build stops for any other. CI runs all tests on 1.31.11, and
on 1.26.3 only those that depend on the layout of nginx's request structure.

`ci/env.sh` sets the paths for the CI scripts.

## Configuration

A working configuration that compresses `text/html` and `text/plain` from
one location, with a level and minimum size set:

```nginx
load_module /path/to/libngx_http_zlibng_filter_module.so;
pid logs/nginx.pid;

events {}

http {
    server {
        listen 127.0.0.1:8080;

        zlibng on;
        zlibng_comp_level 5;
        zlibng_min_length 1k;
        zlibng_types text/plain;

        location / {
            root html;
        }
    }
}
```

`ci/test-readme.sh` runs `nginx -t` on the first `nginx` block of this file,
so it must stay valid.

### Directives

All are valid in `http`, `server` and `location`. A `location` inherits
its parent's values unless it sets its own.

| Directive | Arguments | Default | Meaning |
| --- | --- | --- | --- |
| `zlibng` | `on` or `off` | `off` | Compress eligible responses. |
| `zlibng_comp_level` | `1` to `9` | `2` | zlib-ng compression level. |
| `zlibng_min_length` | size, e.g. `1k` | `20` | Skip smaller known sizes. |
| `zlibng_buffers` | number and size | `4 32k` | Output buffers per response. |
| `zlibng_types` | MIME types or `*` | `text/html` | Added to `text/html`. |

`zlibng_buffers` is an expert setting. Number times size limits the compressed
data that nginx holds for one response while the client is slow; one buffer is
filled while others are being sent. The first buffer is smaller when the response
is known to be short, and 8k when its length is unknown and more buffers are
allowed. The size must be at least `1k`.

## Behaviour next to stock gzip

A response is compressed by this module only if all of these hold, which
follow stock gzip's rules:

- `zlibng` is on for the location.
- The status is 200, 403 or 404.
- The response has no `Content-Encoding` yet.
- Its length is unknown or at least `zlibng_min_length`.
- Its type is in `zlibng_types`.
- The client accepts gzip, as stock gzip checks it.

A `HEAD` request gets the same headers as `GET`, without a body.

Any other response is left to the rest of nginx. `gzip on;` can stay on: stock
gzip still handles responses this module skips, and never compresses one twice.
The `zstd` and `brotli` filter modules, when loaded, take precedence over this
module.

`gzip_disable degradation` has no effect on this module.

Under a hard address-space limit (`ulimit -v`, `vm.overcommit_memory=2`), running
out of memory normally ends only the request, but in rare cases the whole worker,
which nginx then replaces.

## Performance

The target was at most 0.75 times stock gzip's CPU time from 16 KiB up. It is
not met reliably: the run below, of the current code, misses it at 64 and
256 KiB by about 0.01, and only one of the seven runs before it met it at every
size.

nginx worker CPU time per response and compressed size, `zlibng` at its default
level 2 against stock `gzip` at level 1, on the same nginx:

| Body | Size: stock | Size: zlibng | CPU: stock | CPU: zlibng | CPU ratio |
| --- | --- | --- | --- | --- | --- |
| 1 KiB | 556 B | 550 B | 17.1 us | 17.0 us | 0.99 |
| 4 KiB | 1,805 B | 1,751 B | 29.3 us | 26.1 us | 0.89 |
| 16 KiB | 6,405 B | 6,072 B | 125.5 us | 87.0 us | 0.69 |
| 64 KiB | 24,041 B | 22,559 B | 532.5 us | 402.7 us | 0.76 |
| 256 KiB | 93,655 B | 87,365 B | 2,153.1 us | 1,645.4 us | 0.76 |

Conditions: `ci/bench.py --rounds 600`, generated HTML, one keep-alive
connection, one worker pinned to a core of an Intel i9-14900HX, nginx 1.31.11,
zlib 1.3.2, zlib-ng 2.3.3. The ratio is the median of paired samples, so it can
differ from the quotient of the two times.

Other work kept this host busy. The eight runs, some of earlier versions, gave
ratios of 0.94 to 0.99 at 1 KiB, 0.76 to 0.89 at 4 KiB, 0.68 to 0.77 at 16 KiB,
0.75 to 0.76 at 64 KiB and 0.73 to 0.76 at 256 KiB. The sizes were the same in
every run.

## License

BSD-2-Clause. See [LICENSE](LICENSE).
