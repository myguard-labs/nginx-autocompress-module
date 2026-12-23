# fixture: ports-order-odd-binder

Each job runs `prove` before the band verifier, next to text that makes it hard
to tell code from comment. `ports` must go red for every job:

- `word`: `py_compile` is only a word in the command that runs `prove`;
- `nested`, `expansion`: a `#` in quotes inside `$( )` and `${ }`;
- `lines`: a quoted text of two lines, the second starts with `#`;
- `comment`: a comment names the verifier before the real one runs;
- `same`: the same, all in one step;
- `hidden`: a `#` in quotes stands before the verifier;
- `pattern`: a `#` in a `[[ ]]` pattern stands before the binder.

The near miss is `ports-order-nonbinding-ok`.

Workflows: `.github/workflows/test.yml`.
