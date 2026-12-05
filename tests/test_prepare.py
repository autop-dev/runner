"""prepare_repo on the runner (spec prepare-repo.md)."""

from __future__ import annotations

import pathlib
import subprocess

import pytest

from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig, git_read_env
from autop_runner.executor import flowkit
from autop_runner.executor.prepare import make_prepare_repo_executor
from autop_runner.executor.registry import build_executors
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane

# Preparation fixtures substitute disposable file remotes for GitHub.
pytestmark = pytest.mark.usefixtures("fixture_file_transport")


def git(cwd, *args):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=git_read_env(),
    ).stdout.strip()


class _Session:
    def __init__(self, repo: str):
        self.job = {"repo": {"id": 1, "full_name": repo}}


def test_clone_for_sees_a_clone_made_after_startup(tmp_path):
    """Regression pin: the lookup is not cached. One shared config object
    answers "abandon" and then, once the clone exists, the path. Every flow
    executor calls `clone_for` per job (none keeps a module- or
    closure-level dict of repos), so this is what a long-running runner sees
    after the plane prepares a repo."""
    repos = tmp_path / "repos"
    repos.mkdir()
    config = RunnerConfig.from_dict(
        {"schema_version": 1, "name": "mini", "repos": {}, "repos_dir": str(repos)}
    )
    repo, path, refused = flowkit.clone_for(config, _Session("acme/app"))
    assert path is None and refused.state == "abandoned"
    clone = repos / "app"
    clone.mkdir()
    git(clone, "init", "-q")
    git(clone, "remote", "add", "origin", "https://github.com/acme/app.git")
    repo, path, refused = flowkit.clone_for(config, _Session("acme/app"))
    assert (repo, path, refused) == ("acme/app", clone, None)


def test_clone_for_refuses_a_clone_of_another_repo_at_the_likely_path(tmp_path):
    """`<repos_dir>/app` holds other/app: a job for acme/app must not run an
    agent inside it. Nothing ran, so the job is handed back effect-free."""
    repos = tmp_path / "repos"
    clone = repos / "app"
    clone.mkdir(parents=True)
    git(clone, "init", "-q")
    git(clone, "remote", "add", "origin", "https://github.com/other/app.git")
    repo, path, refused = flowkit.clone_for(_config(repos), _Session("acme/app"))
    assert repo == "acme/app" and path is None
    assert refused.state == "abandoned" and refused.effect_free
    assert "no clone of acme/app" in refused.detail["reason"]


def test_clone_for_prefers_the_explicit_mapping(tmp_path):
    repos = tmp_path / "repos"
    discovered = repos / "app"
    discovered.mkdir(parents=True)
    git(discovered, "init", "-q")
    git(discovered, "remote", "add", "origin", "https://github.com/acme/app.git")
    mapped = tmp_path / "elsewhere" / "app"
    mapped.mkdir(parents=True)
    git(mapped, "init", "-q")
    config = _config(repos, acme__app=mapped)
    assert flowkit.clone_for(config, _Session("acme/app")) == (
        "acme/app",
        mapped,
        None,
    )


def test_clone_for_refuses_a_mapped_directory_without_git(tmp_path):
    from autop_runner.gitenv import UnsafeRepositoryConfig

    mapped = tmp_path / "ws" / "app"
    mapped.mkdir(parents=True)
    with pytest.raises(UnsafeRepositoryConfig, match="inspection failed"):
        flowkit.clone_for(_config(acme__app=mapped), _Session("acme/app"))


def test_clone_for_names_a_job_without_a_repo(tmp_path):
    repo, path, refused = flowkit.clone_for(_config(tmp_path), _Session(""))
    assert (repo, path) == ("", None)
    assert refused.effect_free and refused.detail["reason"] == "job names no repo"


def _origin(tmp_path) -> pathlib.Path:
    origin = tmp_path / "remotes" / "acme" / "app.git"
    origin.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "README.md").write_text("app\n")
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    git(seed, *ident, "add", "-A")
    git(seed, *ident, "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "main")
    return origin


def _config(repos_dir=None, **repos):
    raw = {"schema_version": 1, "name": "mini", "repos": {}}
    if repos_dir is not None:
        raw["repos_dir"] = str(repos_dir)
    for name, path in repos.items():
        raw["repos"][name.replace("__", "/")] = {"workspace": str(path)}
    return RunnerConfig.from_dict(raw)


def _run(
    tmp_path, config, *, repo="acme/app", branch="main", remote_base=None, run=None
):
    plane = FakePlane()
    plane.add_job(
        kind="prepare_repo",
        repo={"id": 1, "full_name": repo, "default_branch": branch},
        runner_id="r-1",
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    executors = build_executors(config, settings, base_env=env)
    if remote_base is not None:
        executors["prepare_repo"] = make_prepare_repo_executor(
            config, settings, env, remote_base=remote_base, run=run
        )
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    worker = Worker(client, {}, sleep=lambda _: None, executors=executors)
    job = client.claim(wait_seconds=0, request_id="req-1")["job"]
    worker.execute(job)
    return plane.terminal[job["attempt_id"]], plane


def test_clones_into_repos_dir_and_reports_head(tmp_path):
    origin = _origin(tmp_path)
    repos = tmp_path / "repos"
    base = f"file://{tmp_path}/remotes/"
    report, _ = _run(tmp_path, _config(repos), remote_base=base)
    assert report["action"] == "complete", report
    clone = repos / "acme" / "app"
    assert (clone / ".git").is_dir()
    assert git(clone, "remote", "get-url", "origin") == f"{base}acme/app.git"
    assert report["outcome"]["repo"] == "acme/app"
    assert report["outcome"]["path"] == str(clone)
    assert report["outcome"]["head"] == git(origin, "rev-parse", "main")
    assert not list(repos.glob(".prepare-*"))  # no temp dir left behind


def test_rerun_on_an_existing_clone_fetches_and_succeeds(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    base = f"file://{tmp_path}/remotes/"
    first, _ = _run(tmp_path, _config(repos), remote_base=base)
    second, plane = _run(tmp_path, _config(repos), remote_base=base)
    assert second["action"] == "complete", second
    assert second["outcome"]["path"] == first["outcome"]["path"]
    lines = [e["detail"].get("line", "") for e in plane.events["att-job-1"]]
    assert any(line.startswith("fetching acme/app") for line in lines), lines


def test_an_origin_with_a_trailing_slash_is_the_same_clone(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    base = f"file://{tmp_path}/remotes/"
    _run(tmp_path, _config(repos), remote_base=base)
    git(repos / "acme" / "app", "remote", "set-url", "origin", f"{base}acme/app/")
    report, _ = _run(tmp_path, _config(repos), remote_base=base)
    assert report["action"] == "complete", report


def test_a_foreign_directory_at_the_target_is_refused(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    (repos / "acme" / "app").mkdir(parents=True)
    (repos / "acme" / "app" / "keep.txt").write_text("mine\n")
    base = f"file://{tmp_path}/remotes/"
    report, _ = _run(tmp_path, _config(repos), remote_base=base)
    assert report["action"] == "fail"
    assert report["retryable"] is False
    assert report["effect_free"] is True
    assert "not a clone of acme/app" in report["outcome"]["error"]
    assert (repos / "acme" / "app" / "keep.txt").exists()


def test_a_clone_of_another_repo_at_the_target_is_refused(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    other = repos / "acme" / "app"
    other.mkdir(parents=True)
    git(other, "init", "-q")
    git(other, "remote", "add", "origin", "https://github.com/other/app.git")
    # Mapped explicitly: discovery would not offer a clone of other/app.
    config = _config(repos, acme__app=other)
    base = f"file://{tmp_path}/remotes/"
    report, _ = _run(tmp_path, config, remote_base=base)
    assert report["action"] == "fail"
    assert report["retryable"] is False
    assert "not a clone of acme/app" in report["outcome"]["error"]
    assert "other/app" in report["outcome"]["error"]


def test_a_credential_in_a_foreign_origin_is_not_echoed(tmp_path):
    repos = tmp_path / "repos"
    other = repos / "acme" / "app"
    other.mkdir(parents=True)
    git(other, "init", "-q")
    secret = "ghp_" + "s" * 36
    git(other, "remote", "add", "origin", f"https://x:{secret}@github.com/o/app.git")
    report, _ = _run(tmp_path, _config(repos, acme__app=other), remote_base="x/")
    assert report["action"] == "fail"
    assert secret not in report["outcome"]["error"]


def test_missing_remote_fails_finally_and_leaves_nothing(tmp_path):
    """A missing path answers "does not appear to be a git repository", a
    local/SSH wording that never heals by retrying (over HTTPS a missing
    repo says "Repository not found", also final)."""
    repos = tmp_path / "repos"
    base = f"file://{tmp_path}/nowhere/"
    report, _ = _run(tmp_path, _config(repos), remote_base=base)
    assert report["action"] == "fail"
    assert report["retryable"] is False
    assert "clone failed" in report["outcome"]["error"]
    assert not (repos / "acme" / "app").exists()
    assert not repos.exists() or not list(repos.glob(".prepare-*"))


def test_a_missing_default_branch_is_not_retried(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    base = f"file://{tmp_path}/remotes/"
    report, _ = _run(tmp_path, _config(repos), branch="trunk", remote_base=base)
    assert report["action"] == "fail"
    assert report["retryable"] is False
    assert "has no branch trunk" in report["outcome"]["error"]
    assert not (repos / "acme" / "app").exists()
    assert not list(repos.glob(".prepare-*"))


def test_without_repos_dir_or_mapping_the_job_fails_for_the_operator(tmp_path):
    report, _ = _run(tmp_path, _config())
    assert report["action"] == "fail"
    assert report["retryable"] is False
    assert "repos_dir" in report["outcome"]["error"]


def test_a_git_timeout_fails_retryably(tmp_path):
    repos = tmp_path / "repos"

    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))

    session = _FakeSession("acme/app")
    execute = make_prepare_repo_executor(
        _config(repos), RuntimeSettings(state_dir=tmp_path), {}, run=run
    )
    outcome = execute(session)
    assert (outcome.state, outcome.retryable, outcome.effect_free) == (
        "failed",
        True,
        True,
    )
    assert "timed out" in outcome.detail["error"]
    assert not list(repos.glob(".prepare-*"))


def _execute(tmp_path, run, repos=None):
    execute = make_prepare_repo_executor(
        _config(repos or tmp_path / "repos"),
        RuntimeSettings(state_dir=tmp_path),
        {"PATH": "/usr/bin:/bin"},
        run=run,
    )
    return execute(_FakeSession("acme/app"))


def _done(argv, code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr=stderr)


def test_no_token_from_the_helper_is_retried(tmp_path):
    """Installation lag or a plane blip: the credential helper answers
    nothing, and with prompts disabled git says it could not read a username.
    The token may be obtainable on the next attempt."""
    stderr = (
        "fatal: could not read Username for 'https://github.com': "
        "terminal prompts disabled\n"
    )

    def run(argv, **kw):
        return _done(argv, 128, stderr=stderr)

    outcome = _execute(tmp_path, run)
    assert (outcome.state, outcome.retryable, outcome.effect_free) == (
        "failed",
        True,
        True,
    )
    assert "could not read Username" in outcome.detail["error"]


def test_a_missing_git_binary_fails_finally(tmp_path):
    def run(argv, **kw):
        raise FileNotFoundError(2, "No such file or directory", "git")

    outcome = _execute(tmp_path, run)
    assert (outcome.state, outcome.retryable, outcome.effect_free) == (
        "failed",
        False,
        True,
    )
    assert "git" in outcome.detail["error"]
    assert not list((tmp_path / "repos").glob(".prepare-*"))


def test_an_unreadable_head_after_the_clone_is_a_failure(tmp_path):
    def run(argv, **kw):
        if argv[1] == "clone":
            pathlib.Path(argv[-1]).mkdir()
            return _done(argv)
        if argv[1:3] == ["rev-parse", "--verify"]:
            return _done(argv, stdout="abc\n")
        if argv[1] == "rev-parse":
            return _done(argv, 128, stderr="fatal: bad revision\n")
        return _done(argv)

    outcome = _execute(tmp_path, run)
    assert (outcome.state, outcome.retryable, outcome.effect_free) == (
        "failed",
        False,
        True,
    )
    assert "head" in outcome.detail["error"]


def test_a_stale_clone_left_by_a_crash_is_removed(tmp_path):
    import os
    import time

    _origin(tmp_path)
    repos = tmp_path / "repos"
    stale = repos / "acme" / ".prepare-crashed"
    (stale / "clone").mkdir(parents=True)
    old = time.time() - 2 * 3600
    os.utime(stale, (old, old))
    fresh = repos / "acme" / ".prepare-running"
    fresh.mkdir()
    base = f"file://{tmp_path}/remotes/"
    report, _ = _run(tmp_path, _config(repos), remote_base=base)
    assert report["action"] == "complete", report
    assert not stale.exists()
    assert fresh.exists()  # another job's clone in progress is left alone


def test_the_clone_runs_with_the_job_env_and_a_github_https_url(tmp_path):
    """The env the clone gets: repo-redirecting and credential variables
    gone, the broker socket and our credential helper in, prompts off."""
    seen: list[tuple[list[str], dict]] = []

    def run(argv, **kw):
        seen.append((list(argv), dict(kw["env"])))
        return _done(argv, 128, stderr="remote: Repository not found.\n")

    execute = make_prepare_repo_executor(
        _config(tmp_path / "repos"),
        RuntimeSettings(state_dir=tmp_path),
        {
            "GIT_DIR": "/x",
            "GIT_CONFIG_PARAMETERS": "y",
            "GH_TOKEN": "t",
            "PATH": "/usr/bin:/bin",
        },
        run=run,
    )
    outcome = execute(_FakeSession("acme/app"))
    assert outcome.state == "failed" and outcome.retryable is False
    clones = [(a, e) for a, e in seen if a[1] == "clone"]
    assert len(clones) == 1
    argv, env = clones[0]
    assert argv[:4] == ["git", "clone", "-q", "https://github.com/acme/app.git"]
    dest = pathlib.Path(argv[4])
    assert dest.name == "clone" and dest.parent.name.startswith(".prepare-")
    assert dest.parent.parent == tmp_path / "repos" / "acme"
    for name in ("GIT_DIR", "GIT_CONFIG_PARAMETERS", "GH_TOKEN"):
        assert name not in env
    assert env["AUTOP_TOKEN_SOCKET"]
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert any(
        k.startswith("GIT_CONFIG_VALUE_") and "autop_runner.credentials.git_helper" in v
        for k, v in env.items()
    )


def test_an_aborted_job_does_not_clone(tmp_path):
    calls = []
    session = _FakeSession("acme/app")
    session.abort.set()
    execute = make_prepare_repo_executor(
        _config(tmp_path / "repos"),
        RuntimeSettings(state_dir=tmp_path),
        {},
        run=lambda argv, **kw: calls.append(argv),
    )
    outcome = execute(session)
    assert outcome.state == "abandoned" and outcome.effect_free
    assert not [a for a in calls if "clone" in a]


def test_an_unplaceable_target_fails_effect_free(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    repos.write_text("a file where repos_dir should be\n")
    base = f"file://{tmp_path}/remotes/"
    report, _ = _run(tmp_path, _config(repos), remote_base=base)
    assert report["action"] == "fail", report
    assert report["retryable"] is False and report["effect_free"] is True
    assert "cannot place the clone" in report["outcome"]["error"]
    assert str(repos / "acme" / "app") in report["outcome"]["error"]


def test_a_directory_appearing_before_the_rename_fails_retryably(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    target = repos / "acme" / "app"

    def run(argv, **kw):
        p = subprocess.run(argv, capture_output=True, text=True, **kw)
        if argv[1] == "clone" and p.returncode == 0:
            target.mkdir()
            (target / "late.txt").write_text("raced\n")
        return p

    base = f"file://{tmp_path}/remotes/"
    report, _ = _run(tmp_path, _config(repos), remote_base=base, run=run)
    assert report["action"] == "fail", report
    assert report["retryable"] is True and report["effect_free"] is True
    assert "cannot place the clone at" in report["outcome"]["error"]
    assert (target / "late.txt").exists()
    assert not list(repos.glob(".prepare-*"))


def test_an_existing_clone_whose_origin_lacks_the_branch_fails(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    base = f"file://{tmp_path}/remotes/"
    _run(tmp_path, _config(repos), remote_base=base)
    report, _ = _run(tmp_path, _config(repos), branch="nope", remote_base=base)
    assert report["action"] == "fail"
    assert report["retryable"] is False and report["effect_free"] is True
    assert "no branch nope" in report["outcome"]["error"]


def test_the_fetch_path_reports_fetched(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    base = f"file://{tmp_path}/remotes/"
    _run(tmp_path, _config(repos), remote_base=base)
    _report, plane = _run(tmp_path, _config(repos), remote_base=base)
    lines = [e["detail"].get("line", "") for e in plane.events["att-job-1"]]
    assert any(line.startswith("fetched acme/app at ") for line in lines), lines
    assert not any(line.startswith("cloned ") for line in lines), lines


def test_the_origin_comparison_ignores_case_slash_and_suffix():
    from autop_runner.executor.prepare import same_origin

    url = "https://github.com/acme/app.git"
    assert same_origin("https://github.com/Acme/App.git", url)
    assert same_origin("https://github.com/acme/app/", url)
    assert same_origin("https://github.com/ACME/APP", url)
    assert not same_origin("https://github.com/acme/app2.git", url)
    assert not same_origin("", url)
    # an SSH origin names the same repository
    assert same_origin("git@github.com:acme/app", url)
    assert same_origin("ssh://git@github.com/Acme/app.git", url)
    assert not same_origin("git@github.com:other/app.git", url)


def test_a_malformed_repo_name_is_named_as_such(tmp_path):
    report, _ = _run(tmp_path, _config(tmp_path / "repos"), repo="../etc")
    assert report["action"] == "fail" and report["retryable"] is False
    error = report["outcome"]["error"]
    assert "malformed" in error and "../etc" in error


def test_transient_git_errors_are_recognised_by_phrase():
    from autop_runner.executor.prepare import is_transient

    assert is_transient("fatal: unable to access: Could not resolve host")
    assert is_transient("error: RPC failed; HTTP 503 curl 22")
    assert is_transient("fatal: the remote end hung up unexpectedly")
    assert not is_transient("fatal: repository 'x' not found (id 5003)")
    assert not is_transient("error: connection string rejected")


def test_git_s_real_server_and_connection_wordings_are_transient():
    from autop_runner.executor.prepare import is_transient

    url = "https://github.com/acme/app.git/"
    for reason in (
        f"fatal: unable to access '{url}': The requested URL returned error: 503",
        f"fatal: unable to access '{url}': The requested URL returned error: 500",
        "fatal: unable to access 'x': Failed to connect to github.com port 443"
        " after 75001 ms: Couldn't connect to server",
        "curl: (7) Couldn't connect to server",
        "error: RPC failed; curl 56 LibreSSL SSL_read: Connection reset",
        "fatal: early EOF",
        "error: RPC failed; HTTP 502 curl 22",
    ):
        assert is_transient(reason), reason
    for reason in (
        f"fatal: unable to access '{url}': The requested URL returned error: 404",
        "remote: Repository not found.",
        # local-path and SSH wordings; over HTTPS they do not occur
        "fatal: '/x/app.git' does not appear to be a git repository",
        "fatal: Could not read from remote repository.",
    ):
        assert not is_transient(reason), reason


def test_registry_knows_the_kind(tmp_path):
    executors = build_executors(_config(tmp_path), RuntimeSettings(state_dir=tmp_path))
    assert "prepare_repo" in executors


class _FakeSession:
    """Just enough of LeaseSession for executor-level tests. The executor
    still opens a real `TokenBroker` socket in a temp dir; with `client=None`
    it would fail if asked, and no test's injected `run` ever asks it."""

    def __init__(self, repo: str):
        import threading

        self.job = {"repo": {"id": 1, "full_name": repo, "default_branch": "main"}}
        self.packet = {}
        self.client = None
        self.abort = threading.Event()
        self.lines: list[str] = []

    def sink(self):
        session = self

        class _Sink:
            def activity(self, line):
                session.lines.append(line)

            def update(self, **fields):
                pass

        return _Sink()


def test_prepare_same_named_repo_preserves_existing_flat_clone(tmp_path):
    _origin(tmp_path)
    repos = tmp_path / "repos"
    existing = repos / "app"
    existing.mkdir(parents=True)
    git(existing, "init", "-q")
    git(existing, "remote", "add", "origin", "https://github.com/other/app.git")
    report, _ = _run(
        tmp_path, _config(repos), remote_base=f"file://{tmp_path}/remotes/"
    )
    assert report["action"] == "complete", report
    assert (repos / "acme" / "app" / ".git").is_dir()
    assert (
        git(existing, "remote", "get-url", "origin")
        == "https://github.com/other/app.git"
    )
