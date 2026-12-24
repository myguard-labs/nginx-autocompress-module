#!/usr/bin/env bash
# Copyright (C) 2026 Thijs Eilander
# SPDX-License-Identifier: BSD-2-Clause
#
# This repository's own rules for .github/workflows/, see workflow_policy.py.
# Runs for any file list: the rules compare the workflows with each other and with
# README.md, ci/run.sh and ci/tools/env.sh.

# shellcheck source=ci/linter/lib.sh
. "$(git rev-parse --show-toplevel)/ci/linter/lib.sh" || exit 2

echo "lint-workflows"
need python3 "apt-get install python3"
exec python3 "$(git rev-parse --show-toplevel)/ci/linter/workflow_policy.py"
