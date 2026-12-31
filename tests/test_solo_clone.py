"""Solo preparation, registration, and detached review against local Git."""

import os
import subprocess
from dataclasses import replace

import pytest

from autop_runner import cli, gitenv
from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig
from autop_runner.executor import audit, authoring, implement, pre_review, review, setup
from autop_runner.executor.prepare import make_prepare_repo_executor
from autop_runner.executor.review_checkout import head_checkout
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.protocol import SOLO_RUNNER
from autop_runner.worker import LeaseSession, Worker
from tests.fakeplane import CREDENTIAL, FakePlane

REPO = "local/example"
BRANCH = "feat/task-1"


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    bare, seed = tmp_path / "plane hosted.git", tmp_path / "seed"
    git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    git(tmp_path, "clone", str(bare), str(seed))
    git(seed, "config", "user.name", "Fixture Author")
    git(seed, "config", "user.email", "fixture@example.test")
    git(seed, "commit", "--allow-empty", "-m", "Initial commit")
    git(seed, "push", "origin", "main")
    return bare, seed


def config_at(root, repos=None):
    return RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "runner",
            "repos_dir": str(root),
            "repos": repos or {},
        }
    )


def session_for(client, repository, packet=None):
    return LeaseSession(
        client,
        {"job_id": "job-12345678", "repo": repository, "packet": packet or {}},
        sleep=lambda _: None,
    )


@pytest.fixture
def solo(tmp_path, monkeypatch, origin):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")
    plane = FakePlane()
    plane.profile = "solo"
    plane.plane_range = (SOLO_RUNNER, SOLO_RUNNER)
    client = PlaneClient(
        "https://api.autop.test",
        CREDENTIAL,
        transport=plane.transport(),
        profile="solo",
    )
    config = config_at(tmp_path / "repos")
    settings = RuntimeSettings(state_dir=tmp_path / "state", profile="solo")
    repository = {
        "full_name": REPO,
        "git_dir": str(origin[0]),
        "default_branch": "main",
    }
    return config, settings, session_for(client, repository)


@pytest.fixture
def prepared(solo):
    config, settings, session = solo
    result = make_prepare_repo_executor(config, settings)(session)
    assert result.state == "succeeded", result.detail
    return config.workspace_for(REPO)


def test_prepare_clones_the_named_directory_and_marks_it(prepared, origin, solo):
    bare, seed = origin
    config, settings, session = solo
    assert git(prepared, "remote", "get-url", "origin") == str(bare)
    assert git(prepared, "config", "--local", "autop.repo") == REPO
    assert git(prepared, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")

    git(prepared, "config", "--unset", "autop.repo")
    result = make_prepare_repo_executor(config, settings)(session)
    assert result.state == "succeeded", result.detail
    assert git(prepared, "config", "--local", "autop.repo") == REPO


@pytest.mark.parametrize(
    "git_dir", [None, "relative.git", "https://example.test/repo", "unsuffixed"]
)
def test_prepare_requires_an_absolute_git_directory(solo, git_dir, origin):
    config, settings, session = solo
    if git_dir == "unsuffixed":
        git_dir = str(origin[0].with_suffix(""))
    session.job["repo"]["git_dir"] = git_dir
    outcome = make_prepare_repo_executor(config, settings)(session)
    assert outcome.state == "failed"
    assert "git directory" in outcome.detail["error"]
    assert REPO in outcome.detail["error"]
    assert not config.repos_dir.exists()


def test_marked_clone_is_reported_ready(solo, prepared):
    config, _, session = solo
    worker = Worker(session.client, lambda: cli.report(config), sleep=lambda _: None)
    assert worker.register()["capabilities"]["repos"] == [REPO]
    assert config.clone_of(REPO) == prepared


def review_session(solo, head, branch=BRANCH):
    _, _, session = solo
    return session_for(
        session.client,
        session.job["repo"],
        {
            "pr": {"number": 12, "head_sha": head, "branch": branch},
            "route": {
                "flow": "pr_review",
                "full": {"provider": "claude", "model": "opus", "max_turns": 24},
            },
        },
    )


def unexpected_reviewer(*args, **kwargs):
    pytest.fail("reviewer started before checkout verification")


@pytest.mark.parametrize(
    ("make_executor", "reason"),
    [
        (review.make_pr_review_executor, f"no clone of {REPO} on this runner"),
        (implement.make_implement_executor, f"no clone of {REPO} on this runner"),
        (setup.make_setup_executor, setup.NOT_PREPARED),
        (authoring.make_authoring_executor, authoring.NOT_PREPARED),
    ],
)
def test_removed_clone_abandons_after_reporting_ready(
    solo, prepared, origin, monkeypatch, make_executor, reason
):
    config, settings, _ = solo
    assert cli.report(config)["repos_ready"] == [REPO]
    prepared.rename(config.repos_dir.parent / "removed")
    session = review_session(solo, git(origin[1], "rev-parse", "HEAD"))
    monkeypatch.setattr(review, "make_reviewer", unexpected_reviewer)

    outcome = make_executor(config, settings)(session)

    assert outcome.state == "abandoned" and outcome.effect_free
    assert outcome.detail["reason"] == reason


def test_pre_review_abandons_if_clone_disappears_before_checkout(
    solo, prepared, origin, monkeypatch
):
    config, settings, _ = solo
    session = review_session(solo, git(origin[1], "rev-parse", "HEAD"))
    session.packet["route"]["flow"] = "pre_review"
    session.packet["fix_route"] = session.packet["route"]

    def remove_clone(*args):
        prepared.rename(config.repos_dir.parent / "removed")

    monkeypatch.setattr(pre_review.credential_check, "preflight", remove_clone)
    monkeypatch.setattr(pre_review, "compute_pre_review", unexpected_reviewer)
    execute = pre_review.make_pre_review_executor(
        config, replace(settings, pre_review_builtin=True)
    )

    outcome = execute(session)

    assert outcome.state == "abandoned" and outcome.effect_free
    assert outcome.detail["reason"] == f"no clone of {REPO} on this runner"
    assert "engine" in outcome.detail["pre_review"]


@pytest.mark.parametrize(
    "make_executor",
    [
        review.make_pr_review_executor,
        implement.make_implement_executor,
        setup.make_setup_executor,
        authoring.make_authoring_executor,
    ],
)
def test_foreign_origin_fails_before_the_agent(
    solo, prepared, origin, monkeypatch, make_executor
):
    config, settings, _ = solo
    bare, seed = origin
    foreign = bare.with_suffix("")
    git(bare.parent, "clone", "--bare", str(bare), str(foreign))
    git(prepared, "remote", "set-url", "origin", str(foreign))
    assert config.clone_of(REPO) == prepared  # The marker still names this clone.
    session = review_session(solo, git(seed, "rev-parse", "HEAD"))
    monkeypatch.setattr(review, "make_reviewer", unexpected_reviewer)
    outcome = make_executor(config, settings)(session)
    assert outcome.state == "failed" and outcome.effect_free
    message = outcome.detail.get("note") or outcome.detail["error"]
    assert REPO in message
    assert "origin directory named by the plane" in message


def publish_head(seed):
    (seed / "review.txt").write_text("branch content\n")
    git(seed, "add", "review.txt")
    git(seed, "commit", "-m", "Review this branch")
    git(seed, "push", "origin", f"HEAD:refs/heads/{BRANCH}")
    return git(seed, "rev-parse", "HEAD")


def test_review_checkout_is_the_branch_at_the_head_sha(
    solo, prepared, origin, monkeypatch
):
    config, settings, _ = solo
    bare, seed = origin
    head = publish_head(seed)
    alias = bare.with_name("plane alias.git")
    alias.symlink_to(bare, target_is_directory=True)
    git(prepared, "remote", "set-url", "origin", str(alias))
    checkout_paths = []

    def reviewer(*args, cwd, **kwargs):
        checkout_paths.append(cwd)
        assert git(cwd, "rev-parse", "HEAD") == head
        assert git(cwd, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
        assert (cwd / "review.txt").read_text() == "branch content\n"

    monkeypatch.setattr(review, "make_reviewer", reviewer)
    monkeypatch.setattr(
        review,
        "compute_verdict",
        lambda *a, **kw: review.ReviewResult(True, verdict="APPROVE"),
    )
    outcome = review.make_pr_review_executor(config, settings)(
        review_session(solo, head)
    )
    assert outcome.state == "succeeded"
    assert outcome.detail["verdict"]["head_sha"] == head
    assert len(checkout_paths) == 1 and not checkout_paths[0].exists()
    assert not (prepared / "review.txt").exists()


@pytest.mark.parametrize("deleted", [False, True])
def test_moved_branch_is_a_moved_head(solo, prepared, origin, monkeypatch, deleted):
    config, settings, _ = solo
    _, seed = origin
    old_head = publish_head(seed)
    if deleted:
        git(seed, "push", "origin", f":refs/heads/{BRANCH}")
    else:
        git(seed, "commit", "--allow-empty", "-m", "Move the branch")
        git(seed, "push", "origin", f"HEAD:refs/heads/{BRANCH}")

    monkeypatch.setattr(review, "make_reviewer", unexpected_reviewer)
    outcome = review.make_pr_review_executor(config, settings)(
        review_session(solo, old_head)
    )
    assert outcome.state == "failed" and outcome.detail["head_moved"]


def test_review_refuses_a_branch_refspec(solo, prepared, origin, monkeypatch):
    config, settings, _ = solo
    head = publish_head(origin[1])
    session = review_session(solo, head, branch=f"{BRANCH}:refs/heads/main")
    monkeypatch.setattr(review, "make_reviewer", unexpected_reviewer)
    outcome = review.make_pr_review_executor(config, settings)(session)
    assert outcome.state == "failed"
    assert "invalid review branch" in outcome.detail["note"]


def test_job_cannot_fetch_secondary_solo_repositories(
    solo, prepared, origin, monkeypatch
):
    config, settings, _ = solo
    session = review_session(solo, git(origin[1], "rev-parse", "HEAD"))
    session.packet["read_repos"] = [{"repo": "local/secondary", "ref": "main"}]
    monkeypatch.setattr(review, "make_reviewer", unexpected_reviewer)
    outcome = review.make_pr_review_executor(config, settings)(session)
    assert outcome.state == "failed"
    assert "read repositories are unavailable in Solo" in outcome.detail["note"]

    outcome = audit.make_project_audit_executor(config, settings)(session)
    assert outcome.state == "failed"
    assert "project audit is unavailable in Solo" in outcome.detail["error"]


def test_cloud_prepare_and_checkout_are_unchanged(
    tmp_path, monkeypatch, origin, fixture_file_transport
):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "cloud")
    bare, seed = origin
    repo, url = "acme/app", "https://github.com/acme/app.git"
    config = config_at(tmp_path / "repos")
    settings = RuntimeSettings(state_dir=tmp_path / "state")
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=FakePlane().transport()
    )
    session = session_for(client, {"full_name": repo, "git_dir": str(bare)})
    commands = []

    def record_clone(argv, **kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "fixture stopped clone")

    make_prepare_repo_executor(config, settings, run=record_clone)(session)
    assert len(commands) == 1 and commands[0][:-1] == ["git", "clone", "-q", url]

    clone = config.workspace_for(repo)
    clone.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, "clone", str(bare), str(clone))
    assert not config.ready_repos()
    git(clone, "remote", "set-url", "origin", url)
    assert config.clone_of(repo) == clone
    assert cli.report(config)["repos_ready"] == [repo]

    git(clone, "remote", "set-url", "origin", str(bare))
    git(seed, "commit", "--allow-empty", "-m", "Pull ref only")
    git(seed, "push", "origin", "HEAD:refs/pull/12/head")
    head = git(seed, "rev-parse", "HEAD")
    mapped = config_at(config.repos_dir, {repo: {"workspace": str(clone)}})
    session.packet["pr"] = {"branch": BRANCH}
    with head_checkout(mapped, session, repo, 12, head, os.environ) as checkout:
        assert git(checkout.path, "rev-parse", "HEAD") == head
