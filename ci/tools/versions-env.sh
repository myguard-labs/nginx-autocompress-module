#!/usr/bin/env bash
# Copyright (C) 2026 Thijs Eilander
# SPDX-License-Identifier: BSD-2-Clause
#
# ci/tools/versions-env.sh -- validate .github/versions.env, then source it.
#
#   . ci/tools/versions-env.sh
#   load_versions_env .github/versions.env
#
# versions.env is sourced, so a line that is no plain pin would run as shell. Only
# versions and digests are let through; each more character is a security decision.

load_versions_env() {
    local file="${1:?load_versions_env: no file given}"
    local line

    if [ ! -f "$file" ]; then
        echo "FATAL: $file not found (run from the module root)" >&2
        return 1
    fi

    # `|| [ -n "$line" ]` so a final line with no trailing newline is still
    # checked rather than silently skipped -- which would be a hole exactly at
    # the end of the file, where an appended line lands.
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            '' | \#*) continue ;;
        esac
        if ! printf '%s' "$line" | grep -qE '^[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9._-]*$'; then
            echo "FATAL: malformed line in $file: $line" >&2
            return 1
        fi
    done < "$file"

    # shellcheck source=/dev/null
    . "$file"
}
