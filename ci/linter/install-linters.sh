#!/usr/bin/env bash
# Install every linter that ci/linter/ needs: apt-get, then pipx, then a release
# binary, then ci/tools/install-tools.sh. A tool that cannot be installed is an error.
#
# Usage:
#   ci/linter/install-linters.sh            install what is missing
#   ci/linter/install-linters.sh --check    report only, install nothing
#   ci/linter/install-linters.sh --force    reinstall even if present
#
# LINT_ONLY="c sh", as for run-all.sh: only what these checkers run. Unset: all, and
# pre-commit.
#
# Needs sudo for apt-get. pipx installs into its bin directory, usually
# ~/.local/bin; in a GitHub job the script puts that first on PATH.

set -uo pipefail

CHECK=0 FORCE=0
case "${1:-}" in
    --check) CHECK=1 ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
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
# Python imports, checked with python3 -c "import <mod>". workflow_policy.py refuses
# to run without PyYAML.
PY_MODULES=(
    "yaml:python3-yaml"          # ci/linter/workflow_policy.py
)
# pipx, not pip: the system Python is externally managed (PEP 668).
# A pin keeps local lint and CI the same. zizmor and codespell are not pinned: new
# rules and words are the point. .githooks/pre-commit needs pre-commit.
PIPX_TOOLS=(
    "ruff:ruff==0.17.8"
    "zizmor:zizmor"
    "semgrep:semgrep==1.190.0"
    "codespell:codespell"
    "pre-commit:pre-commit"
)
# What each checker runs. actionlint runs shellcheck over the run: blocks, and says
# nothing if it is not there. A new lint-<name>.sh needs a line here.
tools_of() {
    case "$1" in
        c) echo cppcheck flawfinder semgrep ;;
        deps) echo cargo-deny ;;
        gitleaks) echo gitleaks ;;
        docs | nginx) ;;
        python) echo ruff ;;
        rust) echo rustfmt semgrep ;;
        sh) echo shellcheck ;;
        spelling) echo codespell ;;
        workflows) echo python3-yaml ;;
        yaml) echo yamllint actionlint shellcheck zizmor ;;
        *) echo "unknown checker in LINT_ONLY: $1" >&2; return 2 ;;
    esac
}
WANTED=" "
for c in ${LINT_ONLY:-}; do
    tools="$(tools_of "$c")" || exit 2
    WANTED+="$tools "
done
# wanted <tool>: whether one of the checkers runs it.
wanted() { [ -z "${LINT_ONLY:-}" ] || [[ $WANTED == *" $1 "* ]]; }
# keep <array>: only its wanted entries, each <tool or package>[:<more>].
keep() {
    local -n list="$1"
    local e out=()
    for e in "${list[@]}"; do
        ! wanted "${e%%:*}" || out+=("$e")
    done
    list=("${out[@]}")
}
keep APT_TOOLS
keep PIPX_TOOLS
# By package name: yaml is a checker too.
[ -z "${LINT_ONLY:-}" ] || wanted python3-yaml || PY_MODULES=()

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
    for tool in actionlint gitleaks rustfmt cargo-deny; do
        ! wanted "$tool" || report "$tool"
    done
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

if [ "${#PIPX_TOOLS[@]}" -gt 0 ]; then
    step "pipx"
    have pipx || $SUDO apt-get install -y --no-install-recommends pipx || rc=1
    # A self-hosted runner can have older copies on PATH without pipx's bin directory.
    # This comes before the loop, so the loop tests the PATH that the linters get.
    if [ -n "${GITHUB_PATH:-}" ]; then
        if bin="$(pipx environment --value PIPX_BIN_DIR)" && [ -n "$bin" ]; then
            export PATH="$bin:$PATH"
            printf '%s\n' "$bin" >> "$GITHUB_PATH" || rc=1
        else
            echo "pipx gives no bin directory (PIPX_BIN_DIR)" >&2
            rc=1
        fi
    fi
    # A pinned tool must be at that version, not only present. --force, because a plain
    # pipx install keeps an existing older version and exits 0.
    for e in "${PIPX_TOOLS[@]}"; do
        tool="${e%%:*}"; spec="${e#*:}"
        want="" ; case "$spec" in *==*) want="${spec##*==}" ;; esac
        need=0
        if [ "$FORCE" -eq 1 ] || ! have "$tool"; then
            need=1
        elif [ -n "$want" ]; then
            got="$("$tool" --version 2>/dev/null | head -1)"
            # The output of --version varies: match the version as a whole word.
            case " $got " in *" $want "*) ;; *) need=1 ;; esac
        fi
        if [ "$need" -eq 1 ]; then
            echo "installing: $spec"
            pipx install --force "$spec" || rc=1
            # An older copy earlier on PATH still wins.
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
fi

# install_release <name> <version> <sha256> <url>: the program <name> from a release's
# tarball, into /usr/local/bin. Nothing is unpacked before the checksum matches.
install_release() {
    local name="$1" ver="$2" sha="$3" url="$4" tmp status=1
    wanted "$name" || return 0
    step "$name"
    if [ "$FORCE" -ne 1 ] && have "$name"; then
        echo "present: $(command -v "$name")"
        return
    fi
    tmp="$(mktemp -d)" || { echo "$name install failed" >&2; rc=1; return; }
    if curl -fsSL --retry 3 --max-time 300 -o "$tmp/release.tgz" "$url"; then
        if ! printf '%s  %s\n' "$sha" "$tmp/release.tgz" | sha256sum -c - >/dev/null 2>&1; then
            echo "$name $ver: sha256 mismatch" >&2
            echo "  expected: $sha" >&2
            echo "  got:      $(sha256sum < "$tmp/release.tgz" | cut -d' ' -f1)" >&2
        elif tar -xzf "$tmp/release.tgz" -C "$tmp" "$name" &&
            $SUDO install -m0755 "$tmp/$name" "/usr/local/bin/$name"; then
            status=0
        fi
    fi
    rm -rf "${tmp:?}"
    [ "$status" -eq 0 ] || { echo "$name install failed" >&2; rc=1; }
}

# Each version and sha256 is from the release's <name>_<version>_checksums.txt.
ver=1.7.12 sha=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
install_release actionlint "$ver" "$sha" \
    "https://github.com/rhysd/actionlint/releases/download/v${ver}/actionlint_${ver}_linux_amd64.tar.gz"
ver=8.30.1 sha=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
install_release gitleaks "$ver" "$sha" \
    "https://github.com/gitleaks/gitleaks/releases/download/v${ver}/gitleaks_${ver}_linux_x64.tar.gz"

step "Rust tools"
# The Rust parts that are missing. A developer gets all of Rust, a CI job what it runs.
parts=()
if wanted rustfmt && { [ "$FORCE" -eq 1 ] || ! have rustfmt; }; then parts+=(rustfmt); fi
if wanted cargo-deny && { [ "$FORCE" -eq 1 ] || ! have cargo-deny; }; then
    # cargo-deny runs cargo.
    wanted rustfmt && parts=(rustfmt deny) || parts=(stable deny)
fi
[ "${#parts[@]}" -eq 0 ] || [ -n "${LINT_ONLY:-}" ] || parts=(rust deny)
if [ "${#parts[@]}" -gt 0 ]; then
    "$(dirname "$0")/../tools/install-tools.sh" "${parts[@]}" || rc=1
else
    echo "nothing to do"
fi

step "result"
if [ "$rc" -ne 0 ]; then
    echo "one or more installs FAILED -- ci/linter/ is not fully armed" >&2
    exit 1
fi
echo "linters installed; verify with: ci/linter/install-linters.sh --check"
