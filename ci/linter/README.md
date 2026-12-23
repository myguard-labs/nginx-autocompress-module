# Linters

`run-all.sh` runs every `lint-*.sh` here, in parallel. The commit hook runs it on the
staged files, as they are on disk; CI runs it on the whole commit. Exit status: 0
clean, 1 findings, 2 a tool is missing or nothing was selected.

```sh
ci/linter/install-linters.sh            # --check only reports what is missing
ci/linter/run-all.sh                    # all files; --staged for the staged ones
LINT_ONLY="sh python" ci/linter/run-all.sh
```

| Checker | Looks at | With | In CI |
| --- | --- | --- | --- |
| `rust` | `*.rs` | rustfmt, Semgrep `p/rust` from WARNING | Security Scanners |
| `c` | `src/*.c` | flawfinder from level 4, cppcheck, Semgrep `p/c` and `p/security-audit` from WARNING | Security Scanners |
| `deps` | `Cargo.lock`, `deny.toml` | cargo-deny | Security Scanners |
| `nginx` | `src/*.c` | nginx's conventions, such as no `malloc` | Lint |
| `python` | `*.py` | ruff, check and format | Lint |
| `sh` | shell scripts | shellcheck from warning | Lint |
| `yaml` | `*.yml` | yamllint, actionlint, zizmor (pedantic) | Lint |
| `spelling` | all text | codespell | Lint |
| `ci-runners` | workflows | only GitHub's runners or the `POOL` variable, no `pull_request_target` | Lint |
| `ci-cadence` | workflows | only `ci.yml` starts on a pull request | Lint |
| `ci-deep` | workflows, `ci/run.sh`, `ci/tools/env.sh` | CI Deep has every stage, every job of `ci.yml` and every server | Lint |
| `ci-secrets` | workflows | secrets are passed by name | Lint |
| `docs-drift` | workflows, README | a badge for every workflow with runs of its own and none for one without, no link to a missing one | Lint |
| `gitleaks` | the tracked files | gitleaks, pinned in `install-linters.sh` | Lint |

Clippy needs a built nginx, so it is a stage of `ci/run.sh` instead.

`selftest.sh` shows that the checks can fail: it runs the workflow checks on the wrong
workflows in `fixtures/`, and compares the list of checkers with what CI runs.

The scripts come from
[nginx-skeleton-module](https://github.com/myguard-labs/nginx-skeleton-module).
`rust` and `deps` are new here. Not taken over: `perl`, `ci-ports` (the tests use free
ports) and the two that check the skeleton itself.
