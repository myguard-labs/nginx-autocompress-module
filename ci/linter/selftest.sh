#!/usr/bin/env bash
# ci/linter/selftest.sh -- negative controls for the lint gate itself.
#
# The gate is the thing that decides whether everything else is allowed to
# land, so "the gate ran and said clean" has to be distinguishable from "the
# gate ran nothing and said clean". That distinction is not observable from a
# green lint job: a selector typo used to make run-all.sh print
# "== all linters clean ==" and exit 0 having executed zero checkers.
#
# Every case here asserts the FAILING direction -- a check that only ever
# asserts the passing direction cannot detect its own disarming.
#
# Usage:  ci/linter/selftest.sh
# Exit:   0 all controls held, 1 one or more did not.
#
# Runs in about a second: no linter needs to be installed (LINT_ONLY values are
# either bogus or rejected before dispatch; lint-nginx.sh is plain grep).
#
# Extend: add a case() line. Keep each case asserting a specific exit status,
# and prefer a case where the OLD, broken behaviour would have passed.

set -uo pipefail

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT" || exit 2

rc=0

# case <expected-exit> <description> -- command...
case_() {
    local want="$1" desc="$2"; shift 2
    local out got
    out="$("$@" 2>&1)"; got=$?
    if [ "$got" -eq "$want" ]; then
        echo "ok   $desc (exit $got)"
    else
        echo "FAIL $desc: expected exit $want, got $got" >&2
        echo "$out" | sed 's/^/       | /' >&2
        rc=1
    fi
}

# The regression itself: an unmatched selector must be "could not run" (2),
# not "clean" (0).
case_ 2 "unknown LINT_ONLY exits 2" \
    env LINT_ONLY=nosuchchecker ci/linter/run-all.sh

# ...including when only SOME of the listed names are bogus in a way that
# leaves nothing selected.
case_ 2 "LINT_ONLY of only-bogus names exits 2" \
    env LINT_ONLY="c-lang shellscript" ci/linter/run-all.sh

# The error names the offending value and the known checkers, or nobody can
# act on it.
# Captured first, not piped into grep: `set -o pipefail` would otherwise hand
# the pipeline run-all.sh's exit 2 and the assertion would read as failed no
# matter what the message said.
msg="$(env LINT_ONLY=nosuchchecker ci/linter/run-all.sh 2>&1)"
if printf '%s\n' "$msg" | grep -q 'matched no checker; known: .*sh'; then
    echo "ok   unmatched-selector message names value and known checkers"
else
    echo "FAIL unmatched-selector message is not actionable" >&2
    rc=1
fi

# Positive control: the selector still selects. --list is used rather than a
# real run so this stays independent of which linters are installed.
case_ 0 "--list works" ci/linter/run-all.sh --list

# ----------------------------------------------------------------------------
# workflow_policy.py -- the red path of each policy check.
#
# Every fixture below encodes a bypass that VALID YAML used to walk straight
# through while the checks parsed workflows by regex. Each was verified in both
# directions when it was written: red on the current parser, green on the
# regex one. They are committed rather than planted in .github/workflows/ at
# runtime so no cleanup failure can leave a probe workflow in the live tree.
#
# Extend: add a fixture directory with its own .github/workflows/ and a README
# stating which bypass it encodes, then a policy_ line here.

policy_() {  # policy_ <expected-exit> <fixture> <subcommand>
    local want="$1" fixture="$2" cmd="$3"
    case_ "$want" "policy $cmd: $fixture" \
        env "WORKFLOW_POLICY_ROOT=ci/linter/fixtures/policy/$fixture" \
        python3 ci/linter/workflow_policy.py "$cmd"
}

# policy_msg_ <fixture> <subcommand> <grep-ere> -- red, and red for the STATED
# reason.
#
# Exit status alone cannot tell a finding from a crash: an uncaught
# AttributeError also exits 1, so a fixture asserting only `1` stays green when
# the branch it covers is replaced by a traceback. That is not hypothetical --
# deleting the `isinstance(spec, dict)` guard in check_secrets() made
# secrets-untyped die on `None.get()` and every exit-1 control still passed.
# Use this wherever the guard under test is what stops a crash.
#
# Captured first, not piped: pipefail would hand the pipeline the checker's
# exit 1 and the assertion would read as failed whatever the message said.
policy_msg_() {
    local fixture="$1" cmd="$2" want_re="$3" out got
    out="$(env "WORKFLOW_POLICY_ROOT=ci/linter/fixtures/policy/$fixture" \
        python3 ci/linter/workflow_policy.py "$cmd" 2>&1)"; got=$?
    if [ "$got" -eq 1 ] && printf '%s\n' "$out" | grep -qE "$want_re"; then
        echo "ok   policy $cmd: $fixture (finding, not a crash)"
    else
        echo "FAIL policy $cmd: $fixture: expected exit 1 matching /$want_re/, got $got" >&2
        printf '%s\n' "$out" | sed 's/^/       | /' >&2
        rc=1
    fi
}

# THE control that makes the rest mean anything: a fixture tree that is simply
# a valid workflow must be GREEN on all three. Without it, a red on any bypass
# fixture could be the fixture shape rather than the bypass.
policy_ 0 clean runners
policy_ 0 clean docs
# Deliberately NO `policy_ 0 clean cadence`: the clean fixture has no
# workflow_call member, so that line would assert green over an empty set --
# vacuous, and indistinguishable from the check being broken. The green control
# for cadence is member-with-push-ok below, which has a member to clear.

# A `.yaml` workflow was invisible to every check: unchecked runner, unchecked
# ports, undocumented gate.
policy_ 1 bypass-yaml-extension runners
policy_ 1 bypass-yaml-extension docs

# `on: [pull_request]` / `on: pull_request` are the same trigger as the mapping
# form; both used to skip the runner-trust check, as did an inline
# pull_request_target.
policy_ 1 bypass-inline-events runners

# A workflow_call member carrying its own `push:` runs twice per change and BOTH
# runs are green, so nothing else in the toolchain notices. Every member here is
# correct today, but only a per-file comment says so, and a comment does not
# survive the next workflow copied in. These run as a PAIR: the -ok fixture is
# the same file with `schedule:` (the intended shape), and without it the red
# above is equally consistent with "any second trigger is flagged".
policy_ 1 member-with-push cadence
policy_ 0 member-with-push-ok cadence

# The three ways a secret goes missing between a caller and a member, none of
# which fails anything at the time it is introduced. `inherit` is green and
# merely over-broad; an untyped declaration starts the call with an empty
# string; GitHub refuses a call that passes an undeclared secret, though both
# halves read as correct in isolation. These run as a GROUP with secrets-typed-ok:
# this repo declares no secrets, so without a green fixture that DOES, the
# three reds would be equally consistent with "any mention of a secret is
# flagged" -- and the live check would be asserting green over an empty set.
policy_ 1 secrets-inherit secrets
# The same defect one repository over. The caller loop filtered to local
# members BEFORE judging `inherit`, so a call to
# `owner/repo/.github/workflows/x.yml@ref` was skipped -- the case where
# `inherit` is WORST, since the secret set crosses a repository boundary to a
# moving ref. Distinct from secrets-inherit: reordering that filter back below
# the inherit branch leaves the local fixture red and only this one green.
policy_ 1 secrets-inherit-external secrets
# The third case that filter used to swallow: an external call whose `secrets:`
# is neither a mapping nor `inherit`. `inherit` was hoisted above the filter,
# but the SHAPE check stayed below it, so `secrets: false` on an external member
# reported clean over a caller GitHub refuses to start. Exit 2, not 1 -- an
# uninterpretable `secrets:` means the check did not run over that call, so
# policy_msg_ (which hardcodes exit 1) cannot assert this one. Moving the shape
# check back below `if not local` turns this fixture green while every other
# secrets fixture stays exactly as it is.
policy_ 2 secrets-malformed-external secrets
# Message-asserted: a null spec is exactly the input that crashes `.get()` if
# the isinstance guard is removed, and a traceback also exits 1.
policy_msg_ secrets-untyped secrets 'declares secret .* untyped'
# secrets-optional is NOT redundant with secrets-untyped. Disarming the
# `required is not True` test left secrets-untyped red anyway -- it trips the
# missing-key branch -- so the value test had no control of its own. A mutant
# that survives is a branch nothing is gating.
policy_ 1 secrets-optional secrets
# ...and secrets-no-required-key is not redundant with EITHER. `NAME:` with
# nothing under it parses to null, and null `is not True`, so the value branch
# covers secrets-untyped even when the missing-key branch is deleted. Only a
# spec that is a real mapping without the key separates the two.
policy_ 1 secrets-no-required-key secrets
policy_ 1 secrets-undeclared secrets
# The mirror of secrets-undeclared, and the direction the check missed when
# first written: member requires it, caller wires nothing.
policy_ 1 secrets-required-not-wired secrets
# The same with `$/`, GitHub's newer way to call a workflow of the same repository.
policy_ 1 secrets-required-not-wired-self secrets
policy_ 0 secrets-typed-ok secrets

# A mistyped pool label in a schedule-only workflow. The trust half of the
# runners check does not apply to a workflow no fork can reach, and skipping it
# used to skip the LABEL membership test with it -- while actionlint, the only
# other thing that reads runner labels, stays silent on the `fromJSON(...)`
# selectors this repo uses everywhere. Six selectors in bump.yml and ci-deep.yml
# had no label checking at all. These two run as a PAIR: the -ok fixture is the
# same file spelled correctly, and without it the red below is equally
# consistent with "every non-PR-reachable workflow is now flagged".
policy_ 1 schedule-only-runner-labels runners

# The -ok fixture is checked through a TEMPORARY COPY whose selector is
# regenerated from workflow_policy.py, rather than against the tracked file's
# hardcoded selector. A hosted-only adopter, which step 13 tells to turn
# SELF_HOSTED_ALLOWED off, otherwise sees this
# POSITIVE control fail against a selector the fixture still spells the
# skeleton's way: correct behaviour, confusing symptom, and it cost the
# nginx-cache-turbo-module adoption a debugging detour on 2026-08-10.
#
# A COPY, not the tracked file: a selftest that rewrites a tracked fixture
# leaves the tree dirty on every run, and a test which mutates the repo it is
# testing is a worse problem than the stale fixture it fixes.
ok_src="ci/linter/fixtures/policy/schedule-only-runner-labels-ok"
approved="$(python3 ci/linter/fixture-selector.py)"
sel_rc=$?
if [ "$sel_rc" -eq 3 ]; then
    # Hosted-only repo: SELF_HOSTED_ALLOWED is off, so there is no approved
    # self-hosted selector for a positive control to assert. Say so rather
    # than silently skipping -- a control that vanishes is the failure mode
    # this whole file exists to catch.
    echo "skip policy runners: schedule-only-runner-labels-ok (SELF_HOSTED_ALLOWED off: hosted-only)"
elif [ "$sel_rc" -eq 0 ] && [ -n "$approved" ] && [ -d "$ok_src" ] \
    && ok_tmp="$(mktemp -d "${TMPDIR:-/tmp}/lint-okfix.XXXXXX")" \
    && cp -r "$ok_src/." "$ok_tmp/" \
    && python3 ci/linter/fixture-selector.py --write \
        "$ok_tmp/.github/workflows/nightly.yml"; then
    case_ 0 "policy runners: schedule-only-runner-labels-ok (selector from workflow_policy)" \
        env "WORKFLOW_POLICY_ROOT=$ok_tmp" \
        python3 ci/linter/workflow_policy.py runners
    rm -rf "$ok_tmp"
else
    echo "FAIL policy runners: schedule-only-runner-labels-ok could not be set up" >&2
    rc=1
fi

# WIRING CONTROLS. These assert that a checker is reachable at all, which is a
# weaker claim than "it goes red on a defect" -- the red-direction probes need
# real tools and live in each checker's header instead, so this file keeps its
# no-linter-required property. They exist because both failures below were
# silent: a checker nobody dispatches and a hook nobody runs look exactly like a
# clean tree.
#
# core.hooksPath REPLACES .git/hooks/, so `pre-commit install` writes a file git
# never reads. Measured 2026-08-02: trailing whitespace and a missing final
# newline committed clean past the hooks whose only job is those two things.
# .githooks/pre-commit therefore has to invoke pre-commit itself.
case_ 0 "the commit hook invokes the pre-commit-config hooks" \
    grep -q '^ *pre-commit run' .githooks/pre-commit

# run-all.sh dispatches by glob, so a checker that is not executable, or is
# named outside the lint-*.sh pattern, is silently not run.
# Every glob-discovered checker is named in the LINT_ONLY of lint.yml or
# security-scanners.yml, and both name no other.
#
# run-all.sh picks checkers up by glob, but CI narrows the run to an explicit
# allowlist, and nothing connected the two: a checker added to ci/linter/ ran
# locally and in the pre-commit hook while being silently absent from every PR.
# That is not a hypothetical -- ci-cadence shipped in 2026-08-06 and had never
# run remotely when this control was written. A gate that runs everywhere except
# the merge path is the one place it is load-bearing.
missing=""
only="$(sed -n 's/^ *LINT_ONLY: *//p' .github/workflows/lint.yml .github/workflows/security-scanners.yml)"
for s in ci/linter/lint-*.sh; do
    n="${s#ci/linter/lint-}"; n="${n%.sh}"
    printf '%s\n' "$only" | tr ' ' '\n' | grep -qx "$n" || missing="$missing $n"
done
for n in $only; do
    [ -x "ci/linter/lint-$n.sh" ] || missing="$missing no-such-checker:$n"
done
if [ -z "$missing" ]; then
    echo "ok   the workflows name every checker, and no other"
else
    echo "FAIL checkers absent from the LINT_ONLY of the workflows:$missing" >&2
    echo "       | they run locally and in the hook, but never on a PR" >&2
    rc=1
fi

case_ 0 "lint-spelling is dispatched by run-all.sh" \
    bash -c 'ci/linter/run-all.sh --list | grep -q lint-spelling.sh'

# Unparsable YAML is "could not run" (2), never "clean" -- GitHub may still
# read a file this parser rejects, so a verdict over the rest of the tree would
# be unsupported. Fixture is generated: a committed broken-YAML file would trip
# yamllint on the real tree.
badroot="$(mktemp -d)"
trap 'rm -rf "$badroot"' EXIT INT TERM
mkdir -p "$badroot/.github/workflows"
printf 'on: [pull_request\njobs: {\n' > "$badroot/.github/workflows/broken.yml"
case_ 2 "policy runners: unparsable YAML is exit 2, not clean" \
    env "WORKFLOW_POLICY_ROOT=$badroot" python3 ci/linter/workflow_policy.py runners

# A file list that cannot be made is "could not run" (2) too, not "no files" (0).
mkdir "$badroot/bin"
printf '#!/bin/sh\n[ "$1" != ls-files ] || exit 1\nexec "%s" "$@"\n' "$(command -v git)" \
    > "$badroot/bin/git"
chmod +x "$badroot/bin/git"
case_ 2 "a failing git ls-files is exit 2, not clean" \
    env -u LINT_MODE "PATH=$badroot/bin:$PATH" ci/linter/lint-sh.sh

# The bump scripts, on a copy of the tree with a stub for the network.
bump="$badroot/bump"
mkdir -p "$bump/ci/tools" "$bump/ci/linter" "$bump/.github/workflows" "$bump/bin"
cp ci/tools/bump-actions.sh ci/tools/bump-tools.sh "$bump/ci/tools/"
old_sha="$(printf '%040d' 1)" tag_sha="$(printf '%040d' 2)" commit_sha="$(printf '%040d' 3)"
printf '      - uses: actions/checkout@%s # v5\n' "$old_sha" > "$bump/pin.orig"
cat > "$bump/bin/gh" <<'STUB'
#!/bin/sh
case "$1 $2" in
    "release list") echo v5.1.0 ;;
    "api repos/actions/checkout/git/ref/tags/v5.1.0") echo "$STUB_REF"; exit "${STUB_RC:-0}" ;;
    "api repos/actions/checkout/git/tags/"*) echo "commit $STUB_COMMIT" ;;
    *) exit 1 ;;
esac
STUB
chmod +x "$bump/bin/gh"
# bump_ <exit> <expected pin> <ref answer> <ref exit> <description>
bump_() {
    cp "$bump/pin.orig" "$bump/.github/workflows/x.yml"
    case_ "$1" "bump-actions: $5" env "PATH=$bump/bin:$PATH" "STUB_REF=$3" "STUB_RC=$4" \
        "STUB_COMMIT=$commit_sha" "$bump/ci/tools/bump-actions.sh"
    case_ 0 "bump-actions: $5, pin" grep -q "@$2 " "$bump/.github/workflows/x.yml"
}
bump_ 1 "$old_sha" "" 1 "a failing lookup changes nothing"
bump_ 1 "$old_sha" "tree $tag_sha" 0 "an unexpected type changes nothing"
bump_ 0 "$commit_sha" "tag $tag_sha" 0 "an annotated tag gives its commit"
bump_ 0 "$commit_sha" "commit $commit_sha" 0 "a lightweight tag"

printf '#!/bin/sh\necho %s\n' "'{\"info\": {\"version\": \"2.0.0\"}}'" > "$bump/bin/curl"
chmod +x "$bump/bin/curl"
# pins_ <exit> <version in the installer> <version in lint-c.sh> <description>
pins_() {
    printf 'semgrep==%s\nruff==%s\n' "$2" 2.0.0 > "$bump/ci/linter/install-linters.sh"
    printf 'semgrep==%s\n' "$3" > "$bump/ci/linter/lint-c.sh"
    case_ "$1" "bump-tools: $4" env "PATH=$bump/bin:$PATH" "$bump/ci/tools/bump-tools.sh" --dry-run
}
pins_ 0 2.0.0 2.0.0 "equal pins, already newest"
pins_ 1 2.0.0 1.0.0 "one pin behind, the first already newest"
pins_ 1 1.0.0 0.9.0 "pins that disagree before a bump"

# lint-nginx.sh on one file: the file name is printed, and NOLINT-nginx holds for
# the include order.
ngx="$badroot/ngx"
mkdir -p "$ngx/ci/linter" "$ngx/src"
git -C "$ngx" init -q
cp ci/linter/lib.sh ci/linter/lint-nginx.sh "$ngx/ci/linter/"
# nginx_ <exit> <output regex> <first line of the file> <description>
nginx_() {
    printf '%s\n#include <ngx_config.h>\n' "$3" > "$ngx/src/x.c"
    case_ "$1" "lint-nginx: $4" bash -c 'cd "$0" && out="$(ci/linter/lint-nginx.sh src/x.c)"
        rc=$?; printf "%s\n" "$out"; printf "%s\n" "$out" | grep -qE "$1" || exit 9
        exit "$rc"' "$ngx" "$2"
}
nginx_ 1 'src/x\.c:1:.*include' '#include <ngx_core.h>' "include order is checked"
nginx_ 0 'clean' '#include <ngx_core.h> /* NOLINT-nginx */' "include order honours NOLINT-nginx"
nginx_ 1 'src/x\.c:1:.*trailing' '// x ' "one file still gives file:line"

if [ "$rc" -eq 0 ]; then
    echo "== lint gate selftest: all controls held =="
else
    echo "== lint gate selftest: FAILED ==" >&2
fi
exit "$rc"
