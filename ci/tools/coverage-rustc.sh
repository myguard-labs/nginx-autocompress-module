#!/usr/bin/env bash
# Cargo invokes this wrapper only for workspace crates.
exec "$@" -Cinstrument-coverage -Zcoverage-options=branch
