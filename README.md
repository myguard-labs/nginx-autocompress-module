# nginx-filter-zlibng2-module

A small nginx dynamic module, written in Rust, that compresses HTTP responses
to gzip with [zlib-ng](https://github.com/zlib-ng/zlib-ng) 2.x.

**Status: planning. There is no usable code yet.**

## Goals

- Works with an unpatched nginx. The stock gzip module stays compiled in and
  can stay enabled; it still handles whatever this module does not.
- Faster than stock gzip for typical web responses, without larger output at
  the default level.
- Small: a handful of directives and as little custom code as possible.

## Out of scope

Decompression (`gunzip`), compressed access logs and `gzip_static` keep using
nginx's own code.

## License

BSD-2-Clause. See [LICENSE](LICENSE).
