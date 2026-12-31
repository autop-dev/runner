"""Runner-owned GitHub CLI calls."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from autop_runner.executor import gitops
from autop_runner.forge.dispatch import local as _local


def _run(argv: list[str], *, env=None, sh: Callable[..., Any] | None = None):
    return (sh or gitops.sh)(argv, env=env)


@_local
def pr_head_oid(repo: str, pr: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "headRefOid",
            "--jq",
            ".headRefOid",
        ],
        env=env,
        sh=sh,
    )


@_local
def pr_title_body(repo: str, pr: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "title,body",
            "-q",
            '.title + "\\n\\n" + .body',
        ],
        env=env,
        sh=sh,
    )


@_local
def pr_diff(repo: str, pr: int, env=None, sh=None):
    return _run(
        ["gh", "pr", "diff", str(pr), "--repo", repo],
        env=env,
        sh=sh,
    )


@_local
def compare_diff(repo: str, start: str, end: str, env=None, sh=None):
    return _run(
        [
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github.v3.diff",
            f"repos/{repo}/compare/{start}...{end}",
        ],
        env=env,
        sh=sh,
    )


@_local
def pr_base_ref(repo: str, pr: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "baseRefName",
            "-q",
            ".baseRefName",
        ],
        env=env,
        sh=sh,
    )


@_local
def pr_head_and_comments(repo: str, pr: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "headRefOid,comments",
        ],
        env=env,
        sh=sh,
    )


@_local
def pr_review_comments(repo: str, pr: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "api",
            f"repos/{repo}/pulls/{pr}/comments?per_page=100",
            "--paginate",
            "--slurp",
        ],
        env=env,
        sh=sh,
    )


@_local
def issue_labels(repo: str, issue: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "issue",
            "view",
            str(issue),
            "--repo",
            repo,
            "--json",
            "labels",
            "-q",
            ".labels[].name",
        ],
        env=env,
        sh=sh,
    )


@_local
def issue(repo: str, issue: int, env=None, sh=None):
    return _run(
        ["gh", "api", f"repos/{repo}/issues/{issue}"],
        env=env,
        sh=sh,
    )


@_local
def issue_comments(repo: str, issue: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "api",
            f"repos/{repo}/issues/{issue}/comments",
            "--paginate",
            "--slurp",
        ],
        env=env,
        sh=sh,
    )


@_local
def api_get(path: str, paginate: bool = False, env=None, sh=None):
    argv = ["gh", "api", path]
    if paginate:
        argv += ["--paginate", "--slurp"]
    return _run(argv, env=env, sh=sh)


@_local
def issue_comments_page100(repo: str, issue: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "api",
            f"repos/{repo}/issues/{issue}/comments?per_page=100",
            "--paginate",
            "--slurp",
        ],
        env=env,
        sh=sh,
    )


@_local
def pr_heads_for_branch(repo: str, branch: str, state: str, env=None, sh=None):
    return _run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo,
            "--head",
            branch,
            "--state",
            state,
            "--json",
            "headRefOid",
            "-q",
            ".[].headRefOid",
        ],
        env=env,
        sh=sh,
    )


@_local
def open_pr_number_for_head(repo: str, owner: str, branch: str, env=None, sh=None):
    return _run(
        [
            "gh",
            "api",
            f"repos/{repo}/pulls",
            "--method",
            "GET",
            "-f",
            "state=open",
            "-F",
            "per_page=1",
            "-f",
            f"head={owner}:{branch}",
            "--jq",
            ".[0].number // empty",
        ],
        env=env,
        sh=sh,
    )


@_local
def pull(repo: str, pr: int, env=None, sh=None):
    return _run(
        ["gh", "api", f"repos/{repo}/pulls/{pr}"],
        env=env,
        sh=sh,
    )


@_local
def create_draft_pr(
    repo: str,
    head: str,
    base: str | None,
    title: str,
    body: str,
    labels: str | None = None,
    env=None,
    sh=None,
):
    return _run(
        [
            "gh",
            "pr",
            "create",
            "--draft",
            *(["--label", labels] if labels else []),
            "--repo",
            repo,
            "--head",
            head,
            *(["--base", base] if base else []),
            "--title",
            title,
            "--body",
            body,
        ],
        env=env,
        sh=sh,
    )


@_local
def issue_title(repo: str, issue: int, env=None, sh=None):
    return _run(
        [
            "gh",
            "issue",
            "view",
            str(issue),
            "--repo",
            repo,
            "--json",
            "title",
            "--jq",
            ".title",
        ],
        env=env,
        sh=sh,
    )


@_local
def comment_pr(repo: str, pr: int, body: str, env=None, sh=None):
    return _run(
        ["gh", "pr", "comment", str(pr), "--repo", repo, "--body", body],
        env=env,
        sh=sh,
    )


@_local
def branch_ref(repo: str, branch: str, env=None, sh=None):
    return _run(
        [
            "gh",
            "api",
            f"repos/{repo}/git/ref/heads/{branch}",
            "--method",
            "GET",
            "--jq",
            ".object.sha",
        ],
        env=env,
        sh=sh,
    )


@_local
def pull_get(repo: str, pr: int, env=None, sh=None):
    return _run(
        ["gh", "api", f"repos/{repo}/pulls/{pr}", "--method", "GET"],
        env=env,
        sh=sh,
    )
