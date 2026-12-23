# fixture: secrets-used-declared-ok

Secret mentions that are all fine, so `secrets` must stay green:

- a declared secret, read in another letter case;
- `GITHUB_TOKEN`, which GitHub always supplies;
- a YAML comment, a string literal inside an expression and a file name
  outside any expression;
- a secret read by a workflow that is not a member.

Workflows: `.github/workflows/{build-test,nightly}.yml`.
