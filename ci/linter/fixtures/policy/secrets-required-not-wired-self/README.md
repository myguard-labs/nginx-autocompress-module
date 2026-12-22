# secrets-required-not-wired-self

`secrets-required-not-wired` with `uses: $/...` instead of `./...`. Both call a
workflow of the same repository. **Must exit 1** under `secrets`; a checker that
knows only `./` reports it clean.
