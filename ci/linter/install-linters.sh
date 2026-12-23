#!/usr/bin/env bash
# ci/linter/install-linters.sh -- install every linter ci/linter/ needs.
#
# Order of preference, per tool: apt-get (distro-managed, no PEP 668 fight)
# -> pipx/pip (Python tools apt does not carry) -> upstream binary (actionlint,
# gitleaks)
# -> ci/tools/install-tools.sh (rustfmt, cargo-deny). Nothing here is a silent
# skip: a tool that fails to install prints why and the script exits non-zero,
# so a half-installed toolchain cannot masquerade as a working gate.
#
# Usage:
#   ci/linter/install-linters.sh            install what is missing
#   ci/linter/install-linters.sh --check    report only, install nothing
#   ci/linter/install-linters.sh --force    reinstall even if present
#
# Needs sudo for the apt-get step. The pipx step installs into pipx's bin
# directory, usually ~/.local/bin. In a GitHub job (GITHUB_PATH set) the
# script puts that directory first on PATH, also for the later steps.
# Elsewhere, put it on PATH yourself.
#
# Side effects: apt-get install, pipx install, rustup, one curl of the
# actionlint release tarball into /usr/local/bin, and in a GitHub job one
# line in $GITHUB_PATH.
#
# Extend: add a line to the APT/PIPX lists. Anything needing a bespoke
# install gets its own function at the bottom, next to install_actionlint.

set -uo pipefail

CHECK=0 FORCE=0
case "${1:-}" in
    --check) CHECK=1 ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    "") ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
esac

SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO="sudo"

# tool<TAB>apt package -- checked with command -v <tool>
APT_TOOLS=(
    "shellcheck:shellcheck"      # sh/bash
    "cppcheck:cppcheck"          # C
    "flawfinder:flawfinder"      # C, risky-API scan
    "yamllint:yamllint"          # YAML
)
# Python IMPORTS, not executables, so `command -v` cannot see them and they
# need their own list -- checked with `python3 -c "import <mod>"`.
#
# PyYAML is a hard requirement of ci/linter/workflow_policy.py, which refuses
# to run without it rather than falling back to a regex scan. Every policy
# check it makes was bypassable by valid YAML while it parsed workflows by
# regex, so "degrade quietly to the old behaviour" is the one option that is
# worse than failing the job.
PY_MODULES=(
    "yaml:python3-yaml"          # ci/linter/workflow_policy.py
)
# Not in Debian/Ubuntu at the versions this repo targets -> Python packaging.
# pipx, not pip: PEP 668 marks the system interpreter externally-managed, so a
# bare `pip3 install` fails on Debian 12+ and `--break-system-packages` is a
# worse answer than an isolated venv per tool.
PIPX_TOOLS=(
    "ruff:ruff==0.17.8"                # Python lint + format check, pinned:
                                      # an unpinned ruff changes findings under
                                      # you and local stops matching CI, same
                                      # reasoning as the semgrep pin below.
    "zizmor:zizmor"                   # GitHub Actions security audit. Not
                                      # pinned: its rule set is the point, and a
                                      # frozen security scanner stops finding
                                      # what it was added for. A new rule going
                                      # red is a finding to triage, not drift.
    "semgrep:semgrep==1.190.0"        # C, pinned to the CI version on purpose:
                                      # an unpinned semgrep changes findings
                                      # under you and local stops matching CI.
    "codespell:codespell"             # ci/linter/lint-spelling.sh. Unpinned: the
                                      # dictionary is the point, and a new entry
                                      # going red is one typo to fix, not drift.
    "pre-commit:pre-commit"           # .githooks/pre-commit runs the
                                      # .pre-commit-config.yaml hooks too, and
                                      # treats its absence as exit 2 rather than
                                      # skipping the secret and C SAST gates.
)
have() { command -v "$1" >/dev/null 2>&1; }
step() { printf '\n== %s\n' "$*"; }
rc=0

report() {
    local path
    if path=$(command -v "$1" 2>/dev/null); then
        printf '%-14s %s\n' "$1" "$path"
    else
        printf '%-14s MISSING\n' "$1"
        rc=1
    fi
}

have_mod() { python3 -c "import $1" >/dev/null 2>&1; }

if [ "$CHECK" -eq 1 ]; then
    step "linter status"
    for e in "${APT_TOOLS[@]}" "${PIPX_TOOLS[@]}"; do report "${e%%:*}"; done
    report actionlint
    report gitleaks
    report rustfmt
    report cargo-deny
    for e in "${PY_MODULES[@]}"; do
        mod="${e%%:*}"
        if have_mod "$mod"; then
            printf '%-14s ok (python module)\n' "$mod"
        else
            printf '%-14s MISSING (apt: %s)\n' "$mod" "${e##*:}"
            rc=1
        fi
    done
    exit "$rc"
fi

step "apt-get"
NEED=()
for e in "${APT_TOOLS[@]}"; do
    tool="${e%%:*}"; pkg="${e##*:}"
    if [ "$FORCE" -eq 1 ] || ! have "$tool"; then NEED+=("$pkg"); fi
done
for e in "${PY_MODULES[@]}"; do
    mod="${e%%:*}"; pkg="${e##*:}"
    if [ "$FORCE" -eq 1 ] || ! have_mod "$mod"; then NEED+=("$pkg"); fi
done
if [ "${#NEED[@]}" -gt 0 ]; then
    echo "installing: ${NEED[*]}"
    $SUDO apt-get update -qq || rc=1
    $SUDO apt-get install -y --no-install-recommends "${NEED[@]}" || rc=1
else
    echo "nothing to do"
fi
# apt installs for the system's python3. A virtualenv or another python3 first
# on PATH does not see those packages.
for e in "${PY_MODULES[@]}"; do
    mod="${e%%:*}"
    if ! have_mod "$mod"; then
        echo "$(command -v python3 || echo "python3 (not on PATH)") cannot import $mod" >&2
        rc=1
    fi
done

step "pipx"
have pipx || $SUDO apt-get install -y --no-install-recommends pipx || rc=1
# A self-hosted runner can have older copies on PATH and lack pipx's bin
# directory there. This comes before the loop, so the loop tests the PATH that
# the linters get.
if [ -n "${GITHUB_PATH:-}" ]; then
    if bin="$(pipx environment --value PIPX_BIN_DIR)" && [ -n "$bin" ]; then
        export PATH="$bin:$PATH"
        printf '%s\n' "$bin" >> "$GITHUB_PATH" || rc=1
    else
        echo "pipx gives no bin directory (PIPX_BIN_DIR)" >&2
        rc=1
    fi
fi
# A pinned spec (tool==version) must end up at THAT version, so presence of the
# binary is not enough to skip the install: `have semgrep` is true for any
# version, including the one the pin was just bumped away from. Compare the
# installed version against the pin and reinstall when it differs.
#
# --force is required on the reinstall path. A bare `pipx install` against an
# existing venv prints "already seems to be installed", keeps the old version
# and exits 0 -- so the previous `pipx install || pipx install --force` fallback
# could never fire, and the pin silently never moved.
for e in "${PIPX_TOOLS[@]}"; do
    tool="${e%%:*}"; spec="${e#*:}"
    want="" ; case "$spec" in *==*) want="${spec##*==}" ;; esac
    need=0
    if [ "$FORCE" -eq 1 ] || ! have "$tool"; then
        need=1
    elif [ -n "$want" ]; then
        # Unpinned tools (zizmor) have no target version to compare against and
        # are intentionally left at whatever is installed.
        got="$("$tool" --version 2>/dev/null | head -1)"
        # --version output varies (bare "1.2.3" vs "tool 1.2.3"); match the
        # version as a whole word rather than assuming a format.
        case " $got " in *" $want "*) ;; *) need=1 ;; esac
    fi
    if [ "$need" -eq 1 ]; then
        echo "installing: $spec"
        pipx install --force "$spec" || rc=1
        # pipx installs into its own directory. An older copy earlier on PATH
        # still wins, so check which version runs now.
        if [ -n "$want" ]; then
            hash -r
            got="$("$tool" --version 2>/dev/null | head -1)"
            case " $got " in
                *" $want "*) ;;
                *) echo "$tool: want $want, but $(command -v "$tool" || echo "nothing on PATH")" \
                        "reports '$got'" >&2
                   rc=1 ;;
            esac
        fi
    fi
done

install_actionlint() {
    # No apt package on the target releases and no pip/cpan equivalent: a Go
    # binary from the upstream release, pinned by version AND sha256.
    #
    # The digest is COMPARED, not printed. Printing `sha256sum` and moving on
    # reads as a verification step but installs whatever arrived -- worse than
    # no check, because it stops anyone from adding a real one. Version and
    # digest sit on adjacent lines for the same reason .github/versions.env
    # does it: a version must not be able to move while its digest stays behind.
    # From the upstream release's actionlint_<ver>_checksums.txt.
    local ver="1.7.12"
    local sha="8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8"
    local tmp
    tmp="$(mktemp -d)"
    curl -fsSL -o "$tmp/al.tgz" \
        "https://github.com/rhysd/actionlint/releases/download/v${ver}/actionlint_${ver}_linux_amd64.tar.gz" || return 1
    if ! printf '%s  %s\n' "$sha" "$tmp/al.tgz" | sha256sum -c - >/dev/null 2>&1; then
        echo "actionlint ${ver}: sha256 mismatch" >&2
        echo "  expected: $sha" >&2
        echo "  got:      $(sha256sum < "$tmp/al.tgz" | cut -d' ' -f1)" >&2
        rm -rf "$tmp"
        return 1
    fi
    tar -xzf "$tmp/al.tgz" -C "$tmp" actionlint || return 1
    $SUDO install -m0755 "$tmp/actionlint" /usr/local/bin/actionlint || return 1
    rm -rf "$tmp"
}

step "actionlint"
if [ "$FORCE" -eq 1 ] || ! have actionlint; then
    install_actionlint || { echo "actionlint install failed" >&2; rc=1; }
else
    echo "present: $(command -v actionlint)"
fi

install_gitleaks() {
    # A release binary like actionlint: pinned by version AND sha256, from the
    # release's gitleaks_<ver>_checksums.txt.
    local ver="8.30.1"
    local sha="551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
    local tmp
    tmp="$(mktemp -d)"
    curl -fsSL --retry 3 --max-time 300 -o "$tmp/gl.tgz" \
        "https://github.com/gitleaks/gitleaks/releases/download/v${ver}/gitleaks_${ver}_linux_x64.tar.gz" || return 1
    if ! printf '%s  %s\n' "$sha" "$tmp/gl.tgz" | sha256sum -c - >/dev/null 2>&1; then
        echo "gitleaks ${ver}: sha256 mismatch" >&2
        rm -rf "$tmp"
        return 1
    fi
    tar -xzf "$tmp/gl.tgz" -C "$tmp" gitleaks || return 1
    $SUDO install -m0755 "$tmp/gitleaks" /usr/local/bin/gitleaks || return 1
    rm -rf "$tmp"
}

step "gitleaks"
if [ "$FORCE" -eq 1 ] || ! have gitleaks; then
    install_gitleaks || { echo "gitleaks install failed" >&2; rc=1; }
else
    echo "present: $(command -v gitleaks)"
fi

step "Rust tools"
if [ "$FORCE" -eq 1 ] || ! have rustfmt || ! have cargo-deny; then
    "$(dirname "$0")/../tools/install-tools.sh" rust deny || rc=1
else
    echo "nothing to do"
fi

step "result"
if [ "$rc" -ne 0 ]; then
    echo "one or more installs FAILED -- ci/linter/ is not fully armed" >&2
    exit 1
fi
echo "all linters installed; verify with: ci/linter/install-linters.sh --check"
