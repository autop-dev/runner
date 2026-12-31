"""Local answers and the lease-bound plane channel for Solo forge calls."""

import json
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

from autop_runner import gitenv
from autop_runner.credentials import broker
from autop_runner.credentials.env import FORGE_GIT_DIR
from autop_runner.credentials.git_helper import ENV_JOB_REPO

_BRANCH_MISSING = "HTTP 404: branch not found"
_OUTSIDE_SCOPE = "HTTP 403: Solo forge repository outside job scope"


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
    # The cloud caller passes a URL-encoded ref.
    return _branch_ref(unquote(branch), env)


def _branch_ref(branch, env):
    # Match exactly so a child branch or tag cannot stand in for a missing ref.
    ref = f"refs/heads/{branch}"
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
        return result("branch_ref", stderr=_BRANCH_MISSING)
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


def _in_scope(repo, env):
    # The broker only queries the job repository. Never silently use its
    # records to answer a caller asking about a different repository.
    job_repo = (env or {}).get(ENV_JOB_REPO, "")
    return bool(job_repo) and repo.casefold() == job_repo.casefold()


def _read(repo, env, op, **args):
    if not _in_scope(repo, env):
        return result(op, stderr=_OUTSIDE_SCOPE)
    return plane(env, op, **args)


def _live_head(head, env):
    found = _branch_ref(head["ref"], env)
    if found.stderr == _BRANCH_MISSING:
        return result("branch_ref", stdout=head["sha"])
    if found.returncode:
        return result("branch_ref", stderr="HTTP 503: could not read Solo head branch")
    return found


def pull(repo, pr, env=None, sh=None):
    record = _read(repo, env, "pull", number=pr)
    if record.returncode:
        return record
    payload = json.loads(record.stdout)
    head = payload["head"]
    found = _live_head(head, env)
    if found.returncode:
        return found
    head["sha"] = found.stdout.strip()
    head["repo"] = {"full_name": repo}
    return result("pull", stdout=json.dumps(payload))


def _project(name, record, render):
    if record.returncode:
        return record
    return result(name, stdout=render(json.loads(record.stdout)))


def pr_head_oid(repo, pr, env=None, sh=None):
    return _project("pr_head_oid", pull(repo, pr, env), lambda row: row["head"]["sha"])


def pr_base_ref(repo, pr, env=None, sh=None):
    record = _read(repo, env, "pull", number=pr)
    return _project("pr_base_ref", record, lambda row: row["base"]["ref"])


def pr_title_body(repo, pr, env=None, sh=None):
    record = _read(repo, env, "pull", number=pr)
    return _project(
        "pr_title_body", record, lambda row: row["title"] + "\n\n" + row["body"]
    )


def pr_diff(repo, pr, env=None, sh=None):
    record = pull(repo, pr, env)
    if record.returncode:
        return record
    payload = json.loads(record.stdout)
    base = _branch_ref(payload["base"]["ref"], env)
    if base.returncode:
        return base
    return compare_diff(repo, base.stdout.strip(), payload["head"]["sha"], env)


def pr_head_and_comments(repo, pr, env=None, sh=None):
    head = pr_head_oid(repo, pr, env)
    if head.returncode:
        return head
    record = _read(repo, env, "issue_comments", number=pr)
    return _project(
        "pr_head_and_comments",
        record,
        lambda rows: json.dumps(
            {
                "headRefOid": head.stdout,
                "comments": [
                    {"id": row["id"], "body": row["body"], "author": row["user"]}
                    for row in rows
                ],
            }
        ),
    )


def issue(repo, issue, env=None, sh=None):
    return _read(repo, env, "issue", number=issue)


def issue_title(repo, issue, env=None, sh=None):
    record = _read(repo, env, "issue", number=issue)
    return _project("issue_title", record, lambda row: row["title"])


def issue_labels(repo, issue, env=None, sh=None):
    record = _read(repo, env, "issue", number=issue)
    return _project(
        "issue_labels",
        record,
        lambda row: "\n".join(label["name"] for label in row["labels"]),
    )


def issue_comments(repo, issue, env=None, sh=None):
    record = _read(repo, env, "issue_comments", number=issue)
    return _project("issue_comments", record, lambda rows: json.dumps([rows]))


def api_get(path, paginate=False, env=None, sh=None):
    match = re.fullmatch(
        r"repos/([^/]+/[^/]+)/issues/([1-9][0-9]{0,9})(/dependencies/blocked_by)?",
        path,
    )
    if not match:
        return result(
            "api_get", stderr="api_get is not available in Solo for this path"
        )
    repo, number, dependencies = match.groups()
    if not dependencies:
        return issue(repo, int(number), env)
    if not _in_scope(repo, env):
        return result("api_get", stderr=_OUTSIDE_SCOPE)
    return result("api_get", stdout="[[]]" if paginate else "[]")


def pr_heads_for_branch(repo, branch, state, env=None, sh=None):
    if state not in {"open", "closed", "all"}:
        return result("pr_heads_for_branch", stderr="PR state is not available in Solo")
    record = _read(
        repo,
        env,
        "pulls_by_head",
        branch=branch,
        state="open" if state == "open" else "all",
    )
    if record.returncode:
        return record
    heads = []
    for row in json.loads(record.stdout):
        if state != "all" and row["state"] != state:
            continue
        head = row["head"]
        if row["state"] == "open":
            found = _live_head(head, env)
            if found.returncode:
                return found
            heads.append(found.stdout.strip())
        else:
            # Stale-worktree recovery compares the closed PR's recorded SHA
            # against the current branch to detect work pushed since closing.
            heads.append(head["sha"])
    return result("pr_heads_for_branch", stdout="\n".join(heads))


def open_pr_number_for_head(repo, owner, branch, env=None, sh=None):
    name = "open_pr_number_for_head"
    if owner.casefold() != repo.partition("/")[0].casefold():
        return result(name)
    record = _read(repo, env, "pulls_by_head", branch=branch, state="open")
    return _project(name, record, lambda rows: str(rows[0]["number"]) if rows else "")


def create_draft_pr(repo, head, base, title, body, labels=None, env=None, sh=None):
    if not _in_scope(repo, env):
        return result("create_draft_pr", stderr=_OUTSIDE_SCOPE)
    # The plane binds the head to the job's branch and always creates a draft.
    if (live := broker.for_env(env)) is not None:
        if head != (live.job.get("packet") or {}).get("branch"):
            return result(
                "create_draft_pr", stderr="HTTP 403: head outside Solo job scope"
            )
        base = base or (live.job.get("repo") or {}).get("default_branch")
    record = plane(
        env,
        "open_pull",
        title=title,
        body=body,
        base=base or "",
        labels=labels.split(",") if labels else [],
    )
    # The broker reports stale-lease conflicts separately. Never retry those
    # as duplicate drafts.
    if record.stderr == "HTTP 409: forge request failed":
        return result(
            "create_draft_pr", stderr="HTTP 409: a change request already exists"
        )
    return _project(
        "create_draft_pr",
        record,
        lambda row: f"local/{repo.split('/')[-1]}/pull/{row['number']}",
    )


def comment_pr(repo, pr, body, env=None, sh=None):
    if not _in_scope(repo, env):
        return result("comment_pr", stderr=_OUTSIDE_SCOPE)
    return plane(env, "comment", number=pr, body=body)


OPS = {
    "compare_diff": compare_diff,
    "branch_ref": branch_ref,
    "pr_review_comments": pr_review_comments,
    "pr_head_oid": pr_head_oid,
    "pull": pull,
    "pull_get": pull,
    "pr_base_ref": pr_base_ref,
    "pr_title_body": pr_title_body,
    "pr_diff": pr_diff,
    "pr_head_and_comments": pr_head_and_comments,
    "issue": issue,
    "issue_title": issue_title,
    "issue_labels": issue_labels,
    "issue_comments": issue_comments,
    "api_get": api_get,
    "pr_heads_for_branch": pr_heads_for_branch,
    "open_pr_number_for_head": open_pr_number_for_head,
    "create_draft_pr": create_draft_pr,
    "comment_pr": comment_pr,
}
UNAVAILABLE = frozenset({"issue_comments_page100"})
