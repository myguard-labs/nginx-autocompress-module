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
NGINX=oldest ci/run.sh build test   # or stable, or angie
```

The CI tests are stages of `ci/run.sh`. To repeat a failed one, run the command that
the job shows.

For one request test, build first and give it the paths:

```sh
source ci/tools/env.sh
NGINX_BIN="$NGINX_BIN" MODULE_SO="$MODULE_SO" python3 ci/t/test_body.py
```

## CI

A pull request starts `.github/workflows/ci.yml`, which calls these:

- Lint: the other checkers of `ci/linter/`.
- Build&Test: Clippy, the oldest and the newest supported Rust, unit tests, and all
  request tests on nginx mainline.
- Security Scanners: Semgrep, flawfinder and cppcheck over the source; cargo-deny
  over the dependencies.
- Fuzzing: inputs that failed before, then a minute of new ones: many responses
  through the same compressors, some cut off.
- Valgrind: the request tests with nginx under Valgrind.
- CodeQL: CodeQL over the Rust code; it also runs monthly.
- ASan: the request tests with AddressSanitizer in nginx, the module and zlib-ng.

CI Deep (`ci-deep.yml`) runs monthly: all tests on nginx stable and on the oldest
supported version, an hour of fuzzing, and a coverage report. Bump versions
(`bump.yml`) runs weekly: it checks the dependencies against new security
advisories, and opens a pull request with newer versions of nginx, actions and
linters, which merges by itself when the required checks are green.

The versions and checksums of what CI downloads are in `.github/versions.env`. Two
kinds are elsewhere: `ci/tools/build-zstd.sh` and `ci/tools/build-brotli.sh` name the
commits that they fetch, and `ci/linter/install-linters.sh` has the version and
checksum of actionlint.

## Where things are

```text
src/                    the module
ci/run.sh               the stages that CI runs
ci/t/                   request tests: a real nginx, real sockets; bench.py
ci/unit/                unit tests of src/cache.rs, which needs no nginx
ci/fuzz/                fuzzer of src/cache.rs; regressions/ has inputs that failed
ci/tools/               builds nginx, installs tools, checks memory, bumps versions
ci/linter/              the linters, see its README
.github/versions.env    pinned versions and checksums
```

## Rules

- A new test must fail when the code it covers is broken. Try that, and say in the
  test what makes it fail.
- An input that the fuzzer finds goes into `ci/fuzz/regressions/` as a `.bin` file.
- A new workflow must be called by `ci.yml`, unless it runs on a schedule. One with
  runs of its own needs a badge in the README.
