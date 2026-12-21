"""`git` credential helper: `credential.helper=!<python> -P -m autop_runner.credentials.git_helper`.

Implements git's credential-helper protocol for `get` only, and only for
`https://github.com`. It prints `username=x-access-token` and the job's token,
fetched from the runner's broker at call time. `store`/`erase` are ignored:
tokens are never written anywhere. On any refusal it prints nothing and exits
0, so git fails the operation as unauthenticated — fail closed, never a
cached or fallback credential.
"""

from __future__ import annotations

import os
import sys

from autop_runner.credentials.broker import request_token
from autop_runner.forge.host import CREDENTIAL_HOST, REPO_PREFIXES

ENV_SOCKET = "AUTOP_TOKEN_SOCKET"
ENV_JOB_REPO = "AUTOP_JOB_REPO"
ENV_READ_REPOS = "AUTOP_CREDENTIAL_READ_REPOS"


def normalize_repo(value: str) -> str:
    value = value.strip().lstrip("/").rstrip("/")
    if value.lower().endswith(".git"):
        value = value[:-4]
    parts = value.split("/")
    return value if len(parts) == 2 and all(parts) else ""


def normalize_gh_repo(value: str) -> str:
    """Resolve gh's [HOST/]OWNER/REPO form only for the supported GitHub host.

    Keep this separate from git's credential path, which never includes a host.
    The wrapper and review guard must agree on which repository a gh read names.
    """
    value = value.strip()
    for prefix in REPO_PREFIXES:
        if value.casefold().startswith(prefix):
            value = value[len(prefix) :]
            break
    return normalize_repo(value)


def main(argv: list[str] | None = None, stdin=None, stdout=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    if not argv or argv[-1] != "get":
        return 0
    attrs = {}
    for line in stdin.read().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            attrs[key] = value
    if attrs.get("protocol") != "https" or attrs.get("host") != CREDENTIAL_HOST:
        return 0
    socket_path = os.environ.get(ENV_SOCKET)
    if not socket_path:
        print("autop: no job token broker (git outside a job?)", file=sys.stderr)
        return 0
    raw_path = attrs.get("path")
    path = normalize_repo(raw_path or "")
    if raw_path is not None and not path:
        return 0
    job_repo = normalize_repo(os.environ.get(ENV_JOB_REPO, ""))
    read_repos = {
        normalized.casefold(): repo
        for repo in os.environ.get(ENV_READ_REPOS, "").split(",")
        if (normalized := normalize_repo(repo))
    }
    if path and path.casefold() == job_repo.casefold():
        repo = None
    elif path and path.casefold() in read_repos:
        repo = read_repos[path.casefold()]
    elif path:
        return 0
    else:
        repo = None
    try:
        answer = request_token(socket_path, repo=repo)
    except OSError as exc:
        print(f"autop: token broker unavailable: {type(exc).__name__}", file=sys.stderr)
        return 0
    if "token" not in answer:
        print(f"autop: no publishing token: {answer.get('error')}", file=sys.stderr)
        return 0
    stdout.write(f"username=x-access-token\npassword={answer['token']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
