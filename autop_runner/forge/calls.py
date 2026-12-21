"""Runner-owned GitHub CLI calls."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from autop_runner.executor import gitops


def _run(argv: list[str], *, env=None, sh: Callable[..., Any] | None = None):
    return (sh or gitops.sh)(argv, env=env)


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


def pr_diff(repo: str, pr: int, env=None, sh=None):
    return _run(
        ["gh", "pr", "diff", str(pr), "--repo", repo],
        env=env,
        sh=sh,
    )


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
