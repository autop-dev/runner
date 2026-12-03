"""Per-job GitHub publishing credentials (decision D-A, D30).

The runner never holds a GitHub App key. While a job holds its lease, the
runner process serves a *token broker* on a Unix socket in a 0700 per-job
directory; the `git` credential helper and the `gh` wrapper ask it for a token
on each use, and it asks the plane (`POST /jobs/{id}/token`) under the current
epoch. Consequences:

* the agent process's environment carries only the socket path — never the
  runner credential, never a token;
* a token exists only while the lease is live: a superseded or expired lease
  gets a refusal from the plane, and the socket disappears when the job ends;
* tokens are narrowed by the plane to the job's single repository.

Modules: `broker` (runner-process side), `git_helper` and `gh_wrapper`
(invoked by git / as `gh` inside the job), `env` (the subprocess environment
that wires them in).
"""
