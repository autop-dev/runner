"""Local answers and the lease-bound plane channel for Solo forge calls."""

import json
import subprocess
from pathlib import Path
from urllib.parse import unquote

from autop_runner import gitenv
from autop_runner.credentials import broker
from autop_runner.credentials.env import FORGE_GIT_DIR


def result(name, stdout="", stderr=""):
    return subprocess.CompletedProcess([name], int(bool(stderr)), stdout, stderr)


def _git(name, env, *args):
    git_dir = Path((env or {}).get(FORGE_GIT_DIR, ""))
    if not git_dir.is_absolute():
        return result(name, stderr="Solo job has no absolute forge git directory")
    try:
        git_env = gitenv.runner_forge_env(git_dir, env)
        completed = subprocess.run(
            [
                "git",
                "--bare",
                "--no-replace-objects",
                "--git-dir",
                git_env["GIT_DIR"],
                *args,
            ],
            env=git_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except gitenv.UnsafeRepositoryConfig as exc:
        return result(name, stderr=gitenv.refusal(exc.key))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return result(name, stderr=f"Solo Git read failed: {type(exc).__name__}")
    return subprocess.CompletedProcess(
        [name], completed.returncode, completed.stdout, completed.stderr
    )


def compare_diff(repo, start, end, env=None, sh=None):
    return _git(
        "compare_diff",
        env,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--end-of-options",
        f"{start}...{end}",
        "--",
    )


def branch_ref(repo, branch, env=None, sh=None):
    # The cloud caller passes a URL-encoded ref. Match the returned name
    # exactly so a child branch or a tag cannot stand in for a missing ref.
    ref = f"refs/heads/{unquote(branch)}"
    completed = _git(
        "branch_ref",
        env,
        "for-each-ref",
        "--count=1",
        "--format=%(refname) %(objecttype) %(objectname)",
        "--",
        ref,
    )
    if completed.returncode:
        return completed
    name, _, commit = completed.stdout.partition(" commit ")
    if name != ref or not commit:
        return result("branch_ref", stderr="HTTP 404: branch not found")
    return result("branch_ref", stdout=commit)


def pr_review_comments(repo, pr, env=None, sh=None):
    return result("pr_review_comments", stdout="[[]]")


def plane(env, op, **args):
    """Return a plane result as JSON stdout, or a failed CLI-shaped result."""
    path = (env or {}).get("AUTOP_TOKEN_SOCKET")
    try:
        answer = broker.request_forge(path, op, args) if path else {}
        if "result" in answer:
            return result(op, stdout=json.dumps(answer["result"]))
        error = answer.get("error")
        if isinstance(error, str) and error != "no answer from the runner":
            return result(op, stderr=error)
    except (OSError, ValueError):
        pass
    return result(op, stderr="HTTP 503: Solo forge unavailable")


OPS = {
    "compare_diff": compare_diff,
    "branch_ref": branch_ref,
    "pr_review_comments": pr_review_comments,
}
UNAVAILABLE = frozenset(
    {
        "api_get",
        "comment_pr",
        "create_draft_pr",
        "issue",
        "issue_comments",
        "issue_comments_page100",
        "issue_labels",
        "issue_title",
        "open_pr_number_for_head",
        "pr_base_ref",
        "pr_diff",
        "pr_head_and_comments",
        "pr_head_oid",
        "pr_heads_for_branch",
        "pr_title_body",
        "pull",
        "pull_get",
    }
)
