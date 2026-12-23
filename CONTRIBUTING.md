# Contributing

## Set up

```sh
export PATH="${CARGO_HOME:-$HOME/.cargo}/bin:$HOME/.local/bin:$PATH"
ci/tools/install-tools.sh packages rust nightly deny
ci/linter/install-linters.sh
git config core.hooksPath .githooks
```

The last line lets every commit check the staged files.

## Run the checks

```sh
ci/linter/run-all.sh        # all linters
ci/run.sh                   # build, Clippy, unit tests, request tests, Valgrind
ci/run.sh asan fuzz         # the stages that need nightly Rust
NGINX=oldest ci/run.sh build test
```

The CI tests are stages of `ci/run.sh`. To repeat a failed one, run the command that
the job shows.

For one request test, build first and give it the paths:

```sh
source ci/tools/env.sh
NGINX_BIN="$NGINX_BIN" MODULE_SO="$MODULE_SO" python3 ci/t/test_body.py
```

## Where things are

```text
src/                    the module
ci/run.sh               the stages that CI runs
ci/t/                   request tests: a real nginx, real sockets; bench.py
ci/unit/                unit tests of src/cache.rs, which needs no nginx
ci/fuzz/                fuzzer of src/cache.rs; regressions/ has inputs that failed
ci/tools/               builds nginx, installs tools, checks memory, bumps versions
ci/linter/              the linters, see its README
.github/versions.env    every pinned version and checksum
```

## Rules

- A new test must fail when the code it covers is broken. Try that, and say in the
  test what makes it fail.
- An input that the fuzzer finds goes into `ci/fuzz/regressions/` as a `.bin` file.
- A new workflow needs a row in the README and must be called by `ci.yml`, unless it
  runs on a schedule.
