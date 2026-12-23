# fixture: secrets-used-undeclared

A member reads two secrets it does not declare, one as `secrets.NAME` and one
as `secrets['NAME']`. Its caller passes nothing, so both are silently empty.
The `schedule:` trigger does not change that for the call. `secrets` must
report both names.

The near miss is `secrets-used-declared-ok`.

Workflows: `.github/workflows/build-test.yml`.
