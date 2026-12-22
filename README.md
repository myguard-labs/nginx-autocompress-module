# nginx-filter-zlibng2-module

A small nginx dynamic module, written in Rust, that compresses HTTP responses
to gzip with [zlib-ng](https://github.com/zlib-ng/zlib-ng) 2.x.

**Status: early development.**

## Goals

- Works with an unpatched nginx and its `gzip` directives. Loading the module is
  all it takes; without it nginx's own gzip code does the work again.
- Faster than stock gzip for typical web responses, without larger output at
  the default level. See [Performance](#performance).
- Small: no directives of its own and as little custom code as possible.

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
arguments. nginx refuses a module that does not fit. The module needs nginx 1.26.3
or later; the build stops for an older one. CI runs all tests on 1.31.11, and on
1.26.3 only those that depend on the layout of nginx's request structure.

`ci/env.sh` sets the paths for the CI scripts.

## Configuration

The module has no directives of its own. It compresses what nginx's `gzip`
directives ask for, in place of nginx's own gzip code:

```nginx
load_module /path/to/libngx_http_zlibng_filter_module.so;
pid logs/nginx.pid;

events {}

http {
    server {
        listen 127.0.0.1:8080;

        gzip on;
        gzip_comp_level 5;
        gzip_min_length 1k;
        gzip_types text/plain;

        location / {
            root html;
        }
    }
}
```

`ci/test-readme.sh` runs `nginx -t` on the configuration above, so it must stay
valid.

### Directives

`gzip`, `gzip_comp_level`, `gzip_min_length`, `gzip_buffers` and `gzip_types` apply,
with these differences: level 1 runs as zlib-ng's level 2, and a buffer is never
smaller than 1k. `Vary: Accept-Encoding` is sent wherever the client decides about
the compression, even with `gzip_vary off`. `gzip_window`, `gzip_hash`, `postpone_gzipping` and `gzip_no_buffer`
have no effect.

## Behaviour

A response is compressed under the same rules as without the module, and never
twice. A `HEAD` request gets the same headers as `GET`, without a body. The `zstd`
and `brotli` filter modules, when loaded, take precedence over this module.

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
