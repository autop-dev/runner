"""Exact request contracts for runner-owned GitHub CLI calls."""

import subprocess

from autop_runner.executor import review_diff as rd
from autop_runner.executor import review_worktree as rw
from autop_runner.forge import calls

ENV = {"GH_TOKEN": "job-token"}


def _assert_call(function, args, expected):
    result = subprocess.CompletedProcess([], 0, "answer", "")
    seen = []

    def sh(argv, **kwargs):
        seen.append((argv, kwargs))
        return result

    if isinstance(expected, str):
        expected = expected.split()
    assert function(*args, env=ENV, sh=sh) is result
    assert seen == [(expected, {"env": ENV})]


def test_pr_head_oid_argv():
    _assert_call(
        calls.pr_head_oid,
        ("o/r", 7),
        [
            "gh",
            "pr",
            "view",
            "7",
            "--repo",
            "o/r",
            "--json",
            "headRefOid",
            "--jq",
            ".headRefOid",
        ],
    )


def test_pr_title_body_argv():
    _assert_call(
        calls.pr_title_body,
        ("o/r", 7),
        [
            "gh",
            "pr",
            "view",
            "7",
            "--repo",
            "o/r",
            "--json",
            "title,body",
            "-q",
            '.title + "\\n\\n" + .body',
        ],
    )


def test_pr_diff_argv():
    _assert_call(
        calls.pr_diff,
        ("o/r", 7),
        ["gh", "pr", "diff", "7", "--repo", "o/r"],
    )


def test_compare_diff_argv():
    _assert_call(
        calls.compare_diff,
        ("o/r", "abc", "def"),
        [
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github.v3.diff",
            "repos/o/r/compare/abc...def",
        ],
    )


def test_pr_base_ref_argv():
    _assert_call(
        calls.pr_base_ref,
        ("o/r", 7),
        [
            "gh",
            "pr",
            "view",
            "7",
            "--repo",
            "o/r",
            "--json",
            "baseRefName",
            "-q",
            ".baseRefName",
        ],
    )


def test_pr_head_and_comments_argv():
    _assert_call(
        calls.pr_head_and_comments,
        ("o/r", 7),
        [
            "gh",
            "pr",
            "view",
            "7",
            "--repo",
            "o/r",
            "--json",
            "headRefOid,comments",
        ],
    )


def test_pr_review_comments_argv():
    _assert_call(
        calls.pr_review_comments,
        ("o/r", 7),
        [
            "gh",
            "api",
            "repos/o/r/pulls/7/comments?per_page=100",
            "--paginate",
            "--slurp",
        ],
    )


def test_issue_labels_argv():
    _assert_call(
        calls.issue_labels,
        ("o/r", 7),
        "gh issue view 7 --repo o/r --json labels -q .labels[].name",
    )


def test_issue_argv():
    _assert_call(calls.issue, ("o/r", 7), ["gh", "api", "repos/o/r/issues/7"])


def test_issue_comments_argv():
    _assert_call(
        calls.issue_comments,
        ("o/r", 7),
        "gh api repos/o/r/issues/7/comments --paginate --slurp",
    )


def test_api_get_argv():
    _assert_call(
        calls.api_get,
        ("repos/o/r/issues/7",),
        ["gh", "api", "repos/o/r/issues/7"],
    )
    _assert_call(
        calls.api_get,
        ("repos/o/r/issues/7/dependencies/blocked_by", True),
        "gh api repos/o/r/issues/7/dependencies/blocked_by --paginate --slurp",
    )


def test_issue_comments_page100_argv():
    _assert_call(
        calls.issue_comments_page100,
        ("o/r", 7),
        "gh api repos/o/r/issues/7/comments?per_page=100 --paginate --slurp",
    )


def test_pr_heads_for_branch_argv():
    _assert_call(
        calls.pr_heads_for_branch,
        ("o/r", "feat/issue-7", "open"),
        (
            "gh pr list --repo o/r --head feat/issue-7 --state open "
            "--json headRefOid -q .[].headRefOid"
        ),
    )


def test_default_sh_is_resolved_at_call_time(monkeypatch):
    seen = []

    def first(argv, **kwargs):
        seen.append(("first", argv, kwargs))

    def second(argv, **kwargs):
        seen.append(("second", argv, kwargs))

    monkeypatch.setattr(calls.gitops, "sh", first)
    calls.pr_diff("o/r", 7, env=ENV)
    monkeypatch.setattr(calls.gitops, "sh", second)
    calls.pr_diff("o/r", 8, env=ENV)

    assert [entry[0] for entry in seen] == ["first", "second"]
    assert seen[0][1:] == (["gh", "pr", "diff", "7", "--repo", "o/r"], {"env": ENV})
    assert seen[1][1:] == (["gh", "pr", "diff", "8", "--repo", "o/r"], {"env": ENV})


def test_callers_keep_results_on_gh_failure(monkeypatch):
    failed = subprocess.CompletedProcess([], 1, "", "failure")
    empty = subprocess.CompletedProcess([], 0, "", "")
    view = subprocess.CompletedProcess([], 0, "title", "")

    monkeypatch.setattr(calls, "pr_head_oid", lambda *a, **k: empty)
    assert rd.pr_head_sha("o/r", 7, env=ENV) == ""

    monkeypatch.setattr(calls, "pr_title_body", lambda *a, **k: view)
    monkeypatch.setattr(calls, "pr_diff", lambda *a, **k: failed)
    assert rd.build_context("o/r", 7, env=ENV) is None

    monkeypatch.setattr(calls, "pr_base_ref", lambda *a, **k: failed)
    assert rw.pr_base("o/r", 7, env=ENV) == ""
