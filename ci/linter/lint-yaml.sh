#!/usr/bin/env bash
# yamllint over every YAML file (warnings do not fail it), and actionlint and zizmor
# over the workflows. actionlint reads syntax, zizmor the attack surface: pedantic,
# because the default persona passes here, and offline, as a hook has no token.
# An inapplicable finding gets a # zizmor: ignore[rule] at its line, with the reason.
#
# The -ignore below: GitHub reads uses: $/... as this repository and zizmor wants it,
# actionlint 1.7.12 does not know it. SHELLCHECK_OPTS: the level of lint-sh.sh.
#
# Usage: ci/linter/lint-yaml.sh [files...]   Env: LINT_MODE=staged|all

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

select_files '\.ya?ml$' "$@"
[ "${#FILES[@]}" -gt 0 ] || { echo "lint-yaml: no YAML files to check"; exit 0; }

echo "lint-yaml: ${#FILES[@]} file(s)"
rc=0

need yamllint "apt-get install yamllint"
say "yamllint"
yamllint "${FILES[@]}" || rc=1

WF=()
for f in "${FILES[@]}"; do
    if [[ $f == .github/workflows/* ]]; then WF+=("$f"); fi
done
if [ "${#WF[@]}" -gt 0 ]; then
    need actionlint "go install github.com/rhysd/actionlint/cmd/actionlint@latest  (see install-linters.sh)"
    say "actionlint (${#WF[@]} workflow(s))"
    SHELLCHECK_OPTS=-Swarning \
        actionlint -ignore 'reusable workflow call "\$/\.github/workflows/[a-z-]+\.yml" at "uses" is not following' \
        "${WF[@]}" || rc=1

    need zizmor "pipx install zizmor"
    say "zizmor (workflow security, pedantic)"
    zizmor --offline --persona=pedantic --no-progress "${WF[@]}" || rc=1
fi

exit "$rc"
