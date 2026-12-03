# Declaring local and CI gates

A repository can place `.github/autop-gates.toml` on its base branch to tell
Autop which gates the runner must execute and which gates only CI can execute.
Version 1 uses one `[[gate]]` table per check:

```toml
version = 1

[[gate]]
name = "lint"
run = "ruff check ."

[[gate]]
name = "unit"
run = "pytest -v"
where = "local"

[[gate]]
name = "integration"
run = "pytest -v tests/integration"
where = "ci"
ci_check = "Integration tests"
why = "Requires the CI service environment"
```

`version` must be `1`, and the file holds 1–50 gates and at most 16 KiB of
UTF-8. Each gate needs a unique (case-insensitive) `name` of 1–80 characters and
a one-line `run` command of 1–500 characters with no newline or NUL, both
counted after trimming. `where` defaults to `local` and may only be `local` or
`ci`. A CI gate must name its exact GitHub check-run name or status context
(1–200 characters) in `ci_check`; a local gate must not set `ci_check`. `why`
is optional and limited to 200 characters. At least one gate must be local.
Unknown keys, wrong types and any other rule violation invalidate the whole
declaration. The rules are control spec 059's
`contracts/gates-declaration.md`, shared with the control plane's parser.

The runner reads the file from `origin/<base>` after fetching, never from the
job worktree or PR head; epic finalize reads the integration branch's copy
(`origin/epic/<slug>`) before merging the default branch into it. Changing the declaration in a feature branch therefore
does not change that branch's job contract; merge the declaration to the target
base first.

Autop tells the agent to make every declared local gate green. It tells the
agent not to run, emulate, install tools for, or stop because of CI-only gates,
and to list those checks under `Gates not run locally` in the PR body. A local
gate that cannot run because a tool or environment is missing remains a stop:
the machine or declaration needs correction rather than the code.

The control plane independently reads the same base-branch declaration. Every
declared CI check holds the merge until that exact check succeeds on the PR
head. An absent or invalid declaration preserves the legacy full-gates prompt;
invalid declarations are reported in the runner outcome.
