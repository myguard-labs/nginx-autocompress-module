# fixture: secrets-undeclared-short-on

A caller passes `API_TOKEN` to two members that cannot declare it: one is
written `on: workflow_call`, the other `on: [workflow_call, ...]`. GitHub
refuses both calls. `secrets` must report both.

The near miss is `secrets-short-on-ok`.

Workflows: `.github/workflows/{ci,scalar,list}.yml`.
