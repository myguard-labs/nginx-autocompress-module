# Contributing

## Set up

```sh
export PATH="${CARGO_HOME:-$HOME/.cargo}/bin:$HOME/.local/bin:$PATH"
ci/tools/install-tools.sh packages valgrind rust nightly deny
ci/linter/install-linters.sh
git config core.hooksPath .githooks
```

The last line lets every commit check the staged files.

## Run the checks

```sh
ci/linter/run-all.sh        # all linters
ci/run.sh                   # build, Clippy, unit tests, request tests, Valgrind
TEST_PROFILE=quick ci/run.sh build unit test   # the pull request build and tests
ci/run.sh asan fuzz         # the stages that need nightly Rust
NGINX=oldest ci/run.sh build test   # or stable, or angie
```

The CI tests are stages of `ci/run.sh`. To repeat a failed one, run the command that
the job shows. `clippy` and `unit` that are named before `test` run beside its parts,
and their output is printed with theirs.

For one request test, build first and give it the paths:

```sh
source ci/tools/env.sh
NGINX_BIN="$NGINX_BIN" MODULE_SO="$MODULE_SO" python3 ci/t/test_body.py
```

## CI

A pull request starts `.github/workflows/ci.yml`, which calls these:

- Lint: the other checkers of `ci/linter/`, among them gitleaks.
- Build&Test: nginx mainline, the module build and exported symbols, unit tests,
  and the quick request and configuration checks.
- Security Scanners: Semgrep, flawfinder and cppcheck over the source; cargo-deny
  over the dependencies.

For pull requests that change only Markdown files or `CHANGES`, lint and
security scans run on GitHub-hosted runners. The self-hosted mainline job skips
those changes unless they touch `README.md` or `docs/README.md`. Either README
triggers the usual quick mainline checks. The full Build&Test profile includes
the README example suite (`ci/t/test_readme.py`). CI Deep and manual runs of
Build&Test use that profile by default. Mixed changes keep their usual checks.

CI Deep (`ci-deep.yml`) runs monthly and on demand. It starts full Build&Test on
mainline, including Clippy, the oldest supported Rust, memory tests, optional-codec
body tests, extra builds and cache-turbo. CI Deep also builds and runs the full
request suite on nginx stable, the oldest supported nginx and Angie.
It starts Lint, CodeQL, Security Scanners, Valgrind and ASan (all servers),
Fuzzing (an hour for each compressor) and finally CI, each as a run of its own.
It also compares with nginx that has the zlib-ng patch
(`ci/run.sh comparison`), makes a coverage report, which a run on a branch compares
with the base, and builds and tests the README's
build with clang (`ci/run.sh clang`).

The coverage artifact contains per-file line and branch counts and uncovered
locations for the unit tests and real-server requests. Full request suites run
with the default codecs on each supported server. On nginx mainline, focused
unit and real-server tests also cover the single-codec and minimal builds.
Reports identify the exact source files, server and module builds, and
distinguish the release-feature module from the module with `test-directive`.
The latter can map test-only code such as `src/forced.rs`.
Each run captures the commit, owned source hashes and checked-in build input
hashes before building. Build inputs cover Cargo manifests, the lockfile and
Cargo config, the pinned tool versions, CI and build scripts, and tracked
fixtures for the measured suites. Collection rejects changes to that snapshot,
and the union requires matching source and build input identities.

Coverage uses the pinned nightly's LLVM tools for Rust branches and GCC/gcov for
`src/request.c`. The reports count unique mapped source lines. LLVM's summary
uses function mappings, which can give it a different line total. The reports
include only mapped `src/` code. A location can be absent from a profile when it
was not compiled. The union combines matching Rust source spans and C
control-flow mappings. It counts a location as covered if any contributing
profile hit it. Files without a compatible branch mapping retain separate branch
entries.

Mainline's default release build also supplies its instrumented C request object
to a standalone fixture. It runs with its own gcov data and appears as
`c-unit mainline/default/release` in the report. The union and comparator check
the release module, C object, GCC version and source and branch maps before using
the fixture data. The fixture can cover a new location. The comparator still
requires every previously covered location to stay covered in its original
profile. Bases that predate the fixture use their original profiles.

After installing the pinned nightly and its `llvm-tools` component, run the
focused smoke below. It writes reports to `target/coverage-smoke/`.

```sh
COVERAGE_SMOKE=1 NGINX=stable ci/run.sh coverage
```

To run the long tests by hand, locally or on GitHub:

```sh
ci/run.sh build valgrind              # NGINX=stable, oldest or angie for another server
ci/run.sh asan
FUZZ_SECONDS=3600 ci/run.sh fuzz
gh workflow run ci-deep.yml --ref <branch>                  # every part
gh workflow run ci-deep.yml --ref <branch> -f part=build-test # full tests on all four servers
gh workflow run ci-deep.yml --ref <branch> -f part=valgrind # one part: or asan
gh workflow run ci-deep.yml --ref <branch> -f part=fuzz -f fuzz_seconds=600
```

The local commands need the tools from "Set up"; `asan` and `fuzz` need nightly Rust.

A run of every part with an hour of fuzzing or more, and only such a run, has a
successful job "Complete run". CI Deep can start a workflow on a branch only after
the default branch has its `workflow_dispatch` trigger, and it fails when the branch
moves while it runs.

Bump versions (`bump.yml`) runs weekly: it checks the dependencies against new
security advisories, and opens a pull request with newer versions of nginx, Angie,
actions and linters, which merges by itself when the required checks are green. Newer
crates come in a second pull request, which never merges by itself. When a
scheduled run of CI Deep or Bump versions fails, an issue is opened, or the
open one gets a comment.

The weekly bump can merge after the mainline checks. Regressions that only the
compatibility servers or other Deep checks detect can reach `master` before the
next CI Deep.

The bump takes a new nginx or Angie only with a good PGP signature by a key in
`.github/scripts/release-keys/`. When a project signs with another key, the run fails:
compare the new key with the project's site, then add it to that project's file.

The pull request for crates changes `Cargo.lock` only, within the ranges of the
`Cargo.toml` files (`ci/tools/bump-cargo.sh`); `nginx-sys` and `ngx` stay at their
commit. Its text lists the crates that moved, and the newer releases that the ranges or
the oldest supported Rust keep out, such as a new minor of `brotlic`; change a range by
hand. A week without a pull request has that list in the log of the run only.

zlib-ng, libzstd and Brotli come with these crates, so a person merges it, after a
complete CI Deep run on its branch, with the fuzzers, ASan and Valgrind:

```sh
gh workflow run ci-deep.yml --ref bump/crates-<date>
ci/tools/release-check.sh <head commit of the branch>    # exit 0: that run is there
```

While such a pull request is open, the weekly run opens no other and does not touch its
branch; it adds a comment with what it found. Close it to get a new one.

The versions and checksums of what CI downloads are in `.github/versions.env`. Three
kinds are elsewhere: `ci/tools/build-filter.sh` names the commits that it fetches,
`ci/linter/install-linters.sh` has the version and checksum of actionlint and gitleaks, and
`ci/t/http3-requirements.txt` pins the HTTP/3 test client from PyPI, with its dependencies, by
version and hash; it is moved by hand.

## Compressors

`src/codec/mod.rs` has the rules that every compressor keeps, and `ci/unit/src/contract.rs`
the tests for them. The module has gzip and deflate from zlib-ng, and two more that are cargo
features, both on by default:

- `zstd`: libzstd through the crate `zstd-safe`, both with a BSD licence. The feature also
  has the dictionaries for it: `src/dcz.rs` and `src/dictionaries.rs`, with the crates
  `base64`, `rustix` and `sha2`, all under the MIT licence or Apache 2.0.
- `brotli`: Google's encoder through the crate `brotlic`, both with the MIT licence.

`licenses/` has the licence texts of the three C libraries. When a new version of one changes
its text, copy it again.

The request tests of the header, the protocol, the body, HTTP/2 and the time slice run for each
coding. `CODING=zstd`, `br` or `deflate` in front of such a test chooses one; without it the test
is about `gzip on`. `ci/t/codings.py` has the decoders.

## Release

A release needs a complete green CI Deep on the exact commit to be released, with the
job "Complete run". A run on another commit does not count, and neither does a partial
run: one part, or less than an hour of fuzzing. A commit added after the run needs a
new run.

```sh
gh workflow run ci-deep.yml --ref master
ci/tools/release-check.sh "$(git rev-parse <commit>)"   # exit 0: that run is there
```

The script only reads from GitHub. It does not approve a release or a tag; that is
decided apart from it.

## Where things are

How it works, and why it is made this way, is in [docs/README.md](docs/README.md).

```text
src/                    the module
docs/                   the technical description
licenses/               the licences of the libraries in the module
.cargo/config.toml      CFLAGS of a plain build, for link-time optimisation, and the
                        defines that the compressors need in every build
build.rs                compiles src/request.c, chooses the linker for that
ci/run.sh               the stages that CI runs
ci/t/                   request tests: a real nginx, real sockets; bench.py; compare-modes.py,
                        which compares configurations under the same traffic (--help)
ci/unit/                unit tests of what needs no nginx: src/cache.rs, src/codec/,
                        src/accept.rs, src/choose.rs, src/dcz.rs, src/dictionaries.rs,
                        src/load.rs, src/types.rs, src/legacy/values.rs
ci/fuzz/                fuzzers of src/cache.rs with src/codec/, and of src/accept.rs with
                        src/dcz.rs; regressions/ has inputs that failed
ci/tools/               builds nginx, installs tools, checks memory, bumps versions,
                        makes the cost table
ci/linter/              the linters, see its README
.github/versions.env    pinned versions and checksums
.github/scripts/        finds newer nginx and Angie; the keys that sign them
```

## Rules

- A new test must fail when the code it covers is broken. Try that, and say in the
  test what makes it fail.
- A change of behaviour, a directive, a file or a part of CI comes with its change of
  `docs/README.md` in the same pull request. `ci/linter/lint-docs.sh` finds what that page does
  not name; whether its reasons still hold is for you to check.
- An input that a fuzzer finds goes into `ci/fuzz/regressions/` as a `.bin` file, one
  for `accept`, `brotli` or `zstd` into the directory of that name there. Text is a `.txt` file.
- With `autocompress on` the module chooses for itself, so a test cannot set a level. For
  that there is a second build in `testing/`, with the cargo feature `test-directive`. It
  has the directive `autocompress_test` (`src/forced.rs`), and `ci/t/harness.py` loads it
  for a configuration that has it. The build fails if the released module has it too.
- The cost table in `src/choose.rs` is made from `ci/tools/codec-costs.csv`. After a new
  measurement put it there, with its date and CPU, and run `ci/tools/cost-table.py`. A
  unit test fails if the two differ.
- A new workflow with tests must be started by `ci-deep.yml`, and be called by
  `ci.yml` if a pull request is to run it. Keep the CI status badge at the top of
  the README, between the title and the next heading, and list each workflow with
  runs of its own there, except `bump.yml`, which tests nothing. Use simple
  Markdown links with plain-text labels and README-relative `.github/workflows/`
  paths in prose or top-level lists. Indent wrapped lines with two spaces.
  Keep task lists, nested lists, tables and complex links in other sections.
  Put each Actions badge on its own line and link the CI badge to the CI run list.
