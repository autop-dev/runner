from __future__ import annotations

import fcntl
import io
import json
import pathlib
import subprocess
import threading
from types import SimpleNamespace

import pytest

from autop_runner.config import RunnerConfig
from autop_runner.credentials import gh_wrapper, git_helper
from autop_runner.credentials.broker import TokenBroker
from autop_runner.credentials.env import job_env
from autop_runner.executor import read_repos
from autop_runner.tools import review_bash_guard
from tests.conftest import git_metadata

REPO = "acme/api"


def git(cwd: pathlib.Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=check, capture_output=True, text=True
    )
    return result.stdout.strip()


@pytest.fixture
def world(tmp_path, fixture_file_transport):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "value.txt").write_text("one\n")
    git(seed, "add", "value.txt")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")
    git(seed, "push", "-q", "origin", "main")
    clone = tmp_path / "clones" / "api"
    clone.parent.mkdir()
    git(clone.parent, "clone", "-q", str(origin), str(clone))
    (seed / "value.txt").write_text("two\n")
    git(seed, "add", "value.txt")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "two")
    git(seed, "push", "-q", "origin", "main")
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "test",
            "repos": {REPO: {"workspace": str(clone)}},
        }
    )
    packet = {"read_repos": [{"repo": REPO, "id": 2, "ref": "main"}]}
    return tmp_path, origin, clone, config, packet


def test_checkout_is_fresh_detached_and_does_not_touch_base_clone(world):
    _, origin, clone, config, packet = world
    (clone / "staged.txt").write_text("index\n")
    git(clone, "add", "staged.txt")
    (clone / "value.txt").write_text("working\n")
    merge_head = clone / ".git" / "MERGE_HEAD"
    merge_head.write_text("a" * 40 + "\n")
    before = (
        git(clone, "status", "--porcelain"),
        git(clone, "rev-parse", "HEAD"),
        git(clone, "write-tree"),
        merge_head.read_text(),
    )
    env = {}

    with read_repos.checkouts(config, packet, env, "job-1") as made:
        checkout = made[0]
        assert git(checkout.path, "symbolic-ref", "-q", "HEAD", check=False) == ""
        assert checkout.sha == git(origin, "rev-parse", "main")
        assert git(checkout.path, "rev-parse", "HEAD") == checkout.sha
        values = json.loads(env["AUTOP_READ_REPOS"])
        assert values == [
            {
                "repo": REPO,
                "ref": "main",
                "sha": checkout.sha,
                "path": str(checkout.path),
            }
        ]
        assert env["AUTOP_READ_REPO_API"] == str(checkout.path)

    assert not checkout.path.exists()
    assert before == (
        git(clone, "status", "--porcelain"),
        git(clone, "rev-parse", "HEAD"),
        git(clone, "write-tree"),
        merge_head.read_text(),
    )


def test_checkout_resolves_remote_branch_when_short_name_collides_with_tag(world):
    _, origin, clone, config, packet = world
    stale = git(clone, "rev-parse", "HEAD")
    git(clone, "tag", "origin/main", stale)

    with read_repos.checkouts(config, packet, {}, "colliding-tag") as made:
        assert made[0].sha == git(origin, "rev-parse", "refs/heads/main")
        assert made[0].sha != stale


def test_names_checkout_preserves_credential_routing_and_review_scope(
    tmp_path, monkeypatch
):
    repos = frozenset({"acme/names", "acme/api"})
    broker = SimpleNamespace(
        dir=tmp_path,
        socket_path=tmp_path / "token.sock",
        job={"repo": {"full_name": "acme/app"}},
        audit_repo=None,
        read_repos=repos,
    )
    env = job_env(broker, {"PATH": ""})
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "test",
            "repos": {repo: {"workspace": str(tmp_path / repo)} for repo in repos},
        }
    )
    for repo in repos:
        git_metadata(tmp_path / repo / ".git")
    packet = {"read_repos": [{"repo": repo, "ref": "main"} for repo in sorted(repos)]}
    requested = []

    def token(socket, *, repo=None):
        assert socket == str(broker.socket_path)
        requested.append(repo)
        return {"token": "read-token"}

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "a" * 40, "")

    monkeypatch.setattr(git_helper, "request_token", token)
    monkeypatch.setattr(gh_wrapper, "request_token", token)
    executed = []
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *args: executed.append(args))

    with read_repos.checkouts(config, packet, env, "names-collision", run=run) as made:
        names = next(item for item in made if item.repo == "acme/names")
        assert env["AUTOP_READ_REPO_NAMES"] == str(names.path)
        assert env["AUTOP_CREDENTIAL_READ_REPOS"] == "acme/api,acme/names"
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("AUTOP_REAL_GH", "/usr/bin/gh")
        monkeypatch.setenv(review_bash_guard.REPO_ENV, "acme/app")
        for repo in sorted(repos):
            output = io.StringIO()
            assert (
                git_helper.main(
                    ["get"],
                    stdin=io.StringIO(
                        f"protocol=https\nhost=github.com\npath={repo}.git\n"
                    ),
                    stdout=output,
                )
                == 0
            )
            assert "password=read-token" in output.getvalue()
            assert gh_wrapper.main(["repo", "view", "--repo", repo]) == 0
            assert executed[-1][2]["GH_TOKEN"] == "read-token"
            assert review_bash_guard.denial(f"gh repo view {repo}") is None

    assert requested == ["acme/api", "acme/api", "acme/names", "acme/names"]


@pytest.mark.parametrize("ref", ["_main", "release+2026"])
def test_checkout_accepts_git_valid_branch_names(world, ref):
    _, origin, _, config, packet = world
    git(origin, "branch", ref, "main")
    packet["read_repos"][0]["ref"] = ref

    with read_repos.checkouts(config, packet, {}, f"valid-ref-{ref}") as made:
        assert made[0].ref == ref
        assert made[0].sha == git(origin, "rev-parse", f"refs/heads/{ref}")


def test_checkout_paths_distinguish_repository_names_with_trailing_hyphen(world):
    tmp_path, origin, clone, _, packet = world
    second_origin = tmp_path / "origin-api-.git"
    git(tmp_path, "clone", "-q", "--bare", str(origin), str(second_origin))
    second_clone = clone.parent / "api-"
    git(clone.parent, "clone", "-q", str(second_origin), str(second_clone))
    second_repo = "acme/api-"
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "test",
            "repos": {
                REPO: {"workspace": str(clone)},
                second_repo: {"workspace": str(second_clone)},
            },
        }
    )
    packet["read_repos"].append({"repo": second_repo, "id": 3, "ref": "main"})

    with read_repos.checkouts(config, packet, {}, "similar-names") as made:
        assert [item.path.name for item in made] == ["api", "api-"]
        assert made[0].path != made[1].path
        assert all(item.path.is_dir() for item in made)

    assert all(not item.path.exists() for item in made)


def test_checkout_refuses_colliding_named_path_environment_variables(world):
    _, _, clone, _, _ = world
    repos = ("acme/foo-bar", "acme/foo_bar")
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "test",
            "repos": {repo: {"workspace": str(clone)} for repo in repos},
        }
    )
    packet = {
        "read_repos": [
            {"repo": repo, "id": index, "ref": "main"}
            for index, repo in enumerate(repos, start=2)
        ]
    }
    env = {}

    with (
        pytest.raises(
            read_repos.ReadRepoError,
            match=(
                r"acme/foo_bar.*AUTOP_READ_REPO_FOO_BAR.*"
                r"acme/foo-bar"
            ),
        ),
        read_repos.checkouts(config, packet, env, "env-collision"),
    ):
        raise AssertionError("not reached")

    assert env == {}
    assert not (clone.parent / ".autop-read").exists()


def test_cleanup_runs_after_body_exception_and_later_checkout_failure(world):
    _, _, clone, config, packet = world
    with (
        pytest.raises(RuntimeError),
        read_repos.checkouts(config, packet, {}, "job-exception") as made,
    ):
        path = made[0].path
        raise RuntimeError("agent failed")
    assert not path.exists()

    failed = {
        "read_repos": [
            *packet["read_repos"],
            {"repo": "acme/missing", "id": 3, "ref": "main"},
        ]
    }
    with (
        pytest.raises(read_repos.ReadRepoError, match="acme/missing"),
        read_repos.checkouts(config, failed, {}, "job-failure") as made,
    ):
        raise AssertionError("not reached")
    assert not (clone.parent / ".autop-read" / "job-failure" / "acme" / "api").exists()


def test_cleanup_prunes_registration_when_worktree_remove_fails(world):
    _, _, clone, config, packet = world
    remove_failed = False

    def fail_remove(argv, *, cwd, env, timeout):
        nonlocal remove_failed
        if argv[:3] == ["git", "worktree", "remove"]:
            remove_failed = True
            return subprocess.CompletedProcess(argv, 1, "", "injected failure")
        return subprocess.run(
            argv, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True
        )

    with read_repos.checkouts(
        config, packet, {}, "remove-failure", run=fail_remove
    ) as made:
        path = made[0].path

    assert remove_failed
    assert not path.exists()
    assert str(path) not in git(clone, "worktree", "list", "--porcelain")


def test_cleanup_serializes_job_directory_deletion_with_replacement(world, monkeypatch):
    _, _, clone, config, packet = world
    job_dir = clone.parent / ".autop-read" / "shared-job"
    lock_unlinked = threading.Event()
    finish_deletion = threading.Event()
    failures: list[BaseException] = []
    original_rmtree = read_repos.shutil.rmtree
    original_flock = fcntl.flock
    replacement_blocked = False

    def pause_deletion(path, *args, **kwargs):
        if path == job_dir and threading.current_thread().name == "read-cleanup":
            # Model rmtree unlinking the old lock before deleting the directory.
            (job_dir / ".lock").unlink()
            lock_unlinked.set()
            assert finish_deletion.wait(5), "test did not release directory deletion"
        return original_rmtree(path, *args, **kwargs)

    def probe_replacement_lock(handle, operation):
        nonlocal replacement_blocked
        if (
            threading.current_thread() is threading.main_thread()
            and pathlib.Path(handle.name).name == ".sweep.lock"
            and not finish_deletion.is_set()
        ):
            try:
                original_flock(handle, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                replacement_blocked = True
            finally:
                finish_deletion.set()
            assert replacement_blocked, "replacement entered during directory deletion"
        return original_flock(handle, operation)

    def first_attempt():
        try:
            with read_repos.checkouts(config, packet, {}, "shared-job"):
                pass
        except (
            AssertionError,
            OSError,
            subprocess.SubprocessError,
            read_repos.ReadRepoError,
        ) as exc:
            failures.append(exc)

    monkeypatch.setattr(read_repos.shutil, "rmtree", pause_deletion)
    monkeypatch.setattr(fcntl, "flock", probe_replacement_lock)
    thread = threading.Thread(target=first_attempt, name="read-cleanup")
    thread.start()
    try:
        assert lock_unlinked.wait(5)
        with read_repos.checkouts(config, packet, {}, "shared-job") as made:
            thread.join(5)
            assert not thread.is_alive()
            assert failures == []
            assert replacement_blocked
            assert (made[0].path / "value.txt").read_text() == "two\n"
            assert str(made[0].path) in git(clone, "worktree", "list", "--porcelain")
    finally:
        finish_deletion.set()
        thread.join(5)

    assert not job_dir.exists()
    assert str(made[0].path) not in git(clone, "worktree", "list", "--porcelain")


def test_sweep_removes_free_orphan_and_keeps_held_job(world):
    _, _, clone, _, _ = world
    root = clone.parent / ".autop-read"
    free = root / "free" / "api"
    held = root / "held" / "api"
    free.parent.mkdir(parents=True)
    held.parent.mkdir(parents=True)
    (free.parent / ".lock").touch()
    held_lock = (held.parent / ".lock").open("a+")
    fcntl.flock(held_lock, fcntl.LOCK_EX)
    git(clone, "worktree", "add", "-q", "--detach", str(free), "HEAD")
    git(clone, "worktree", "add", "-q", "--detach", str(held), "HEAD")

    try:
        read_repos.sweep_orphans(clone, {})
        assert not free.exists()
        assert held.exists()
    finally:
        held_lock.close()
        read_repos.sweep_orphans(clone, {})


def test_job_lock_is_published_atomically_with_respect_to_sweeper(world, monkeypatch):
    _, _, clone, config, packet = world
    job_lock_open = threading.Event()
    release_job_lock = threading.Event()
    sweeper_at_root_lock = threading.Event()
    checkout_ready = threading.Event()
    release_checkout = threading.Event()
    failures: list[BaseException] = []
    original_open = pathlib.Path.open

    def coordinated_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        thread_name = threading.current_thread().name
        if path.name == ".lock" and thread_name == "read-checkout":
            job_lock_open.set()
            if not release_job_lock.wait(5):
                raise AssertionError("test did not release job lock publication")
        elif path.name == ".sweep.lock" and thread_name == "read-sweeper":
            sweeper_at_root_lock.set()
        return handle

    monkeypatch.setattr(pathlib.Path, "open", coordinated_open)

    def checkout_worker():
        try:
            with read_repos.checkouts(config, packet, {}, "racing-job") as made:
                checkout_ready.set()
                if not release_checkout.wait(5):
                    raise AssertionError("test did not release live checkout")
                assert made[0].path.is_dir()
        except (
            AssertionError,
            OSError,
            subprocess.SubprocessError,
            read_repos.ReadRepoError,
        ) as exc:
            failures.append(exc)

    def sweep_worker():
        try:
            read_repos.sweep_orphans(clone, {})
        except (
            AssertionError,
            OSError,
            subprocess.SubprocessError,
            read_repos.ReadRepoError,
        ) as exc:
            failures.append(exc)

    checkout_thread = threading.Thread(target=checkout_worker, name="read-checkout")
    checkout_thread.start()
    assert job_lock_open.wait(5)
    sweep_thread = threading.Thread(target=sweep_worker, name="read-sweeper")
    sweep_thread.start()
    assert sweeper_at_root_lock.wait(5)
    release_job_lock.set()
    assert checkout_ready.wait(5)
    sweep_thread.join(5)
    release_checkout.set()
    checkout_thread.join(5)

    assert not checkout_thread.is_alive()
    assert not sweep_thread.is_alive()
    assert failures == []


def test_overlapping_attempt_is_refused_without_blocking_multiple_repos(
    world, monkeypatch
):
    tmp_path, origin, clone, _, packet = world
    second_clone = clone.parent / "worker"
    git(clone.parent, "clone", "-q", str(origin), str(second_clone))
    second_repo = "acme/worker"
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "test",
            "repos": {
                REPO: {"workspace": str(clone)},
                second_repo: {"workspace": str(second_clone)},
            },
        }
    )
    packet["read_repos"].append({"repo": second_repo, "id": 3, "ref": "main"})
    first_checkout_held = threading.Event()
    release_first_attempt = threading.Event()
    first_made: list[read_repos.ReadCheckout] = []
    failures: list[BaseException] = []
    original_flock = fcntl.flock

    def require_nonblocking_job_lock(handle, operation):
        if (
            threading.current_thread() is threading.main_thread()
            and pathlib.Path(handle.name).name == ".lock"
        ):
            assert operation & fcntl.LOCK_NB
        return original_flock(handle, operation)

    def pause_before_second_repo(argv, *, cwd, env, timeout):
        if cwd == second_clone and argv[:2] == ["git", "check-ref-format"]:
            first_checkout_held.set()
            if not release_first_attempt.wait(5):
                raise AssertionError("test did not release the first attempt")
        return subprocess.run(
            argv, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True
        )

    def first_attempt():
        try:
            with read_repos.checkouts(
                config, packet, {}, "shared-job", run=pause_before_second_repo
            ) as made:
                first_made.extend(made)
        except (
            AssertionError,
            OSError,
            subprocess.SubprocessError,
            read_repos.ReadRepoError,
        ) as exc:
            failures.append(exc)

    monkeypatch.setattr(fcntl, "flock", require_nonblocking_job_lock)
    thread = threading.Thread(target=first_attempt, name="first-read-attempt")
    thread.start()
    assert first_checkout_held.wait(5)
    try:
        with (
            pytest.raises(
                read_repos.ReadRepoError, match=f"{REPO}.*already active"
            ) as refused,
            read_repos.checkouts(config, packet, {}, "shared-job"),
        ):
            raise AssertionError("overlapping attempt unexpectedly started")
        assert refused.value.retryable is True
    finally:
        release_first_attempt.set()
        thread.join(5)

    assert not thread.is_alive()
    assert failures == []
    assert [item.repo for item in first_made] == [REPO, second_repo]
    assert not (tmp_path / "clones" / ".autop-read" / "shared-job").exists()


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired(["git", "check-ref-format"], 30),
        OSError("clone directory became unavailable"),
    ],
    ids=["timeout", "filesystem-error"],
)
def test_setup_exception_does_not_cleanup_overlapping_attempt(world, failure):
    _, _, clone, config, packet = world

    def failed_setup(argv, *, cwd, env, timeout):
        if argv[:2] == ["git", "check-ref-format"]:
            raise failure
        return subprocess.run(
            argv, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True
        )

    with read_repos.checkouts(config, packet, {}, "shared-job") as active:
        path = active[0].path
        with (
            pytest.raises(read_repos.ReadRepoError, match=REPO),
            read_repos.checkouts(config, packet, {}, "shared-job", run=failed_setup),
        ):
            pass

        assert path.is_dir()
        assert str(path) in git(clone, "worktree", "list", "--porcelain")


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired(["git", "worktree", "add"], 30),
        OSError("worktree directory became unavailable"),
    ],
    ids=["timeout", "filesystem-error"],
)
def test_interrupted_worktree_add_is_named_and_cleans_partial_registration(
    world, failure
):
    _, _, clone, config, packet = world
    path = clone.parent / ".autop-read" / "interrupted" / "acme" / "api"

    def interrupted(argv, *, cwd, env, timeout):
        result = subprocess.run(
            argv, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True
        )
        if argv[:3] == ["git", "worktree", "add"]:
            raise failure
        return result

    with (
        pytest.raises(read_repos.ReadRepoError, match=REPO),
        read_repos.checkouts(config, packet, {}, "interrupted", run=interrupted),
    ):
        pass

    assert not path.exists()
    assert str(path) not in git(clone, "worktree", "list", "--porcelain")


def test_checkout_filesystem_error_names_repository(world, monkeypatch):
    _, _, _, config, packet = world
    original_mkdir = pathlib.Path.mkdir

    def unavailable(path, *args, **kwargs):
        if path.name == ".autop-read":
            raise OSError("read checkout root is unavailable")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "mkdir", unavailable)

    with (
        pytest.raises(read_repos.ReadRepoError, match=REPO),
        read_repos.checkouts(config, packet, {}, "filesystem-error"),
    ):
        pass


def test_check_ref_failure_becomes_named_setup_outcome_through_job_context(
    world, monkeypatch
):
    _, _, _, config, packet = world
    original_run = subprocess.run

    def unavailable(argv, *, cwd, env, timeout, **kwargs):
        if argv[:2] == ["git", "check-ref-format"]:
            raise OSError("clone directory became unavailable")
        return original_run(argv, cwd=cwd, env=env, timeout=timeout, **kwargs)

    class Broker:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(subprocess, "run", unavailable)
    monkeypatch.setattr(read_repos, "job_env", lambda broker, base: dict(base or {}))
    session = SimpleNamespace(
        client=object(), job={"job_id": "check-ref-failure"}, lose=lambda: None
    )

    with read_repos.job_context(config, session, packet, broker_cls=Broker) as prepared:
        env, made, outcome = prepared

    assert env is None
    assert made == []
    assert outcome is not None
    assert outcome.detail["setup"] == "read_repo_checkout"
    assert REPO in outcome.detail["note"]
    assert "clone directory became unavailable" in outcome.detail["note"]


def test_missing_clone_and_refused_fetch_name_repo_and_leave_no_tree(world):
    _, _, clone, config, packet = world
    missing_config = RunnerConfig.from_dict(
        {"schema_version": 1, "name": "test", "repos": {}}
    )
    with (
        pytest.raises(read_repos.ReadRepoError, match=REPO),
        read_repos.checkouts(missing_config, packet, {}, "missing"),
    ):
        pass

    def refused(argv, *, cwd, env, timeout):
        if argv[1:2] == ["fetch"]:
            return subprocess.CompletedProcess(argv, 128, "", "access refused")
        return subprocess.run(
            argv, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True
        )

    with (
        pytest.raises(read_repos.ReadRepoError, match=REPO),
        read_repos.checkouts(config, packet, {}, "refused", run=refused),
    ):
        pass
    assert not (clone.parent / ".autop-read" / "refused" / "acme" / "api").exists()


def test_failed_fetch_reports_read_token_request_and_issue_without_token(
    world, monkeypatch
):
    _, _, clone, config, packet = world

    # The fetch below is mocked and PATH is intentionally empty. Stub only
    # the config reader so inspection can pass before that fetch is attempted.
    def list_config(argv, **kwargs):
        assert argv == [
            "git",
            "config",
            "--file",
            str(clone / ".git/config"),
            "--no-includes",
            "--null",
            "--list",
        ]
        return subprocess.CompletedProcess(argv, 0, b"core.bare\nfalse\0", b"")

    monkeypatch.setattr(subprocess, "run", list_config)

    class Client:
        def __init__(self):
            self.calls = []

        def publishing_token(self, job, **kwargs):
            self.calls.append((job, kwargs))
            return {"token": "secret-read-token"}

    job = {
        "job_id": "failed-read",
        "kind": "pre_review",
        "repo": {"full_name": "acme/app"},
    }
    client = Client()
    with TokenBroker(client, job, read_repos=frozenset({REPO})) as broker:
        env = job_env(broker, {"PATH": ""})
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        def failed_fetch(argv, **kwargs):
            if argv[1:2] == ["fetch"]:
                output = io.StringIO()
                git_helper.main(
                    ["get"],
                    stdin=io.StringIO(
                        f"protocol=https\nhost=github.com\npath={REPO}.git\n"
                    ),
                    stdout=output,
                )
                assert output.getvalue().endswith("password=secret-read-token\n")
                return subprocess.CompletedProcess(argv, 128, "", "not found")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            pytest.raises(read_repos.ReadRepoError) as raised,
            read_repos.checkouts(config, packet, env, "failed-read", run=failed_fetch),
        ):
            pass

    reason = str(raised.value)
    assert "read-scoped token requested=yes, issued=yes" in reason
    assert "secret-read-token" not in reason
    assert client.calls == [(job, {"read_repo": REPO})]
