#!/usr/bin/env bash
# ci/linter/lint-ci-deep.sh -- CI Deep has every test.
#
# Every stage of ci/run.sh, every job of ci.yml and every server of
# ci/tools/env.sh must be in ci-deep.yml, or in a workflow that it starts. The
# rule is in ci/linter/workflow_policy.py, subcommand `deep`.
#
# Usage: ci/linter/lint-ci-deep.sh

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh"

echo "lint-ci-deep"
need python3 "apt-get install python3"
# Whole-tree by nature: it compares files with each other.
exec python3 "$(git rev-parse --show-toplevel)/ci/linter/workflow_policy.py" deep
