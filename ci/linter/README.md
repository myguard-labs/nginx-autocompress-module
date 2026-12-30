# Linters

`run-all.sh` runs every `lint-*.sh` here, in parallel. The commit hook runs it on the
staged files, as they are on disk; CI runs it on the whole commit. Exit status: 0
clean, 1 findings, 2 a tool is missing or nothing was selected.

```sh
ci/linter/install-linters.sh            # --check only reports what is missing
LINT_ONLY="sh python" ci/linter/install-linters.sh   # only what these checkers run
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
| `spelling` | all text | codespell; the module's old name, allowed only as `old-name-allow.txt` says | Lint |
| `workflows` | workflows, README, `ci/run.sh`, `ci/tools/env.sh` | `workflow_policy.py`: only GitHub's runners or the `POOL` variable, no `pull_request_target`; only `ci.yml` starts on a pull request; CI Deep has every stage, every job of `ci.yml` and every server; a called workflow gets no secret; a badge at the top of the README for every workflow with runs of its own, except `bump.yml`, and none for one without, no link to a missing one | Lint |
| `docs` | `docs/README.md` | `lint-docs.sh`: the page names every source file, directive, stage, workflow, request test and script of `ci/tools/`, and no path that is not there | Lint |
| `gitleaks` | what is staged | gitleaks, pinned in `install-linters.sh` | Lint |

Clippy needs a built nginx, so it is a stage of `ci/run.sh` instead.

`selftest.sh` shows that the checks can fail: it runs the tests of the workflow checks
(`test_workflow_policy.py`) and compares the list of checkers with what CI runs. It also
fails when a file under `ci/` that `ci/`, `.github/` or `.githooks/` names does not exist.
