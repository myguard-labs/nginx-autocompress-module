# fixture: ports-order-nonbinding-ok

Commands before the band verifier that name a binder and bind nothing: a
`py_compile` of the driver, a whole-line comment and a trailing comment. The
verifier runs before the only binder, so `ports` must stay green.

Workflows: `.github/workflows/test.yml`.
