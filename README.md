# nginx-filter-zlibng2-module

A small nginx dynamic module, written in Rust, that compresses HTTP responses
to gzip with [zlib-ng](https://github.com/zlib-ng/zlib-ng) 2.x.

**Status: early development.**

## Goals

- Works with an unpatched nginx. The stock gzip module stays compiled in and
  can stay enabled; it still handles whatever this module does not.
- Faster than stock gzip for typical web responses, without larger output at
  the default level. (Not yet measured; see [Performance](#performance).)
- Small: a handful of directives and as little custom code as possible.

## Out of scope

Decompression (`gunzip`), compressed access logs and `gzip_static` keep using
nginx's own code.

## Build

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

`ci/env.sh` sets these paths for the CI scripts. Rust edition 2024 needs
Rust 1.85 or later (`rust-version` in `Cargo.toml`).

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
        zlibng_types text/html text/plain;

        location / {
            root html;
        }
    }
}
```

`ci/test-readme.sh` runs `nginx -t` on the first `nginx` block of this file,
so it must stay valid.

### Directives

All four are valid in `http`, `server` and `location`. A `location` inherits
its parent's values unless it sets its own.

| Directive | Arguments | Default | Meaning |
| --- | --- | --- | --- |
| `zlibng` | `on` or `off` | `off` | Compress eligible responses. |
| `zlibng_comp_level` | `1` to `9` | `2` | zlib-ng compression level. |
| `zlibng_min_length` | size, e.g. `1k` | `20` | Skip smaller known sizes. |
| `zlibng_types` | MIME types or `*` | `text/html` | Types to compress. |

## Behaviour next to stock gzip

A response is compressed by this module only if all of these hold, which
follow stock gzip's rules:

- `zlibng` is on for the location.
- The status is 200, 403 or 404, and the request is not `HEAD`.
- The response has no `Content-Encoding` yet.
- Its length is unknown or at least `zlibng_min_length`.
- Its type is in `zlibng_types`.
- The client accepts gzip, as stock gzip checks it.

Any other response is left to the rest of nginx, including stock gzip. Keeping
`gzip on;` can stay on: stock gzip still handles responses this module skips,
and the two sets of directives parse side by side (checked by
`ci/test-config.sh`). The `zstd` and `brotli` filter modules, when loaded,
take precedence over this module.

When the main `error_log` is at `debug` level, the merged values of each
location are logged at startup.

## Performance

No speed or size numbers are published yet. They will be added here with
their test conditions (hardware, nginx version, corpus, level) once measured.

## License

BSD-2-Clause. See [LICENSE](LICENSE).
