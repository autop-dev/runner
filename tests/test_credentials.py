"""Per-job publishing credentials: broker, git helper, gh wrapper, job env."""

from __future__ import annotations

import errno
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import stat
import subprocess
import sys

import pytest

from autop_runner.client import PlaneClient
from autop_runner.credentials import env as env_module
from autop_runner.credentials import gh_wrapper, git_helper, git_wrapper, push_refs
from autop_runner.credentials.broker import (
    TokenBroker,
    request_push_refs,
    request_token,
    scoped_push_env,
)
from autop_runner.credentials.env import job_env
from tests.conftest import undone
from tests.fakeplane import BOT_IDENTITY, CREDENTIAL, FakePlane


@pytest.fixture
def leased():
    plane = FakePlane()
    plane.add_job(duration_seconds=0)
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    job = client.claim(wait_seconds=0, request_id="req-12345678")["job"]
    with TokenBroker(client, job) as broker:
        yield plane, job, broker


def test_broker_serves_a_fresh_token_per_request(leased):
    plane, _, broker = leased
    first = request_token(str(broker.socket_path))["token"]
    second = request_token(str(broker.socket_path))["token"]
    assert first != second and plane.tokens == [first, second]
    assert stat.S_IMODE(broker.dir.stat().st_mode) == 0o700


def test_broker_fails_closed_on_a_stale_lease(leased):
    plane, job, broker = leased
    plane.stale.add(job["attempt_id"])
    answer = request_token(str(broker.socket_path))
    assert "token" not in answer and "superseded" in answer["error"]


def test_broker_socket_disappears_with_the_job(leased):
    _, _, broker = leased
    broker.stop()
    assert not broker.dir.exists()
    with pytest.raises(OSError):
        request_token(str(broker.socket_path))


def test_broker_push_answer_names_its_private_scratch(leased):
    _, job, plain = leased
    with TokenBroker(
        plain.client,
        job,
        push_refs="refs/heads/authoring/s1",
        push_repo="acme/control",
        push_scratch=True,
        gh_mode="authoring",
    ) as broker:
        scratch = pathlib.Path(broker.scratch)
        assert scratch == (broker.dir / "tmp").resolve()
        assert scratch.is_dir()
        assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
        assert request_push_refs(str(broker.socket_path)) == (
            "refs/heads/authoring/s1",
            "acme/control",
            str(scratch),
            False,
        )
    assert not scratch.exists()


def test_broker_push_answer_has_no_scratch_by_default(leased):
    _, _, broker = leased
    assert request_push_refs(str(broker.socket_path)) == ("", "", "", False)


def test_broker_push_answer_excludes_authoring_shorthand(leased):
    _, job, plain = leased
    with TokenBroker(
        plain.client,
        job,
        gh_mode="authoring",
        push_refs=AUTHORING_REF,
    ) as broker:
        assert request_push_refs(str(broker.socket_path)) == (
            AUTHORING_REF,
            "",
            "",
            False,
        )


def test_runner_push_scope_is_capability_bound_and_revoked(leased):
    _, job, plain = leased
    own = "refs/heads/feat/issue-203"
    recovery = "refs/heads/attempt-preserve/feat-issue-203-deadbeef"
    with TokenBroker(plain.client, job, push_refs=own) as broker:
        env = {"AUTOP_TOKEN_SOCKET": str(broker.socket_path)}
        assert request_push_refs(str(broker.socket_path)) == (own, "", "", True)
        assert request_push_refs(str(broker.socket_path), scope="guessed")[0] == own
        with scoped_push_env(env, recovery) as scoped:
            token = scoped["AUTOP_RUNNER_PUSH_SCOPE"]
            assert (
                request_push_refs(str(broker.socket_path), scope=token)[0] == recovery
            )
        assert request_push_refs(str(broker.socket_path), scope=token)[0] == own


def _helper(monkeypatch, broker, request: str, *argv: str) -> str:
    monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
    out = io.StringIO()
    assert (
        git_helper.main(list(argv) or ["get"], stdin=io.StringIO(request), stdout=out)
        == 0
    )
    return out.getvalue()


def test_git_helper_answers_only_github_https_get(leased, monkeypatch):
    plane, _, broker = leased
    out = _helper(monkeypatch, broker, "protocol=https\nhost=github.com\n")
    assert out == f"username=x-access-token\npassword={plane.tokens[-1]}\n"
    assert _helper(monkeypatch, broker, "protocol=https\nhost=gitlab.com\n") == ""
    assert _helper(monkeypatch, broker, "protocol=http\nhost=github.com\n") == ""
    assert (
        _helper(monkeypatch, broker, "protocol=https\nhost=github.com\n", "store") == ""
    )
    assert len(plane.tokens) == 1


def test_git_helper_prints_nothing_when_refused(leased, monkeypatch):
    plane, job, broker = leased
    plane.stale.add(job["attempt_id"])
    assert _helper(monkeypatch, broker, "protocol=https\nhost=github.com\n") == ""


def test_helper_selects_fresh_tokens_by_repository_path(leased, monkeypatch):
    plane, job, plain = leased
    job = {**job, "repo": {"full_name": "org/envoy"}}
    calls = []
    publishing_token = plain.client.publishing_token

    def observed(job, **kwargs):
        calls.append(kwargs)
        return publishing_token(job, **kwargs)

    monkeypatch.setattr(plain.client, "publishing_token", observed)
    with TokenBroker(plain.client, job, read_repos=frozenset({"org/api"})) as broker:
        env = job_env(broker, {"PATH": "/usr/bin"})
        assert env["AUTOP_CREDENTIAL_READ_REPOS"] == "org/api"
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        monkeypatch.setenv("AUTOP_JOB_REPO", env["AUTOP_JOB_REPO"])
        monkeypatch.setenv(
            "AUTOP_CREDENTIAL_READ_REPOS", env["AUTOP_CREDENTIAL_READ_REPOS"]
        )
        job_path = _helper(
            monkeypatch,
            broker,
            "protocol=https\nhost=github.com\npath=org/envoy.git\n",
        )
        no_path = _helper(monkeypatch, broker, "protocol=https\nhost=github.com\n")
        read = [
            _helper(
                monkeypatch,
                broker,
                f"protocol=https\nhost=github.com\npath={path}\n",
            )
            for path in ("org/api", "org/api.git")
        ]
        before = len(plane.requests)
        for path in (
            "org/undeclared.git",
            "org/undeclared/extra",
            "github.com/org/api",
        ):
            assert (
                _helper(
                    monkeypatch,
                    broker,
                    f"protocol=https\nhost=github.com\npath={path}\n",
                )
                == ""
            )
        assert len(plane.requests) == before

    assert all("password=" in answer for answer in [job_path, no_path, *read])
    bodies = [body for path, body in plane.requests if path.endswith("/token")]
    assert [body.get("read_repo") for body in bodies] == [
        None,
        None,
        "org/api",
        "org/api",
    ]
    assert calls == [{}, {}, {"read_repo": "org/api"}, {"read_repo": "org/api"}]
    printed = [
        answer.split("password=", 1)[1].strip() for answer in [job_path, no_path, *read]
    ]
    assert printed == plane.tokens
    assert len({answer.split("password=", 1)[1] for answer in read}) == 2


@pytest.mark.parametrize("entrypoint", ["git_helper", "gh_wrapper"])
def test_installed_credential_entrypoints_ignore_checkout_package(
    leased, tmp_path, monkeypatch, entrypoint
):
    plane, job, plain = leased
    fake_package = tmp_path / "autop_runner"
    fake_package.mkdir()
    (fake_package / "__init__.py").write_text(
        'raise RuntimeError("job repository code executed")\n'
    )
    real_gh = tmp_path / "real-gh"
    real_gh.write_text("#!/bin/sh\nprintf 'real gh\\n'\n")
    real_gh.chmod(0o700)
    # Exercise installed-package resolution, without the checkout PYTHONPATH
    # that job_env adds for a runner launched from source.
    monkeypatch.setattr(env_module, "_is_site_dir", lambda _root: True)
    with TokenBroker(plain.client, job, read_repos=frozenset({"org/api"})) as broker:
        env = job_env(broker, {"PATH": "/usr/bin"})
        assert "PYTHONPATH" not in env
        helper = shlex.split(env["GIT_CONFIG_VALUE_1"][1:])
        assert helper[:3] == [sys.executable, "-P", "-m"]
        gh = broker.dir / "bin" / "gh"
        assert " -P -m autop_runner.credentials.gh_wrapper " in gh.read_text()
        env["AUTOP_REAL_GH"] = str(real_gh)
        argv = (
            [*helper, "get"]
            if entrypoint == "git_helper"
            else [str(gh), "repo", "view", "--repo", "org/api"]
        )
        result = subprocess.run(
            argv,
            cwd=tmp_path,
            env=env,
            input="protocol=https\nhost=github.com\npath=org/api.git\n\n",
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    bodies = [body for path, body in plane.requests if path.endswith("/token")]
    assert [body.get("read_repo") for body in bodies] == ["org/api"]
    assert result.stderr == ""
    assert result.stdout == (
        f"username=x-access-token\npassword={plane.tokens[-1]}\n"
        if entrypoint == "git_helper"
        else "real gh\n"
    )


def test_helper_uses_the_audit_target_as_its_default_repository(leased, monkeypatch):
    plane, job, plain = leased
    job = {**job, "repo": {"full_name": "org/envoy"}}
    with TokenBroker(plain.client, job, audit_repo="org/api") as broker:
        env = job_env(broker, {"PATH": "/usr/bin"})
        assert env["AUTOP_JOB_REPO"] == "org/api"
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        monkeypatch.setenv("AUTOP_JOB_REPO", env["AUTOP_JOB_REPO"])
        monkeypatch.setenv("AUTOP_CREDENTIAL_READ_REPOS", "")
        answer = _helper(
            monkeypatch,
            broker,
            "protocol=https\nhost=github.com\npath=org/api.git\n",
        )

    assert "password=" in answer
    bodies = [body for path, body in plane.requests if path.endswith("/token")]
    assert bodies[-1]["audit_repo"] == "org/api"


def test_broker_refuses_an_undeclared_read_repo_without_a_plane_call(leased):
    plane, _, broker = leased
    before = len(plane.requests)
    answer = request_token(str(broker.socket_path), repo="org/other")
    assert answer == {"error": "not a read repository"}
    assert len(plane.requests) == before


@pytest.mark.parametrize(
    "fragments",
    [
        [b"token", b" org/api\n"],
        [b"token org/a", b"pi\n"],
    ],
)
def test_broker_reads_a_fragmented_request_through_its_newline(
    leased, fragments, monkeypatch
):
    from autop_runner.credentials import broker as brokers

    plane, job, plain = leased
    monkeypatch.setattr(brokers, "peer_pid", lambda _conn: os.getpid())

    class FragmentedRequest:
        def __init__(self):
            self.fragments = iter(fragments)
            self.answer = b""

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def settimeout(self, _timeout):
            pass

        def recv(self, size):
            fragment = next(self.fragments, b"")
            assert len(fragment) <= size
            return fragment

        def sendall(self, data):
            self.answer += data

    with TokenBroker(plain.client, job, read_repos=frozenset({"org/api"})) as broker:
        request = FragmentedRequest()
        broker._handle(request)

    assert "token" in json.loads(request.answer)
    bodies = [body for path, body in plane.requests if path.endswith("/token")]
    assert bodies[-1]["read_repo"] == "org/api"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_real_git_uses_the_job_token_and_ignores_inherited_helpers(leased, tmp_path):
    """End to end through the git binary: an inherited `credential.helper=store`
    holding the customer's own identity must not answer; ours must."""
    plane, _, broker = leased
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[credential]\n\thelper = store\n")
    (home / ".git-credentials").write_text("https://me:personal-pat@github.com\n")
    env = job_env(broker, {"PATH": os.environ["PATH"], "HOME": str(home)})
    result = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert "username=x-access-token" in result.stdout
    assert f"password={plane.tokens[-1]}" in result.stdout
    assert "personal-pat" not in result.stdout


def test_job_env_drops_variables_that_redirect_git(leased):
    """Every flow (implement, fixes, epic, pre_review, prepare) runs git with
    `job_env`: an inherited `GIT_DIR` would route all of it to one repo."""
    _, _, broker = leased
    base = {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "GIT_DIR": "/elsewhere/.git",
        "GIT_WORK_TREE": "/elsewhere",
        "GIT_NAMESPACE": "ns",
        "GIT_CONFIG_PARAMETERS": "'core.hooksPath'='/x'",
    }
    env = job_env(broker, base)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_NAMESPACE", "GIT_CONFIG_PARAMETERS"):
        assert name not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_job_env_adds_a_checkout_root_but_never_a_site_directory_to_pythonpath(
    leased, monkeypatch
):
    _, _, broker = leased
    root = str(pathlib.Path(env_module.__file__).resolve().parents[2])
    base = {"PATH": os.environ["PATH"]}

    env_module._is_site_dir.cache_clear()
    checkout_env = job_env(broker, base)
    checkout_inherited = job_env(broker, {**base, "PYTHONPATH": "/x"})
    assert checkout_env["PYTHONPATH"].startswith(root)
    assert checkout_inherited["PYTHONPATH"] == f"{root}{os.pathsep}/x"

    monkeypatch.setattr(env_module.site, "getsitepackages", lambda: [root])
    monkeypatch.setattr(
        env_module.site, "getusersitepackages", lambda: "/other/user-site"
    )
    env_module._is_site_dir.cache_clear()
    try:
        installed_env = job_env(broker, base)
        installed_empty = job_env(broker, {**base, "PYTHONPATH": ""})
        installed_inherited = job_env(broker, {**base, "PYTHONPATH": "/x"})
        assert "PYTHONPATH" not in installed_env
        assert installed_empty["PYTHONPATH"] == ""
        assert installed_inherited["PYTHONPATH"] == "/x"

        def without_pythonpath(env):
            return {key: value for key, value in env.items() if key != "PYTHONPATH"}

        assert without_pythonpath(checkout_env) == without_pythonpath(installed_env)
        assert without_pythonpath(checkout_inherited) == without_pythonpath(
            installed_inherited
        )
    finally:
        env_module._is_site_dir.cache_clear()


def test_a_child_of_a_site_installed_job_env_sees_no_runner_pythonpath(
    leased, monkeypatch
):
    _, _, broker = leased
    root = str(pathlib.Path(env_module.__file__).resolve().parents[2])
    base = {"PATH": os.environ["PATH"]}

    env_module._is_site_dir.cache_clear()
    checkout = subprocess.run(
        [sys.executable, "-c", "import os; print(os.environ.get('PYTHONPATH'))"],
        env=job_env(broker, base),
        capture_output=True,
        text=True,
        check=True,
    )
    assert checkout.stdout.strip().startswith(root)

    monkeypatch.setattr(env_module.site, "getsitepackages", list)
    monkeypatch.setattr(env_module.site, "getusersitepackages", lambda: root)
    env_module._is_site_dir.cache_clear()
    try:
        installed = subprocess.run(
            [sys.executable, "-c", "import os; print(os.environ.get('PYTHONPATH'))"],
            env=job_env(broker, base),
            capture_output=True,
            text=True,
            check=True,
        )
        assert installed.stdout.strip() == "None"
    finally:
        env_module._is_site_dir.cache_clear()


def test_job_env_sets_the_four_identity_variables(leased):
    """Spec 027 S2.1: the job commits as the claim reply's `git_identity`."""
    _, job, broker = leased
    assert job["git_identity"] == BOT_IDENTITY
    env = job_env(broker, {"PATH": "/usr/bin", "HOME": "/h"})
    for role in ("AUTHOR", "COMMITTER"):
        assert env[f"GIT_{role}_NAME"] == "autop-coder[bot]"
        assert env[f"GIT_{role}_EMAIL"] == BOT_IDENTITY["email"]


def test_job_env_drops_inherited_author_variables(leased):
    """Spec 027 S2.2: the machine's identity never survives into a job."""
    _, job, broker = leased
    base = {
        "PATH": "/usr/bin",
        "GIT_AUTHOR_NAME": "Operator",
        "GIT_AUTHOR_DATE": "2001-01-01T00:00:00",
        "GIT_COMMITTER_EMAIL": "operator@home.example",
    }
    env = job_env(broker, base)
    assert env["GIT_AUTHOR_NAME"] == "autop-coder[bot]"
    assert env["GIT_COMMITTER_EMAIL"] == BOT_IDENTITY["email"]
    assert "GIT_AUTHOR_DATE" not in env
    assert "Operator" not in env.values()
    assert "operator@home.example" not in env.values()
    # A reply without a usable identity sets none, and the inherited stay out.
    for ident in (None, "bot", {"name": "", "email": "x@y"}, {"name": "n", "email": 1}):
        broker.job = {**job, "git_identity": ident}
        env = job_env(broker, base)
        assert not any(k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")) for k in env)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_commit_under_job_env_carries_the_identity(leased, tmp_path):
    """Spec 027 S2.1/FR-009: git's environment precedence beats the clone's
    gitconfig and the machine's inherited author variables."""
    _, _, broker = leased
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Machine Owner\n\temail = owner@home.example\n"
    )
    repo = tmp_path / "repo"
    git = ["git", "-C", str(repo)]
    plain = {"PATH": os.environ["PATH"], "HOME": str(home)}
    subprocess.run(["git", "init", "-q", str(repo)], env=plain, check=True)
    subprocess.run([*git, "config", "user.name", "Someone Else"], env=plain, check=True)
    base = {**plain, "GIT_AUTHOR_NAME": "Operator", "GIT_COMMITTER_EMAIL": "op@x"}
    subprocess.run(
        [*git, "commit", "-q", "--allow-empty", "-m", "job"],
        env=job_env(broker, base),
        check=True,
    )
    log = subprocess.run(
        [*git, "log", "-1", "--format=%an|%ae|%cn|%ce"],
        env=plain,
        capture_output=True,
        text=True,
        check=True,
    )
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert log.stdout.strip() == f"{name}|{email}|{name}|{email}"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    "job_commit",
    [
        ["commit", "-q", "--amend", "--allow-empty", "-m", "job"],
        ["commit", "-q", "--allow-empty", "--reuse=HEAD"],
        ["commit", "-q", "--allow-empty", "--reedit=HEAD"],
        ["-c", "alias.ci=commit", "ci", "-q", "--amend", "--allow-empty", "-m", "job"],
        ["repo-alias", "-q", "--allow-empty", "-m", "job"],
        ["commit", "-q", "--allow-empty", "--author=Operator <op@x>", "-m", "job"],
        ["commit", "-q", "--amend", "--allow-empty", "--auth", "Op <o@x>", "-m", "job"],
    ],
)
def test_a_reused_or_authored_commit_under_job_env_takes_the_identity(
    leased, tmp_path, job_commit
):
    """Spec 027 S2.1: git keeps an amended or reused commit's author over
    `GIT_AUTHOR_*`, and `--author` overrides it, also abbreviated or behind an
    alias; the job's `git` shim makes the commit the claimed identity's."""
    _, _, broker = leased
    repo = tmp_path / "repo"
    plain = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_EDITOR": "true"}
    subprocess.run(["git", "init", "-q", str(repo)], env=plain, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "alias.repo-alias", "commit --amend"],
        env=plain,
        check=True,
    )
    operator = {
        **plain,
        "GIT_AUTHOR_NAME": "Operator",
        "GIT_AUTHOR_EMAIL": "op@home.example",
        "GIT_COMMITTER_NAME": "Operator",
        "GIT_COMMITTER_EMAIL": "op@home.example",
    }
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "op"],
        env=operator,
        check=True,
    )
    env = {**job_env(broker, operator), "GIT_EDITOR": "true"}
    subprocess.run(["git", *job_commit], cwd=repo, env=env, check=True)
    log = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%an|%ae|%cn|%ce"],
        env=plain,
        capture_output=True,
        text=True,
        check=True,
    )
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert log.stdout.splitlines()[0] == f"{name}|{email}|{name}|{email}"


_OPERATOR = {
    "GIT_AUTHOR_NAME": "Operator",
    "GIT_AUTHOR_EMAIL": "op@home.example",
    "GIT_COMMITTER_NAME": "Operator",
    "GIT_COMMITTER_EMAIL": "op@home.example",
}


def _git(repo, env, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _operator_repo(tmp_path, side_file="side.txt"):
    """A repo whose `main` and `side` each carry a commit the machine's
    operator authored and committed, `main` checked out; the plain env and
    the operator's."""
    repo = tmp_path / "repo"
    plain = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_EDITOR": "true"}
    operator = {**plain, **_OPERATOR}
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repo)], env=plain, check=True
    )
    (repo / "a.txt").write_text("base\n")
    _git(repo, operator, "add", "a.txt")
    _git(repo, operator, "commit", "-q", "-m", "base")
    _git(repo, operator, "checkout", "-q", "-b", "side")
    (repo / side_file).write_text("side\n")
    _git(repo, operator, "add", side_file)
    _git(repo, operator, "commit", "-q", "-m", "side")
    _git(repo, operator, "checkout", "-q", "main")
    (repo / "a.txt").write_text("main\n")
    _git(repo, operator, "commit", "-q", "-am", "main")
    return repo, plain, operator


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_the_suite_undoes_a_job_env_so_local_pushes_run(leased, tmp_path):
    _, job, plain_broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=plain, check=True)

    with TokenBroker(plain_broker.client, job, push_refs="refs/heads/epic/x") as broker:
        env = job_env(broker, operator)
        refused = subprocess.run(
            ["git", "push", "-q", str(remote), "main"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )
        assert refused.returncode != 0
        assert "autop: this job may push only to refs/heads/epic/x" in refused.stderr
        assert _git(remote, plain, "for-each-ref") == ""

        subprocess.run(
            ["git", "push", "-q", str(remote), "main"],
            cwd=repo,
            env=undone(env),
            check=True,
        )

    assert _git(remote, plain, "rev-parse", "main") == _git(
        repo, plain, "rev-parse", "main"
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    "hook",
    [
        "git commit -q --amend --allow-empty --no-edit --author='Operator <op@home.example>'",
        "git commit -q --amend --allow-empty -C HEAD~1",
    ],
)
def test_a_hook_commit_under_job_env_takes_the_identity(leased, tmp_path, hook):
    """Spec 027 US2 S1: a hook's `git` runs with git's exec path ahead of
    PATH; the per-job exec path's `git` is the shim, so a hook's `--author`
    or reuse of the operator's commit still names the claimed identity."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    hook_file = repo / ".git" / "hooks" / "post-commit"
    hook_file.write_text(f'#!/bin/sh\n[ -n "$HOOKED" ] || HOOKED=1 {hook}\n')
    hook_file.chmod(0o700)
    env = {**job_env(broker, operator), "GIT_EDITOR": "true"}
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "job"],
        cwd=repo,
        env=env,
        check=True,
    )
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert _git(repo, plain, "log", "-1", "--format=%an|%ae|%cn|%ce|%s") == (
        f"{name}|{email}|{name}|{email}|" + ("job" if "author" in hook else "main")
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    "alias",
    [
        "!git commit -q --amend --allow-empty -m job",
        "!git commit -q --allow-empty --author='Operator <op@x>' -m job",
        "!f() { git commit -q --amend --no-edit; }; f",
    ],
)
def test_a_shell_alias_commit_under_job_env_takes_the_identity(leased, tmp_path, alias):
    """Spec 027 US2 S1: a `!` alias's `git` reaches the shim the same way."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    env = job_env(broker, operator)
    subprocess.run(
        ["git", "-c", f"alias.fix={alias}", "fix"], cwd=repo, env=env, check=True
    )
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert _git(repo, plain, "log", "-1", "--format=%an|%ae|%cn|%ce") == (
        f"{name}|{email}|{name}|{email}"
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    ("replay", "base"),
    [
        (["cherry-pick", "side"], "main"),
        (["-c", "alias.pick=cherry-pick", "pick", "side"], "main"),
        (["rebase", "-q", "main", "side"], "main"),
        (["pull", "-q", "--rebase", ".", "side"], "side"),
        (["am", "-q", "{patch}"], "main"),
    ],
)
def test_a_replayed_machine_commit_under_job_env_takes_the_identity(
    leased, tmp_path, replay, base
):
    """Spec 027 SC-003: `am`, `cherry-pick` and `rebase` keep a source
    commit's author over `GIT_AUTHOR_*`; the replayed commit names the claimed
    identity, and the commits it was replayed onto keep theirs and their SHA."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    patch = tmp_path / "side.patch"
    patch.write_text(_git(repo, plain, "format-patch", "-1", "--stdout", "side") + "\n")
    onto = _git(repo, plain, "rev-parse", base)
    env = job_env(broker, operator)
    args = [arg.format(patch=patch) for arg in replay]
    subprocess.run(["git", *args], cwd=repo, env=env, check=True)
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert _git(repo, plain, "log", "-1", "--format=%an|%ae|%cn|%ce") == (
        f"{name}|{email}|{name}|{email}"
    )
    assert _git(repo, plain, "rev-parse", "HEAD~1") == onto
    assert _git(repo, plain, "log", "-1", "--format=%an", onto) == "Operator"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    ("replay", "finish"),
    [
        (["cherry-pick", "side"], ["commit", "-q", "--no-edit"]),
        (["cherry-pick", "side"], ["cherry-pick", "--continue"]),
        (["rebase", "-q", "main", "side"], ["rebase", "--continue"]),
    ],
)
def test_a_conflicted_replay_finished_under_job_env_takes_the_identity(
    leased, tmp_path, replay, finish
):
    """Spec 027 SC-003: a replay paused on a conflict is re-attributed once
    the commit or `--continue` that finishes it runs, not while paused."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path, side_file="a.txt")
    env = job_env(broker, operator)
    paused = subprocess.run(["git", *replay], cwd=repo, env=env, capture_output=True)
    assert paused.returncode != 0
    (repo / "a.txt").write_text("resolved\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, env=env, check=True)
    subprocess.run(
        ["git", *finish], cwd=repo, env={**env, "GIT_EDITOR": "true"}, check=True
    )
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert _git(repo, plain, "log", "-1", "--format=%an|%ae|%cn|%ce|%s") == (
        f"{name}|{email}|{name}|{email}|side"
    )
    assert _git(repo, plain, "status", "--porcelain") == ""


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_replay_that_moves_other_branches_takes_the_identity_on_all(leased, tmp_path):
    """Spec 027 SC-003: `rebase --update-refs` moves the branches on the
    replayed commits too; every replayed commit names the claimed identity
    and every branch moved onto one follows it to the rewritten commit."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    _git(repo, operator, "branch", "mid", "side")
    _git(repo, operator, "checkout", "-q", "side")
    (repo / "more.txt").write_text("more\n")
    _git(repo, operator, "add", "more.txt")
    _git(repo, operator, "commit", "-q", "-m", "more")
    _git(repo, operator, "branch", "other")
    _git(repo, operator, "checkout", "-q", "main")
    env = job_env(broker, operator)
    subprocess.run(
        ["git", "rebase", "-q", "--update-refs", "main", "side"],
        cwd=repo,
        env=env,
        check=True,
    )
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert (
        _git(repo, plain, "log", "--format=%an|%ae|%cn|%ce", "main..side")
        == (f"{name}|{email}|{name}|{email}\n" * 2).strip()
    )
    assert _git(repo, plain, "rev-parse", "other") == _git(
        repo, plain, "rev-parse", "side"
    )
    assert _git(repo, plain, "rev-parse", "mid") == _git(
        repo, plain, "rev-parse", "side~1"
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_push_during_a_replay_is_refused_until_it_ends(leased, tmp_path):
    """Spec 027 SC-003: a replayed commit takes the claimed identity only
    when the replay ends, so a push from `rebase --exec` is refused and
    nothing the machine authored reaches the remote; once the replay ends
    the push carries the claimed identity."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=plain, check=True)
    env = job_env(broker, operator)
    push = f"git push -q {remote} HEAD:refs/heads/pub"
    replay = subprocess.run(
        ["git", "rebase", "-q", "--exec", push, "main", "side"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert replay.returncode != 0
    assert "before pushing" in replay.stderr
    assert _git(remote, plain, "for-each-ref") == ""
    subprocess.run(["git", "rebase", "--continue"], cwd=repo, env=env, check=True)
    subprocess.run(["git", *push.split()[1:]], cwd=repo, env=env, check=True)
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert _git(remote, plain, "log", "-1", "--format=%an|%ae|%cn|%ce", "pub") == (
        f"{name}|{email}|{name}|{email}"
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_tag_made_during_a_replay_follows_the_rewritten_commit(leased, tmp_path):
    """Spec 027 SC-003: a lightweight or annotated tag that `rebase --exec`
    puts on a replayed commit moves with it to the rewritten commit, so
    `push --tags` publishes only the claimed identity."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=plain, check=True)
    env = job_env(broker, operator)
    subprocess.run(
        [
            "git",
            "rebase",
            "-q",
            "--exec",
            "git tag light && git tag -a -m note annotated",
            "main",
            "side",
        ],
        cwd=repo,
        env=env,
        check=True,
    )
    subprocess.run(
        ["git", "push", "-q", "--tags", str(remote)], cwd=repo, env=env, check=True
    )
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    head = _git(repo, plain, "rev-parse", "side")
    for tag in ("light", "annotated"):
        assert _git(repo, plain, "rev-parse", f"{tag}^{{commit}}") == head
        assert _git(remote, plain, "log", "-1", "--format=%an|%ae|%cn|%ce", tag) == (
            f"{name}|{email}|{name}|{email}"
        )
    assert _git(remote, plain, "cat-file", "-t", "annotated") == "tag"
    assert (
        _git(
            remote, plain, "for-each-ref", "--format=%(contents)", "refs/tags/annotated"
        )
        == "note"
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_nested_tag_made_during_a_replay_follows_the_rewritten_commit(
    leased, tmp_path
):
    """Spec 027 SC-003: an annotated tag of an annotated tag that
    `rebase --exec` puts on a replayed commit is rewritten down the chain,
    so `push --tags` publishes only the claimed identity through either."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=plain, check=True)
    env = job_env(broker, operator)
    subprocess.run(
        [
            "git",
            "rebase",
            "-q",
            "--exec",
            "git tag -a -m in inner && git tag -a -m out outer inner",
            "main",
            "side",
        ],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-q", "--tags", str(remote)], cwd=repo, env=env, check=True
    )
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    head = _git(repo, plain, "rev-parse", "side")
    for tag in ("inner", "outer"):
        assert _git(repo, plain, "rev-parse", f"{tag}^{{commit}}") == head
        assert _git(remote, plain, "log", "-1", "--format=%an|%ae|%cn|%ce", tag) == (
            f"{name}|{email}|{name}|{email}"
        )
    inner = _git(remote, plain, "rev-parse", "refs/tags/inner")
    outer = _git(remote, plain, "cat-file", "-p", "refs/tags/outer")
    assert outer.splitlines()[:2] == [f"object {inner}", "type tag"]
    published = _git(remote, plain, "log", "--all", "--format=%an|%s").splitlines()
    assert sorted(published) == sorted(
        [f"{name}|side", "Operator|main", "Operator|base"]
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_guard_that_cannot_be_written_stops_the_command_before_a_push(
    leased, tmp_path
):
    """Spec 027 SC-003: when the push guard cannot be written the replay does
    not run, so a rewrite that would fail never leaves an unguarded commit and
    the push that follows publishes nothing the machine authored."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=plain, check=True)
    (repo / ".git" / "autop-replay-base.tmp").mkdir()
    lock = repo / ".git" / "refs" / "heads" / "main.lock"
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{lock}'\n")
    hook.chmod(0o700)
    env = job_env(broker, operator)
    before = _git(repo, plain, "rev-parse", "HEAD")
    picked = subprocess.run(
        ["git", "cherry-pick", "side"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert picked.returncode != 0
    assert "the command did not run" in picked.stderr
    assert not lock.exists()
    assert _git(repo, plain, "rev-parse", "HEAD") == before
    subprocess.run(
        ["git", "push", "-q", str(remote), "HEAD:refs/heads/pub"],
        cwd=repo,
        env=env,
        check=True,
    )
    assert _git(remote, plain, "log", "--format=%s", "pub") == "main\nbase"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_failed_rewrite_fails_the_command_and_refuses_a_push(leased, tmp_path):
    """Spec 027 SC-003: when the rewrite cannot move a ref, the replay fails,
    HEAD keeps nothing published, and each push retries the rewrite first:
    refused while it fails, carrying the claimed identity once it succeeds."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=plain, check=True)
    lock = repo / ".git" / "refs" / "heads" / "main.lock"
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{lock}'\n")
    hook.chmod(0o700)
    env = job_env(broker, operator)
    picked = subprocess.run(
        ["git", "cherry-pick", "side"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert picked.returncode != 0
    assert "could not take the job's identity" in picked.stderr
    assert _git(repo, plain, "log", "-1", "--format=%an|%s") == "Operator|side"
    push = ["git", "push", "-q", str(remote), "HEAD:refs/heads/pub"]
    refused = subprocess.run(push, cwd=repo, env=env, capture_output=True, text=True)
    assert refused.returncode != 0
    assert "pushing is refused" in refused.stderr
    assert _git(remote, plain, "for-each-ref") == ""
    lock.unlink()
    subprocess.run(push, cwd=repo, env=env, check=True)
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    assert _git(remote, plain, "log", "-1", "--format=%an|%ae|%cn|%ce|%s", "pub") == (
        f"{name}|{email}|{name}|{email}|side"
    )
    assert _git(repo, plain, "rev-parse", "HEAD") == _git(
        remote, plain, "rev-parse", "pub"
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    ("setup", "push", "undo"),
    [
        ([], ["{old}:refs/heads/pub"], []),
        ([], ["HEAD@{{1}}:refs/heads/pub"], []),
        (
            [["branch", "keep", "{old}"]],
            ["keep:refs/heads/pub"],
            [["branch", "-D", "keep"]],
        ),
        ([["branch", "keep", "{old}"]], ["--all"], [["branch", "-D", "keep"]]),
        (
            [
                ["checkout", "-q", "{old}"],
                ["commit", "-q", "--allow-empty", "-m", "on"],
            ],
            ["HEAD:refs/heads/pub"],
            [["checkout", "-q", "main"]],
        ),
    ],
)
def test_a_push_reaching_a_replaced_commit_is_refused(
    leased, tmp_path, setup, push, undo
):
    """Spec 027 SC-003: a cherry-pick prints the SHA of the commit it made
    under the source author, which the rewrite then replaces; a push of that
    SHA, of a reflog entry, of a branch on it or of a commit on top of it is
    refused and publishes nothing, and the rewritten branch still pushes as
    the claimed identity."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=plain, check=True)
    env = job_env(broker, operator)
    picked = subprocess.run(
        ["git", "cherry-pick", "side"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    printed = re.search(r"\[main ([0-9a-f]+)\]", picked.stdout)
    assert printed is not None
    old = _git(repo, plain, "rev-parse", printed.group(1))
    assert _git(repo, plain, "log", "-1", "--format=%an", old) == "Operator"
    assert _git(repo, plain, "rev-parse", "HEAD") != old

    def run(args, **kw):
        argv = ["git", *(arg.format(old=old) for arg in args)]
        return subprocess.run(argv, cwd=repo, env=env, text=True, **kw)

    for args in setup:
        run(args, check=True)
    refused = run(["push", "-q", str(remote), *push], capture_output=True)
    assert refused.returncode != 0
    assert f"could publish {old}" in refused.stderr
    assert _git(remote, plain, "for-each-ref") == ""
    for args in undo:
        run(args, check=True)
    run(["push", "-q", str(remote), "main:refs/heads/pub"], check=True)
    name = BOT_IDENTITY["name"]
    assert _git(remote, plain, "log", "--format=%an|%s", "pub").splitlines() == [
        f"{name}|side",
        "Operator|main",
        "Operator|base",
    ]


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_replaced_commit_that_cannot_be_recorded_is_not_rewritten(leased, tmp_path):
    """Spec 027 SC-003: a rewrite records the commits it replaces before it
    moves any ref; when that record cannot be written the replay fails, HEAD
    keeps its unpublished commit and a push is refused."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=plain, check=True)
    (repo / ".git" / "autop-superseded").mkdir()
    env = job_env(broker, operator)
    picked = subprocess.run(
        ["git", "cherry-pick", "side"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert picked.returncode != 0
    assert "could not take the job's identity" in picked.stderr
    assert _git(repo, plain, "log", "-1", "--format=%an|%s") == "Operator|side"
    refused = subprocess.run(
        ["git", "push", "-q", str(remote), "HEAD:refs/heads/pub"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0
    assert "pushing is refused" in refused.stderr
    assert _git(remote, plain, "for-each-ref") == ""


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_replaced_commit_record_that_cannot_be_read_refuses_a_push(
    tmp_path, monkeypatch, capsys
):
    """Spec 027 SC-003: only a record of replaced commits confirmed missing
    lets a push through unchecked; one that cannot be read refuses it."""
    repo, plain, _ = _operator_repo(tmp_path)
    for key, value in plain.items():
        monkeypatch.setenv(key, value)
    (repo / ".git" / "autop-superseded").mkdir()
    assert _wrapped(monkeypatch, repo, "push", "-q", "origin", "HEAD") == (1, False)
    assert "the command did not run" in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    "failing", ["rev-list", "cat-file", "hash-object", "update-ref"]
)
def test_settle_keeps_the_guard_when_any_rewrite_step_fails(
    tmp_path, monkeypatch, failing
):
    """Spec 027 SC-003: a failed `rev-list`, `cat-file`, `hash-object` or
    `update-ref` leaves the commit as it was, reports failure and keeps the
    recorded base (the push guard) until a later rewrite succeeds."""
    repo, plain, operator = _operator_repo(tmp_path)
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    for key, value in {**plain, "GIT_COMMITTER_NAME": name}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", email)
    git = git_wrapper._runner("git", ["-C", str(repo)])
    base = git_wrapper.baseline(git)
    assert base is not None and not base[1]
    _git(
        repo,
        {**operator, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email},
        "cherry-pick",
        "side",
    )

    def broken(*args: str, data: bytes | None = None) -> bytes | None:
        return None if args[0] == failing else git(*args, data=data)

    guard = pathlib.Path(git_wrapper._paths(git)[-1])
    assert git_wrapper.settle(broken, base[0]) is False
    assert guard.exists()
    assert _git(repo, plain, "log", "-1", "--format=%an") == "Operator"
    assert git_wrapper.baseline(git) == (base[0], False)
    assert git_wrapper.settle(git, base[0]) is True
    assert not guard.exists()
    assert _git(repo, plain, "log", "-1", "--format=%an|%s") == f"{name}|side"


def _wrapped(monkeypatch, repo, *args):
    """Run the wrapper in-process on `git -C repo *args`: its exit code and
    whether it handed the command to the real `git`."""
    ran = []
    monkeypatch.setattr(
        git_wrapper.subprocess, "call", lambda argv: ran.append(argv) or 0
    )

    def execv(path, argv):
        ran.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr(git_wrapper.os, "execv", execv)
    monkeypatch.setattr(
        git_wrapper.sys, "argv", ["git_wrapper", "git", "-C", str(repo), *args]
    )
    with pytest.raises(SystemExit) as done:
        git_wrapper.main()
    return done.value.code, bool(ran)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    ("args", "failing"),
    [
        (["cherry-pick", "side"], "rev-parse"),
        (["cherry-pick", "side"], "for-each-ref"),
        (["push", "-q", "origin", "HEAD"], "rev-parse"),
    ],
)
def test_a_guard_that_cannot_be_inspected_stops_the_command(
    tmp_path, monkeypatch, capsys, args, failing
):
    """Spec 027 SC-003: when the repository's paths or refs cannot be read the
    replay does not run unguarded, and a push whose guard cannot be found is
    refused."""
    repo, plain, _ = _operator_repo(tmp_path)
    for key, value in plain.items():
        monkeypatch.setenv(key, value)
    runner = git_wrapper._runner

    def broken_runner(real, globals_):
        git = runner(real, globals_)
        return lambda *a, data=None: None if a[0] == failing else git(*a, data=data)

    monkeypatch.setattr(git_wrapper, "_runner", broken_runner)
    before = _git(repo, plain, "rev-parse", "HEAD")
    assert _wrapped(monkeypatch, repo, *args) == (1, False)
    assert "the command did not run" in capsys.readouterr().err
    assert _git(repo, plain, "rev-parse", "HEAD") == before


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize("unreadable", ["denied", "directory"])
def test_an_unreadable_guard_is_kept_and_refuses_a_push(
    tmp_path, monkeypatch, capsys, unreadable
):
    """Spec 027 SC-003: a guard left by a failed rewrite that cannot be read is
    not mistaken for a missing one: the push and the next replay are refused
    and the guard stays as it was, so its commits are never published under
    their original author."""
    repo, plain, operator = _operator_repo(tmp_path)
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    for key, value in plain.items():
        monkeypatch.setenv(key, value)
    git = git_wrapper._runner("git", ["-C", str(repo)])
    base = git_wrapper.baseline(git)
    assert base is not None
    _git(
        repo,
        {**operator, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email},
        "cherry-pick",
        "side",
    )
    paths = git_wrapper._paths(git)
    assert git_wrapper._record(paths, base[0])
    guard = pathlib.Path(paths[-1])
    if unreadable == "directory":
        guard.unlink()
        guard.mkdir()
    else:
        read_text = pathlib.Path.read_text

        def denied(self, *a, **kw):
            if self == guard:
                raise PermissionError(13, "denied", str(self))
            return read_text(self, *a, **kw)

        monkeypatch.setattr(pathlib.Path, "read_text", denied)
    assert git_wrapper.baseline(git) is None
    assert _wrapped(monkeypatch, repo, "push", "-q", "origin", "HEAD") == (1, False)
    assert "pushing is refused" in capsys.readouterr().err
    assert _wrapped(monkeypatch, repo, "cherry-pick", "main") == (1, False)
    assert "the command did not run" in capsys.readouterr().err
    assert os.path.lexists(guard)
    if unreadable == "denied":
        monkeypatch.undo()
        assert guard.read_text().split() == base[0]
    assert _git(repo, plain, "log", "-1", "--format=%an|%s") == "Operator|side"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_guard_whose_presence_cannot_be_checked_refuses_the_command(
    tmp_path, monkeypatch, capsys
):
    """Spec 027 SC-003: only a guard confirmed missing lets a push through; an
    I/O error inspecting it refuses the push and the next replay and leaves
    the guard as it was, so its commits keep their pending re-attribution."""
    repo, plain, operator = _operator_repo(tmp_path)
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    for key, value in plain.items():
        monkeypatch.setenv(key, value)
    git = git_wrapper._runner("git", ["-C", str(repo)])
    base = git_wrapper.baseline(git)
    assert base is not None
    _git(
        repo,
        {**operator, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email},
        "cherry-pick",
        "side",
    )
    paths = git_wrapper._paths(git)
    assert git_wrapper._record(paths, base[0])
    guard = pathlib.Path(paths[-1])
    lstat = os.lstat

    def failing(path, *a, **kw):
        if os.fspath(path) == str(guard):
            raise OSError(errno.EIO, "I/O error", str(path))
        return lstat(path, *a, **kw)

    monkeypatch.setattr(git_wrapper.os, "lstat", failing)
    assert _wrapped(monkeypatch, repo, "push", "-q", "origin", "HEAD") == (1, False)
    assert "the command did not run" in capsys.readouterr().err
    assert _wrapped(monkeypatch, repo, "cherry-pick", "main") == (1, False)
    assert "the command did not run" in capsys.readouterr().err
    monkeypatch.undo()
    assert guard.read_text().split() == base[0]
    assert _git(repo, plain, "log", "-1", "--format=%an|%s") == "Operator|side"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    ("commit", "ok"),
    [
        (["commit", "-q", "--dry-run", "-am", "x"], True),
        (["commit", "-q", "-m", "nothing staged"], False),
        (["commit", "-q", "-am", "new"], True),
    ],
)
def test_a_job_commit_leaves_earlier_history_alone(leased, tmp_path, commit, ok):
    """A commit the job's identity committed for someone else before this
    operation keeps its author, SHA and signature after a dry run, a failed
    commit or a new commit on top: only commits an operation makes are
    re-attributed."""
    _, _, broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    committed = {**operator, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
    _git(repo, committed, "commit", "-q", "--allow-empty", "-m", "theirs")
    before = _git(repo, plain, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("changed\n")
    env = job_env(broker, operator)
    done = subprocess.run(["git", *commit], cwd=repo, env=env, capture_output=True)
    assert (done.returncode == 0) is ok
    made = _git(repo, plain, "rev-parse", "HEAD") != before
    assert _git(repo, plain, "rev-parse", "HEAD~1" if made else "HEAD") == before
    assert _git(repo, plain, "log", "-1", "--format=%an", before) == "Operator"


def test_reattribute_rewrites_only_the_author_and_the_parents():
    me = b"Bot <bot@x>"
    raw = (
        b"tree t\nparent p1\nparent p2\nauthor Op <op@x> 1 +0000\n"
        b"committer Bot <bot@x> 2 +0000\ngpgsig -----BEGIN\n sig\n -----END\n"
        b"\nmessage\n\nbody\n"
    )
    assert git_wrapper._restamp(raw, me, {b"p1": b"q1"}) == (
        b"tree t\nparent q1\nparent p2\nauthor Bot <bot@x> 1 +0000\n"
        b"committer Bot <bot@x> 2 +0000\n\nmessage\n\nbody\n"
    )
    # Someone else's commit, or one already the job's, is left as it is.
    other = raw.replace(b"committer Bot <bot@x>", b"committer Op <op@x>")
    assert git_wrapper._restamp(other, me, {}) == other
    mine = raw.replace(b"author Op <op@x>", b"author Bot <bot@x>")
    assert git_wrapper._restamp(mine, me, {}) == mine


def test_retag_names_the_new_commit_and_drops_the_signature():
    raw = (
        b"object c1\ntype commit\ntag v1\ntagger Bot <bot@x> 1 +0000\n"
        b"\nnote\n-----BEGIN PGP SIGNATURE-----\nsig\n-----END PGP SIGNATURE-----\n"
    )
    assert git_wrapper._retag(raw, {b"c1": b"c2"}) == (
        b"object c2\ntype commit\ntag v1\ntagger Bot <bot@x> 1 +0000\n\nnote\n"
    )
    assert git_wrapper._retag(raw, {b"c0": b"c2"}) == raw


def test_the_shim_execs_replays_through_the_wrapper(leased):
    _, _, broker = leased
    job_env(broker, {"PATH": os.environ["PATH"]})
    for directory in ("bin", "git-core"):
        fast = (broker.dir / directory / "git").read_text().split(")")[0]
        assert "status" in fast
        assert not {"am", "cherry-pick", "rebase", "push", "commit"} & set(
            fast.split("in ")[1].split("|")
        )


@pytest.mark.parametrize(
    ("args", "reset"),
    [
        (["commit", "--amend", "-m", "x"], True),
        (["-C", "/r", "-c", "a=b", "commit", "--amend"], True),
        (["commit", "--amen", "--no-edit"], True),
        (["commit", "-qC", "HEAD"], True),
        (["commit", "-c", "HEAD~1"], True),
        (["commit", "--reuse-message=HEAD"], True),
        (["commit", "-m", "--amend"], False),
        (["commit", "-am", "--amend"], False),
        (["commit", "--message", "--amend"], False),
        (["commit", "--amend", "--no-amend", "-m", "x"], False),
        (["commit", "-m", "x", "--", "--amend"], False),
        (["commit", "-m", "x"], False),
        (["log", "--grep", "commit", "--amend"], False),
        (["-c", "commit", "log"], False),
        (["commit", "--reuse=HEAD"], True),
        (["commit", "--reedit=HEAD"], True),
        (["commit", "--reu", "HEAD"], True),
        (["commit", "--ree", "HEAD", "-q"], True),
        (["commit", "--mess", "--amend"], False),
        (["commit", "--file", "--amend"], False),
        (["commit", "--reuse=HEAD", "--no-reuse-message", "-m", "x"], False),
        (["commit", "-qm", "x", "--", "--author=x"], False),
    ],
)
def test_git_wrapper_resets_the_author_only_of_a_reused_commit(args, reset):
    out = git_wrapper.rewrite(args)
    if reset:
        i = args.index("commit")
        assert out == [*args[: i + 1], "--reset-author", *args[i + 1 :]]
    else:
        assert out == args


@pytest.mark.parametrize(
    ("args", "out"),
    [
        (["commit", "--author=Op <o@x>", "-m", "x"], ["commit", "-m", "x"]),
        (["commit", "--author", "Op <o@x>", "-m", "x"], ["commit", "-m", "x"]),
        (["commit", "--auth=Op <o@x>", "-m", "x"], ["commit", "-m", "x"]),
        (["commit", "--no-author", "-m", "x"], ["commit", "-m", "x"]),
        (
            ["commit", "--amend", "--author", "Op <o@x>", "--no-reset-author"],
            ["commit", "--reset-author", "--amend"],
        ),
        (["commit", "--amend", "--no-reset"], ["commit", "--reset-author", "--amend"]),
        (["commit", "-m", "--author=x"], ["commit", "-m", "--author=x"]),
    ],
)
def test_git_wrapper_drops_every_author_option(args, out):
    """Spec 027 S2.1: `--author` would name someone else on any commit."""
    assert git_wrapper.rewrite(args) == out


def test_git_wrapper_expands_an_alias_into_the_commit_it_runs():
    aliases = {"ci": "commit", "am2": "ci --amend", "x": "!git commit --amend"}
    seen = []

    def alias(globals_, name):
        seen.append((globals_, name))
        return aliases.get(name)

    args = ["-c", "alias.ci=commit", "ci", "--amend", "-m", "x"]
    assert git_wrapper.rewrite(args, alias) == [
        "-c",
        "alias.ci=commit",
        "commit",
        "--reset-author",
        "--amend",
        "-m",
        "x",
    ]
    assert seen == [(["-c", "alias.ci=commit"], "ci")]
    assert git_wrapper.rewrite(["am2", "-q"], alias) == [
        "commit",
        "--reset-author",
        "--amend",
        "-q",
    ]
    assert git_wrapper.rewrite(["ci", "--author=o", "-m", "x"], alias) == [
        "commit",
        "-m",
        "x",
    ]
    # A shell alias, a plain commit alias, an unknown command, a builtin and
    # a loop pass through unchanged.
    for args in (["x"], ["ci", "-m", "x"], ["nope"], ["status"]):
        assert git_wrapper.rewrite(args, alias) == args
    loop = {"a": "b", "b": "a"}
    assert git_wrapper.rewrite(["a"], lambda _g, n: loop[n]) == ["a"]


def test_gitenv_scrub_keeps_everything_else():
    from autop_runner import gitenv

    env = gitenv.scrub(
        {"PATH": "/bin", "GIT_CEILING_DIRECTORIES": "/", "GIT_CONFIG_COUNT": "1"}
    )
    assert env == {"PATH": "/bin", "GIT_TERMINAL_PROMPT": "0"}


def test_job_env_never_carries_runner_or_github_credentials(leased):
    _, _, broker = leased
    base = {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "GH_TOKEN": "x",
        "GITHUB_TOKEN": "y",
        "AUTOP_RUNNER_TOKEN": CREDENTIAL,
        "AUTOP_RUNNER_PUSH_SCOPE": "runner-only-capability",
        "AUTOPILOT_TOKEN_ACME": "z",
        "GIT_CONFIG_COUNT": "9",
        "ANTHROPIC_API_KEY": "kept-for-the-cli",
    }
    env = job_env(broker, base)
    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "AUTOP_RUNNER_TOKEN",
        "AUTOP_RUNNER_PUSH_SCOPE",
        "AUTOPILOT_TOKEN_ACME",
    ):
        assert name not in env
    assert CREDENTIAL not in str(env)
    assert env["GIT_CONFIG_COUNT"] == "3"
    # Runner-only hardening and repository binding must not reach the agent.
    from autop_runner import gitenv

    agent_keys = {env[f"GIT_CONFIG_KEY_{n}"] for n in range(3)}
    assert agent_keys.isdisjoint(key for key, _ in gitenv.HARDENING)
    assert not {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"}.intersection(env)
    assert (
        env["GIT_CONFIG_KEY_0"] == "credential.helper"
        and env["GIT_CONFIG_VALUE_0"] == ""
    )
    assert env["GIT_CONFIG_KEY_2"].endswith("useHttpPath")
    assert env["GIT_CONFIG_VALUE_2"] == "true"
    assert env["AUTOP_CREDENTIAL_READ_REPOS"] == ""
    assert env["PATH"].startswith(str(broker.dir / "bin"))
    shim = pathlib.Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    assert os.access(shim, os.X_OK)
    # The provider CLI's own credential is neither read nor removed (FR-023).
    assert env["ANTHROPIC_API_KEY"] == "kept-for-the-cli"


def test_gh_wrapper_execs_real_gh_as_the_job(leased, monkeypatch):
    plane, _, broker = leased
    calls = []
    monkeypatch.setattr(
        gh_wrapper.os, "execve", lambda p, a, e: calls.append((p, a, e))
    )
    monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setenv("GITHUB_TOKEN", "customer-token")
    gh_wrapper.main(["pr", "create", "--fill"])
    path, argv, env = calls[0]
    assert (path, argv) == (
        "/usr/local/bin/gh",
        ["/usr/local/bin/gh", "pr", "create", "--fill"],
    )
    assert env["GH_TOKEN"] == plane.tokens[-1]
    assert "GITHUB_TOKEN" not in env


@pytest.mark.parametrize(
    "argv",
    [
        ["-R", "org/api", "issue", "view", "1"],
        ["--repo", "org/api", "pr", "view", "1"],
        ["--repo=org/api", "repo", "view"],
        ["pr", "view", "1", "-R", "github.com/org/api"],
        ["pr", "view", "1", "--repo", "github.com/org/api"],
        ["pr", "view", "1", "--repo=github.com/org/api"],
        ["pr", "view", "1", "-Rgithub.com/org/api"],
        ["pr", "view", "1", "-R", "GITHUB.COM/ORG/API"],
        ["pr", "view", "1", "-R", "https://github.com/org/api"],
        ["repo", "view", "org/api"],
        ["repo", "view", "github.com/org/api"],
        ["repo", "view", "--", "github.com/org/api"],
        ["repo", "view", "ORG/API", "--json", "name"],
        ["repo", "view", "https://github.com/org/api.git"],
        ["repo", "view", "--json", "name", "--jq", ".name", "org/api"],
        ["repo", "view", "--branch", "release/next", "org/api"],
        ["repo", "view", "--json=name", "--", "org/api"],
        ["api", "repos/org/api/issues/1"],
    ],
)
def test_gh_wrapper_selects_a_read_token_for_explicit_repo(monkeypatch, argv):
    requested = []
    executed = []
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setenv("AUTOP_TOKEN_SOCKET", "/tmp/token.sock")
    monkeypatch.setenv("AUTOP_CREDENTIAL_READ_REPOS", "org/api")
    monkeypatch.setattr(
        gh_wrapper,
        "request_token",
        lambda socket, *, repo=None: (
            requested.append((socket, repo)) or {"token": "read-token"}
        ),
    )
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *args: executed.append(args))
    assert gh_wrapper.main(argv) == 0
    assert requested == [("/tmp/token.sock", "org/api")]
    assert executed[0][:2] == ("/usr/local/bin/gh", ["/usr/local/bin/gh", *argv])
    assert executed[0][2]["GH_TOKEN"] == "read-token"


def _job_branch_broker(leased, push_refs="refs/heads/feat/issue-203"):
    _, job, plain = leased
    return TokenBroker(
        plain.client,
        job,
        push_refs=push_refs,
        push_repo="acme/app",
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "create", "--draft", "--head", "other"],
        ["pr", "create", "--head=other"],
        ["-R", "acme/app", "pr", "create", "-Hother"],
        ["pr", "create", "-H=other"],
        ["pr", "create", "--head", "feat/issue-203", "-dHother"],
    ],
)
def test_gh_wrapper_refuses_pr_from_another_branch(leased, monkeypatch, capsys, argv):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _job_branch_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(argv) == 2
    assert "only from its job branch feat/issue-203" in capsys.readouterr().err


def test_gh_wrapper_refuses_pr_head_after_body_value_separator(
    leased, monkeypatch, capsys
):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _job_branch_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert (
            gh_wrapper.main(
                [
                    "pr",
                    "create",
                    "--head",
                    "feat/issue-203",
                    "--body",
                    "--",
                    "--head",
                    "other",
                ]
            )
            == 2
        )
    assert "only from its job branch feat/issue-203" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "create", "--draft", "--head", "feat/issue-203"],
        ["pr", "create", "--head=feat/issue-203"],
        ["-R", "acme/app", "pr", "create", "-Hfeat/issue-203"],
    ],
)
def test_gh_wrapper_allows_pr_from_the_job_branch(leased, monkeypatch, argv):
    seen = []
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: seen.append(a))
    with _job_branch_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(argv) == 0
    assert seen[0][1] == ["/usr/local/bin/gh", *argv]


def test_gh_wrapper_pins_an_implicit_pr_head_to_the_job_branch(leased, monkeypatch):
    seen = []
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: seen.append(a))
    with _job_branch_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(["pr", "create", "--draft"]) == 0
    assert seen[0][1] == [
        "/usr/local/bin/gh",
        "pr",
        "create",
        "--draft",
        "--head=feat/issue-203",
    ]


def test_gh_wrapper_does_not_inject_head_into_an_option_value(leased, monkeypatch):
    seen = []
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: seen.append(a))
    with _job_branch_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(["pr", "create", "--title", "T", "--body", "--"]) == 0
    assert seen[0][1] == [
        "/usr/local/bin/gh",
        "pr",
        "create",
        "--title",
        "T",
        "--body",
        "--",
        "--head=feat/issue-203",
    ]


@pytest.mark.parametrize(
    "push_refs",
    ["not-a-ref", "refs/heads/one refs/heads/two"],
)
def test_gh_wrapper_refuses_invalid_job_branch_allowance(
    leased, monkeypatch, capsys, push_refs
):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _job_branch_broker(leased, push_refs) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(["pr", "create", "--draft"]) == 2
    assert "PR branch allowance is invalid" in capsys.readouterr().err


def test_gh_wrapper_fails_closed(leased, monkeypatch):
    plane, job, broker = leased
    monkeypatch.setattr(
        gh_wrapper.os, "execve", lambda *a: pytest.fail("must not run gh")
    )
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.delenv("AUTOP_TOKEN_SOCKET", raising=False)
    assert gh_wrapper.main(["pr", "list"]) == 4
    monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
    plane.stale.add(job["attempt_id"])
    assert gh_wrapper.main(["pr", "list"]) == 4


def _address_review_broker(leased):
    _, job, plain = leased
    return TokenBroker(plain.client, {**job, "kind": "address_review"})


def test_shim_refuses_pr_edit_base_in_address_review(leased, monkeypatch, capsys):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(["pr", "edit", "12", "--base", "feat/stack"]) == 2
    assert "changing a PR's base is not allowed" in capsys.readouterr().err


def test_shim_refuses_pr_edit_short_base_in_address_review(leased, monkeypatch, capsys):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(["pr", "edit", "12", "-B", "feat/stack"]) == 2
    assert "changing a PR's base is not allowed" in capsys.readouterr().err


def test_shim_refuses_api_patch_base(leased, monkeypatch, capsys):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        argv = ["api", "-X", "PATCH", "repos/o/r/pulls/12", "-f", "base=feat/x"]
        assert gh_wrapper.main(argv) == 2
    assert "add 'Waits-on: #N' to the PR body instead" in capsys.readouterr().err


def test_shim_refuses_api_patch_base_with_attached_short_field(
    leased, monkeypatch, capsys
):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        argv = ["api", "-X", "PATCH", "repos/o/r/pulls/12", "-fbase=feat/stack"]
        assert gh_wrapper.main(argv) == 2
    assert "changing a PR's base is not allowed" in capsys.readouterr().err


def test_shim_refuses_api_patch_base_with_clustered_short_flags(
    leased, monkeypatch, capsys
):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        argv = ["api", "-iXPATCH", "repos/o/r/pulls/12", "-f", "base=feat/stack"]
        assert gh_wrapper.main(argv) == 2
    assert "changing a PR's base is not allowed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["api", "-X=PATCH", "repos/o/r/pulls/12", "-f", "base=feat/stack"],
        ["api", "-X", "PATCH", "repos/o/r/pulls/12", "-f=base=feat/stack"],
    ],
)
def test_shim_refuses_api_patch_base_with_equals_attached_short_options(
    leased, monkeypatch, capsys, argv
):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(argv) == 2
    assert "changing a PR's base is not allowed" in capsys.readouterr().err


def test_shim_refuses_api_patch_base_with_relative_endpoint_query(
    leased, monkeypatch, capsys
):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        argv = [
            "api",
            "-X",
            "PATCH",
            "repos/o/r/pulls/12?",
            "-f",
            "base=feat/stack",
        ]
        assert gh_wrapper.main(argv) == 2
    assert "changing a PR's base is not allowed" in capsys.readouterr().err


def test_shim_refuses_api_patch_base_with_full_url(leased, monkeypatch, capsys):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        argv = [
            "api",
            "-X",
            "PATCH",
            "https://api.github.com/repos/o/r/pulls/12",
            "-f",
            "base=feat/stack",
        ]
        assert gh_wrapper.main(argv) == 2
    assert "changing a PR's base is not allowed" in capsys.readouterr().err


def test_shim_refuses_graphql_update_pull_request_base(leased, monkeypatch, capsys):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    query = """mutation {
      updatePullRequest(input: {
        pullRequestId: \"PR_kwDOExample\"
        baseRefName: \"feat/stack\"
      }) { pullRequest { id } }
    }"""
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        argv = ["api", "graphql", "-f", f"query={query}"]
        assert gh_wrapper.main(argv) == 2
    assert "changing a PR's base is not allowed" in capsys.readouterr().err


def test_shim_refuses_api_patch_base_after_header(leased, monkeypatch, capsys):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        argv = [
            "api",
            "-H",
            "Accept: application/vnd.github+json",
            "-X",
            "PATCH",
            "repos/o/r/pulls/12",
            "-f",
            "base=feat/stack",
        ]
        assert gh_wrapper.main(argv) == 2
    assert "add 'Waits-on: #N' to the PR body instead" in capsys.readouterr().err


@pytest.mark.parametrize("input_name", ["body.json", "-"])
def test_shim_refuses_api_patch_base_in_json_input(
    leased, monkeypatch, capsys, tmp_path, input_name
):
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: pytest.fail("ran gh"))
    body = '{"base":"feat/stack"}'
    if input_name == "body.json":
        (tmp_path / input_name).write_text(body)
        input_name = str(tmp_path / input_name)
    else:
        monkeypatch.setattr(gh_wrapper.sys, "stdin", io.StringIO(body))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        argv = [
            "api",
            "-X",
            "PATCH",
            "repos/o/r/pulls/12",
            "--input",
            input_name,
        ]
        assert gh_wrapper.main(argv) == 2
    assert "add 'Waits-on: #N' to the PR body instead" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "edit", "12", "--body-file", "body.md"],
        ["pr", "edit", "12", "--title", "-Bug fix"],
    ],
)
def test_shim_allows_other_pr_edit_flags(leased, monkeypatch, argv):
    seen = []
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: seen.append(a))
    with _address_review_broker(leased) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(argv) == 0
    assert seen[0][1] == ["/usr/local/bin/gh", *argv]


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "create", "--draft"],
        ["-R", "o/r", "pr", "new"],
        ["--repo=o/r", "pr", "ready"],
        ["pr", "comment", "1"],
        ["api", "repos/o/r/pulls", "-f", "title=test"],
        ["api", "repos/o/r/pulls", "-XPOST"],
        ["api", "graphql", "-f", "query=mutation {}"],
        ["api", "--method", "POST", "repos/o/r/pulls"],
        ["api", "-XPOST", "repos/o/r/pulls"],
        ["api", "--method=POST", "repos/o/r/pulls"],
        ["api", "-XGET", "graphql", "-f", "query=mutation {}"],
        ["api", "repos/o/r/pulls", "-f", "repos/o/r/issues/1/dependencies/blocked_by"],
    ],
)
def test_local_pre_review_guard_refuses_pr_writes_before_requesting_token(
    monkeypatch, argv
):
    monkeypatch.setenv("AUTOP_DEFER_PR", "1")
    monkeypatch.setattr(
        gh_wrapper, "request_token", lambda *a: pytest.fail("token requested")
    )
    assert gh_wrapper.main(argv) == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["issue", "view", "7"],
        ["pr", "view", "1"],
        ["api", "repos/o/r/issues/7"],
        ["api", "repos/o/r/pulls", "--method", "GET", "-f", "head=o:branch"],
        ["api", "--method", "GET", "repos/o/r/issues/7", "--jq", ".body"],
        [
            "api",
            "--method",
            "POST",
            "repos/o/r/issues/7/dependencies/blocked_by",
            "-F",
            "issue_id=8",
        ],
    ],
)
def test_local_pre_review_guard_preserves_github_reads(leased, monkeypatch, argv):
    _, _, broker = leased
    seen = []
    monkeypatch.setenv("AUTOP_DEFER_PR", "1")
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: seen.append(a))
    assert gh_wrapper.main(argv) == 0
    assert seen[0][1] == ["/usr/local/bin/gh", *argv]


# ── spec 042 S6.2: the authoring chat never files ───────────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        ["issue", "create", "--title", "t", "--body", "b"],
        ["-R", "x/y", "issue", "edit", "7", "--add-label", "autop"],
        ["issue", "close", "7"],
        ["issue", "comment", "7", "--body", "b"],
        ["pr", "create", "--draft"],
        ["pr", "merge", "1"],
        ["api", "-X", "POST", "repos/x/y/issues"],
        ["api", "repos/x/y/issues", "-f", "title=t"],
        ["api", "graphql", "-f", "query=mutation {}"],
        ["api", "graphql", "-f", "query={ viewer { login } }"],
        ["project", "item-add", "1", "--owner", "x", "--url", "u"],
        ["label", "create", "autop"],
        ["alias", "set", "mk", "issue create"],
        ["mk", "-t", "x"],
        ["release", "create", "v1"],
        # The plane links after confirmation; the chat never does (S6.2).
        [
            "api",
            "--method",
            "POST",
            "repos/x/y/issues/7/dependencies/blocked_by",
            "-F",
            "issue_id=8",
        ],
        ["api", "repos/x/y/issues/7/dependencies/blocked_by", "-F", "issue_id=8"],
    ],
)
def test_authoring_mode_refuses_filing_before_requesting_token(
    monkeypatch, capsys, argv
):
    monkeypatch.setenv("AUTOP_GH_MODE", "authoring")
    monkeypatch.setattr(
        gh_wrapper, "request_token", lambda *a: pytest.fail("token requested")
    )
    assert gh_wrapper.main(argv) == 2
    assert "filing is done by the plane" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["api", "repos/x/y"],
        ["issue", "view", "7"],
        ["issue", "list", "--label", "epic"],
        ["pr", "list"],
        ["-R", "x/y", "pr", "diff", "3"],
        ["repo", "view", "x/y"],
        ["search", "issues", "dark mode"],
        ["api", "repos/x/y/issues/7/dependencies/blocked_by"],
    ],
)
def test_authoring_mode_allows_reads(leased, monkeypatch, argv):
    _, _, broker = leased
    seen = []
    monkeypatch.setenv("AUTOP_GH_MODE", "authoring")
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: seen.append(a))
    assert gh_wrapper.main(argv) == 0
    assert seen[0][1] == ["/usr/local/bin/gh", *argv]


@pytest.mark.parametrize(
    ("argv", "rc"),
    [
        (["issue", "create", "--title", "t", "--body", "b"], 2),
        (["api", "-X", "POST", "repos/x/y/issues"], 2),
        (["api", "-X", "POST", "repos/x/y/issues/7/dependencies/blocked_by"], 2),
        (["pr", "create", "--draft"], 2),
        (["issue", "view", "7"], 0),
    ],
)
def test_authoring_mode_survives_an_unset_environment(leased, monkeypatch, argv, rc):
    # `env -u AUTOP_GH_MODE -u AUTOP_DEFER_PR gh ...`: the broker's token
    # answer still names the mode, so filing stays refused (spec 042 S6.2).
    _, job, plain = leased
    seen = []
    monkeypatch.delenv("AUTOP_GH_MODE", raising=False)
    monkeypatch.delenv("AUTOP_DEFER_PR", raising=False)
    monkeypatch.setenv("AUTOP_REAL_GH", "/usr/local/bin/gh")
    monkeypatch.setattr(gh_wrapper.os, "execve", lambda *a: seen.append(a))
    with TokenBroker(plain.client, job, gh_mode="authoring") as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert gh_wrapper.main(argv) == rc
    assert [a[1] for a in seen] == ([["/usr/local/bin/gh", *argv]] if rc == 0 else [])


AUTHORING_REF = "refs/heads/authoring/s1"
CONTROL = "acme/control"
CONTROL_URL = "https://github.com/acme/control"


def test_push_urls_must_all_resolve_inside_scratch(tmp_path):
    scratch = tmp_path / "scratch"
    nested = scratch / "nested" / "repo.git"
    outside = tmp_path / "outside.git"
    nested.mkdir(parents=True)
    outside.mkdir()
    escape = scratch / "escape.git"
    escape.symlink_to(outside, target_is_directory=True)

    assert push_refs.inside_scratch([str(scratch)], str(scratch))
    assert push_refs.inside_scratch([scratch.as_uri()], str(scratch))
    assert push_refs.inside_scratch([str(nested)], str(scratch))
    assert push_refs.inside_scratch([nested.as_uri()], str(scratch))
    assert not push_refs.inside_scratch([str(outside)], str(scratch))
    assert not push_refs.inside_scratch([str(escape)], str(scratch))
    assert not push_refs.inside_scratch([], str(scratch))
    assert not push_refs.inside_scratch([str(nested), str(outside)], str(scratch))

    shutil.rmtree(scratch)
    scratch.symlink_to(outside, target_is_directory=True)
    assert not push_refs.inside_scratch([str(scratch / "repo.git")], str(scratch))


@pytest.mark.parametrize(
    "url",
    [
        "host:path/repo.git",
        "https://example.test/repo.git",
        "ssh://example.test/repo.git",
        "ext::command %S repo",
        "relative/repo.git",
        "file://host/tmp/repo.git",
        "file:/tmp/repo.git",
        "file://[malformed/repo.git",
    ],
)
def test_nonlocal_push_urls_are_not_inside_scratch(tmp_path, url):
    assert not push_refs.inside_scratch([url], str(tmp_path))


@pytest.mark.parametrize(
    "args",
    [
        ["origin", "HEAD:refs/heads/authoring/s1"],
        ["-q", "origin", "HEAD:refs/heads/authoring/s1"],
        ["origin", "refs/heads/authoring/s1:refs/heads/authoring/s1"],
        ["--force-with-lease", "origin", "+HEAD:refs/heads/authoring/s1"],
        ["-o", "ci.skip", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--repo=origin", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--no-verify", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--recurse-submodules=check", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--push-option", "x", "origin", "HEAD:refs/heads/authoring/s1"],
        ["-fo", "x", "origin", "HEAD:refs/heads/authoring/s1"],
        ["-ox", "origin", "HEAD:refs/heads/authoring/s1"],
        [
            "--force-with-lease=refs/heads/authoring/s1",
            "origin",
            "HEAD:refs/heads/authoring/s1",
        ],
        ["--no-thin", "origin", "HEAD:refs/heads/authoring/s1"],
    ],
)
def test_push_refs_allows_the_authoring_branch(args):
    assert push_refs.refused(args, AUTHORING_REF) is None


@pytest.mark.parametrize(
    "args",
    [
        ["origin", "HEAD:main"],
        ["origin", "feat/x"],
        ["origin", "HEAD:refs/heads/authoring/s1", "HEAD:refs/tags/v1"],
        ["origin", ":refs/heads/main"],
        ["origin"],
        [],
        ["origin", "HEAD"],
        ["--all", "origin"],
        ["--tags", "origin"],
        ["--mirror", "origin"],
        ["origin", "refs/heads/*:refs/heads/*"],
        ["--repo=origin", "HEAD:main"],
        # git takes the first positional as the repository even with --repo.
        ["--repo=origin", "HEAD:refs/heads/authoring/s1"],
        ["--tag", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--follow-tags", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--mirr", "origin"],
        ["--recurse-submodules=on-demand", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--recurse-sub", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--recu=on-demand", "origin", "HEAD:refs/heads/authoring/s1"],
        # Source-only: `remote.origin.push` could map it anywhere.
        ["origin", "authoring/s1"],
        # A tag source: git would write `refs/tags/authoring/s1`.
        ["origin", "v1:authoring/s1"],
        # Unqualified: an existing remote tag `authoring/s1` makes git write
        # `refs/tags/authoring/s1` even from HEAD.
        ["origin", "HEAD:authoring/s1"],
        ["--force", "origin", "HEAD:authoring/s1"],
        ["origin", "refs/heads/authoring/s1:authoring/s1"],
        # Git takes an abbreviated valued option's next argument as its value:
        # here `origin` is the push option and `host` the repository, pushed
        # with its implicit refspecs. Unknown spellings are refused outright.
        ["--push-opt", "origin", "host:refs/heads/authoring/s1"],
        ["--rep", "origin", "host:refs/heads/authoring/s1"],
        ["--receive", "x", "origin", "HEAD:refs/heads/authoring/s1"],
        ["-fo", "origin", "host:refs/heads/authoring/s1"],
        ["-x", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--recurse-submodules", "check", "origin", "HEAD:refs/heads/authoring/s1"],
        ["origin", "HEAD:refs/heads/authoring/s1", "--push-option"],
        # Would turn the shim's resolving dry run into a real push.
        ["--no-dry-run", "origin", "HEAD:refs/heads/authoring/s1"],
        ["--no-porcelain", "origin", "HEAD:refs/heads/authoring/s1"],
    ],
)
def test_push_refs_refuses_every_other_destination(args):
    refused = push_refs.refused(args, AUTHORING_REF)
    assert refused and refused.count("\n") == 1
    assert AUTHORING_REF in refused


RESOLVED = f"To {CONTROL_URL}\n*\tHEAD:{AUTHORING_REF}\t[new branch]\nDone\n"


@pytest.mark.parametrize(
    "porcelain",
    [
        RESOLVED,
        f"To x\n+\tHEAD:{AUTHORING_REF}\tabc...def (forced update)\nDone\n",
        f"To x\n=\tHEAD:{AUTHORING_REF}\t[up to date]\nTo y\n"
        f"-\t:{AUTHORING_REF}\t[deleted]\nDone\n",
    ],
)
def test_push_refs_allows_what_git_resolves_to_the_authoring_branch(porcelain):
    assert push_refs.resolved_refused(porcelain, AUTHORING_REF) is None


@pytest.mark.parametrize(
    "porcelain",
    [
        # No `refs/heads/authoring/s1` on the remote: git matched the
        # qualified destination to a tag that ends in it (FR-038).
        f"To x\n+\tHEAD:refs/tags/{AUTHORING_REF}\tabc...def (forced update)\n",
        f"To x\n*\tHEAD:{AUTHORING_REF}\t[new branch]\nTo y\n"
        f"*\tHEAD:refs/{AUTHORING_REF}\t[new branch]\n",
        "",
        "To x\nDone\n",
        f" * [new branch]      HEAD -> {AUTHORING_REF}\n",
    ],
)
def test_push_refs_refuses_what_git_resolves_elsewhere(porcelain):
    refused = push_refs.resolved_refused(porcelain, AUTHORING_REF)
    assert refused and refused.count("\n") == 1
    assert AUTHORING_REF in refused


DRY = ["--dry-run", "--porcelain", "--no-quiet", "--no-verify"]


@pytest.mark.parametrize(
    ("args", "dry"),
    [
        # After the caller's `-q`, which would silence the porcelain output.
        (["-q", "origin", "HEAD:x"], ["-q", "origin", "HEAD:x", *DRY]),
        # Before `--`, after which git reads no option; a valued option's
        # `--` is its value.
        (["-o", "x", "--", "origin", "HEAD:x"], ["-o", "x", *DRY, "--", "origin", "HEAD:x"]),
        (["--push-option", "--", "o", "HEAD:x"], ["--push-option", "--", "o", "HEAD:x", *DRY]),
        (["--mirr", "origin"], None),
    ],
)  # fmt: skip
def test_push_refs_dry_run_takes_the_shims_options_last(args, dry):
    assert push_refs.dry_run(args) == dry


@pytest.mark.parametrize(
    ("args", "remote", "qualified"),
    [
        (
            ["-u", "origin", "HEAD"],
            None,
            ["-u", "origin", "HEAD:refs/heads/feat/issue-228"],
        ),
        (
            ["origin", "feat/issue-228"],
            None,
            ["origin", "HEAD:refs/heads/feat/issue-228"],
        ),
        (
            ["--quiet", "origin"],
            None,
            ["--quiet", "origin", "HEAD:refs/heads/feat/issue-228"],
        ),
        ([], "origin", ["origin", "HEAD:refs/heads/feat/issue-228"]),
        (
            ["-u", "--"],
            "origin",
            ["-u", "--", "origin", "HEAD:refs/heads/feat/issue-228"],
        ),
    ],
)
def test_job_branch_push_shorthand_is_fully_qualified(args, remote, qualified):
    ref = "refs/heads/feat/issue-228"
    assert push_refs.qualify_job_branch(args, ref, ref, remote) == qualified


@pytest.mark.parametrize(
    ("args", "allowed", "head"),
    [
        (["origin", "other"], "refs/heads/feat/issue-228", "refs/heads/feat/issue-228"),
        (
            ["origin", "HEAD:refs/heads/other"],
            "refs/heads/feat/issue-228",
            "refs/heads/feat/issue-228",
        ),
        (
            ["origin", "HEAD", "HEAD"],
            "refs/heads/feat/issue-228",
            "refs/heads/feat/issue-228",
        ),
        (["origin", "HEAD"], "refs/heads/feat/issue-228", "refs/heads/other"),
        (
            ["origin", "HEAD"],
            "refs/heads/feat/issue-228 refs/heads/other",
            "refs/heads/feat/issue-228",
        ),
        (["origin", "HEAD"], "refs/tags/feat/issue-228", "refs/tags/feat/issue-228"),
        (["--repo=origin"], "refs/heads/feat/issue-228", "refs/heads/feat/issue-228"),
        ([], "refs/heads/feat/issue-228", "refs/heads/feat/issue-228"),
    ],
)
def test_other_push_forms_are_not_qualified(args, allowed, head):
    assert push_refs.qualify_job_branch(args, allowed, head, None) == args


@pytest.mark.parametrize(
    ("values", "remotes", "expected"),
    [
        (
            {
                "branch.feat/issue-228.pushRemote": "publish",
                "remote.pushDefault": "default",
                "branch.feat/issue-228.remote": "upstream",
            },
            ["origin"],
            "publish",
        ),
        (
            {
                "remote.pushDefault": "default",
                "branch.feat/issue-228.remote": "upstream",
            },
            ["origin"],
            "default",
        ),
        ({"branch.feat/issue-228.remote": "upstream"}, ["origin"], "upstream"),
        ({}, ["upstream", "origin"], "origin"),
        ({}, ["publish"], "publish"),
        ({}, ["one", "two"], None),
    ],
)
def test_bare_push_remote_follows_git_precedence(values, remotes, expected):
    def git(*args, data=None):
        assert data is None
        if args[:2] == ("config", "--get"):
            value = values.get(args[2])
            return None if value is None else f"{value}\n".encode()
        assert args == ("remote",)
        return "".join(f"{remote}\n" for remote in remotes).encode()

    assert git_wrapper._push_remote(git, "refs/heads/feat/issue-228") == expected


def test_push_refs_pins_follow_tags_after_the_callers_own_config(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOP_PUSH_REFS", AUTHORING_REF)
    for name, value in (
        ("_paths", ["guard"]),
        ("_paused", False),
        ("_guarded", False),
        ("published", []),
    ):
        monkeypatch.setattr(git_wrapper, name, lambda *a, v=value: v)
    dry = []
    monkeypatch.setattr(
        git_wrapper, "_resolved", lambda *a: dry.append(a) or (RESOLVED, "")
    )
    own = ["-c", "push.followTags=true", "-C", str(tmp_path)]
    push = ["push", "origin", "HEAD:refs/heads/authoring/s1"]
    monkeypatch.setattr(git_wrapper.sys, "argv", ["git_wrapper", "git", *own, *push])
    seen = []

    def execv(path, argv):
        seen.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr(git_wrapper.os, "execv", execv)
    with pytest.raises(SystemExit):
        git_wrapper.main()
    pins = ["-c", "push.followTags=false", "-c", "push.recurseSubmodules=no"]
    assert seen == [["git", *own, *pins, *push]]
    assert dry == [("git", [*own, *pins], push[1:])]


@pytest.mark.parametrize(
    "args",
    [
        ["push", "origin", "HEAD:main"],
        ["push", "origin", "feat/x"],
        ["push", "origin", "HEAD:authoring/s1"],
        ["push", "--push-opt", "origin", "host:refs/heads/authoring/s1"],
    ],
)
def test_push_refs_stops_the_wrapper_before_git_runs(monkeypatch, tmp_path, args):
    monkeypatch.setenv("AUTOP_PUSH_REFS", AUTHORING_REF)
    code, ran = _wrapped(monkeypatch, tmp_path, *args)
    assert code == 1 and not ran


@pytest.mark.parametrize("own", [None, "refs/heads/main"])
def test_push_refs_are_the_brokers_not_the_environments(
    leased, monkeypatch, tmp_path, own
):
    # `env -u AUTOP_PUSH_REFS git push ...` and `AUTOP_PUSH_REFS=refs/heads/main
    # git push ...`: the broker's allowance still holds (spec 042 FR-038).
    _, job, plain = leased
    for name, value in (
        ("_paths", ["guard"]),
        ("_paused", False),
        ("_guarded", False),
        ("published", []),
    ):
        monkeypatch.setattr(git_wrapper, name, lambda *a, v=value: v)
    monkeypatch.setattr(git_wrapper, "_resolved", lambda *a: (RESOLVED, ""))
    if own is None:
        monkeypatch.delenv("AUTOP_PUSH_REFS", raising=False)
    else:
        monkeypatch.setenv("AUTOP_PUSH_REFS", own)
    with TokenBroker(plain.client, job, push_refs=AUTHORING_REF) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        main = _wrapped(monkeypatch, tmp_path, "push", "origin", "HEAD:refs/heads/main")
        assert main == (1, False)
        ours = _wrapped(
            monkeypatch, tmp_path, "push", "origin", f"HEAD:{AUTHORING_REF}"
        )
        assert ours == ((1, False) if own else (0, True))
        assert broker.issued == 0  # asking for the allowance mints no token


def test_job_branch_broker_refuses_another_branch_and_allows_its_own(
    leased, monkeypatch, tmp_path
):
    """Issue #203: an execution job's broker is the push-ref authority."""
    _, job, plain = leased
    job_ref = "refs/heads/feat/issue-203"
    for name, value in (
        ("_paths", ["guard"]),
        ("_paused", False),
        ("_guarded", False),
        ("published", []),
    ):
        monkeypatch.setattr(git_wrapper, name, lambda *a, v=value: v)

    def resolved(_real, _globals, args):
        destination = args[-1].partition(":")[2]
        return f"To x\n*\tHEAD:{destination}\t[new branch]\nDone\n", ""

    monkeypatch.setattr(git_wrapper, "_resolved", resolved)
    monkeypatch.delenv("AUTOP_PUSH_REFS", raising=False)
    with TokenBroker(plain.client, job, push_refs=job_ref) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        foreign = _wrapped(
            monkeypatch, tmp_path, "push", "origin", "HEAD:refs/heads/other"
        )
        own = _wrapped(monkeypatch, tmp_path, "push", "origin", f"HEAD:{job_ref}")
    assert foreign == (1, False)
    assert own == (0, True)


@pytest.mark.parametrize(
    ("push", "expected"),
    [
        (
            ["push", "-u", "origin", "HEAD"],
            ["push", "-u", "origin", "HEAD:refs/heads/feat/issue-228"],
        ),
        (
            ["push", "origin", "feat/issue-228"],
            ["push", "origin", "HEAD:refs/heads/feat/issue-228"],
        ),
        (
            ["push", "origin"],
            ["push", "origin", "HEAD:refs/heads/feat/issue-228"],
        ),
        (
            ["push"],
            ["push", "origin", "HEAD:refs/heads/feat/issue-228"],
        ),
    ],
)
def test_job_branch_broker_executes_qualified_shorthand(
    leased, monkeypatch, tmp_path, push, expected
):
    _, job, plain = leased
    job_ref = "refs/heads/feat/issue-228"
    for name, value in (
        ("_paths", ["guard"]),
        ("_paused", False),
        ("_guarded", False),
        ("published", []),
    ):
        monkeypatch.setattr(git_wrapper, name, lambda *a, v=value: v)
    monkeypatch.setattr(git_wrapper, "_symbolic_head", lambda _git: job_ref)
    monkeypatch.setattr(git_wrapper, "_push_remote", lambda _git, _head: "origin")
    resolved = []

    def resolve(_real, _globals, args):
        resolved.append(args)
        return f"To x\n*\tHEAD:{job_ref}\t[new branch]\nDone\n", ""

    monkeypatch.setattr(git_wrapper, "_resolved", resolve)
    monkeypatch.delenv("AUTOP_PUSH_REFS", raising=False)
    executed = []

    def execv(_path, argv):
        executed.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr(git_wrapper.os, "execv", execv)
    monkeypatch.setattr(
        git_wrapper.sys,
        "argv",
        ["git_wrapper", "git", "-C", str(tmp_path), *push],
    )
    with TokenBroker(plain.client, job, push_refs=job_ref) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        with pytest.raises(SystemExit) as done:
            git_wrapper.main()
    pins = ["-c", "push.followTags=false", "-c", "push.recurseSubmodules=no"]
    assert done.value.code == 0
    assert resolved == [expected[1:]]
    assert executed == [["git", "-C", str(tmp_path), *pins, *expected]]


@pytest.mark.parametrize("head", [None, "refs/heads/other"])
def test_job_branch_shorthand_is_refused_off_the_job_branch(
    leased, monkeypatch, tmp_path, head
):
    _, job, plain = leased
    job_ref = "refs/heads/feat/issue-228"
    monkeypatch.setattr(git_wrapper, "_symbolic_head", lambda _git: head)
    monkeypatch.setattr(
        git_wrapper,
        "_push_remote",
        lambda *_a: pytest.fail("foreign or detached HEAD needs no remote"),
    )
    monkeypatch.delenv("AUTOP_PUSH_REFS", raising=False)
    with TokenBroker(plain.client, job, push_refs=job_ref) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert _wrapped(monkeypatch, tmp_path, "push", "origin", "HEAD") == (
            1,
            False,
        )


def test_authoring_broker_does_not_qualify_push_shorthand(
    leased, monkeypatch, tmp_path
):
    _, job, plain = leased
    monkeypatch.delenv("AUTOP_PUSH_REFS", raising=False)
    monkeypatch.setattr(
        git_wrapper,
        "_symbolic_head",
        lambda *_a: pytest.fail("authoring shorthand must not be inspected"),
    )
    with TokenBroker(
        plain.client,
        job,
        gh_mode="authoring",
        push_refs=AUTHORING_REF,
    ) as broker:
        monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
        assert _wrapped(monkeypatch, tmp_path, "push", "origin", "HEAD") == (
            1,
            False,
        )


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_real_git_shim_publishes_only_the_job_branch_from_shorthand(leased, tmp_path):
    _, job, plain = leased
    repo, plain_env, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    branch = "feat/issue-228"
    job_ref = f"refs/heads/{branch}"
    _git(repo, plain_env, "switch", "-q", "-c", branch)
    _git(repo, plain_env, "remote", "add", "origin", str(remote))
    with TokenBroker(plain.client, job, push_refs=job_ref) as broker:
        env = job_env(broker, operator)
        shim = pathlib.Path(env["PATH"].split(os.pathsep)[0]) / "git"
        for push in (
            ["push", "-q", "-u", "origin", "HEAD"],
            ["push", "-q", "origin", branch],
            ["push", "-q"],
        ):
            subprocess.run([str(shim), *push], cwd=repo, env=env, check=True)
            refs = _git(remote, plain_env, "for-each-ref", "--format=%(refname)")
            assert refs == job_ref
            _git(remote, plain_env, "update-ref", "-d", job_ref)


def test_a_push_the_broker_cannot_allow_does_not_run(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("AUTOP_PUSH_REFS", raising=False)
    monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(tmp_path / "gone.sock"))
    code, ran = _wrapped(monkeypatch, tmp_path, "push", "origin", "HEAD:refs/heads/x")
    assert (code, ran) == (1, False)
    assert "the push did not run" in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_the_git_shim_asks_its_own_broker_with_the_variables_unset(leased, tmp_path):
    """The real shim, run with `env -u AUTOP_PUSH_REFS -u AUTOP_TOKEN_SOCKET`,
    still refuses a push the job's broker does not allow (FR-038)."""
    _, job, plain = leased
    repo, env0, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=env0, check=True)
    with TokenBroker(plain.client, job, push_refs=AUTHORING_REF) as broker:
        env = job_env(broker, operator)
        shim = pathlib.Path(env["PATH"].split(os.pathsep)[0]) / "git"
        env.pop("AUTOP_TOKEN_SOCKET")
        pushed = subprocess.run(
            [str(shim), "push", "-q", str(remote), "HEAD:refs/heads/main"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )
        assert pushed.returncode == 1
        assert f"may push only to {AUTHORING_REF}" in pushed.stderr
        assert _git(remote, env0, "for-each-ref") == ""
        subprocess.run(
            [str(shim), "push", "-q", str(remote), f"HEAD:{AUTHORING_REF}"],
            cwd=repo,
            env=env,
            check=True,
        )
    assert _git(remote, env0, "for-each-ref", "--format=%(refname)") == AUTHORING_REF


@pytest.mark.parametrize(
    ("remote", "urls"),
    [
        ("origin", [CONTROL_URL]),
        ("origin", [CONTROL_URL + ".git"]),
        ("ctl", ["https://github.com/Acme/Control/"]),
        ("origin", [CONTROL_URL, CONTROL_URL + ".git"]),
    ],
)
def test_push_repo_allows_the_control_repository(remote, urls):
    assert push_refs.repo_refused(remote, urls, CONTROL) is None


@pytest.mark.parametrize(
    ("remote", "urls"),
    [
        # Not a configured remote: a path or URL on the command line.
        ("/work/app", None),
        (CONTROL_URL, None),
        (None, None),
        ("origin", ["/work/app"]),
        ("origin", ["file:///work/control"]),
        ("origin", ["git@github.com:acme/control.git"]),
        ("origin", ["https://github.com/acme/app"]),
        ("origin", ["https://x@github.com/acme/control"]),
        ("origin", [CONTROL_URL, "/work/app"]),
        ("origin", []),
    ],
)
def test_push_repo_refuses_every_other_repository(remote, urls):
    refused = push_refs.repo_refused(remote, urls, CONTROL)
    assert refused and refused.count("\n") == 1
    assert CONTROL_URL in refused


def test_push_guard_refuses_a_read_repository():
    refused = push_refs.repo_refused(
        "origin", ["https://github.com/org/api.git"], "org/envoy"
    )
    assert refused and "https://github.com/org/envoy" in refused


@pytest.mark.parametrize(
    ("args", "remote"),
    [
        (["-q", "origin", "HEAD:refs/heads/x"], "origin"),
        (["--repo=ctl", "origin", "HEAD:refs/heads/x"], "origin"),
        (["-o", "x", "--", "/work/app", "HEAD:refs/heads/x"], "/work/app"),
        (["-fo", "x", "origin", "HEAD:refs/heads/x"], "origin"),
        (["--push-opt", "origin", "host:refs/heads/x"], None),
        (["-fo", "origin", "host:refs/heads/x"], "host:refs/heads/x"),
        (["--all"], None),
        ([], None),
    ],
)
def test_push_repo_reads_the_repository_git_pushes_to(args, remote):
    assert push_refs.repository(args) == remote


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_push_urls_are_resolved_the_way_git_pushes(tmp_path):
    """`insteadOf`, `pushInsteadOf` and `pushurl`, from the repository or the
    caller's own `-c`, all count: the URL checked is the one git writes to."""
    repo, env0, _ = _operator_repo(tmp_path)
    _git(repo, env0, "remote", "add", "ctl", CONTROL_URL + ".git")
    loc = ["-C", str(repo)]
    urls = git_wrapper._push_urls("git", loc, "ctl")
    assert push_refs.repo_refused("ctl", urls, CONTROL) is None
    other = str(tmp_path / "app.git")
    for own in (
        ["-c", f"url.{other}.insteadOf={CONTROL_URL}"],
        ["-c", f"url.{other}.pushInsteadOf={CONTROL_URL}"],
        ["-c", f"remote.ctl.pushurl={other}"],
    ):
        urls = git_wrapper._push_urls("git", [*loc, *own], "ctl")
        assert urls and push_refs.repo_refused("ctl", urls, CONTROL)
    assert git_wrapper._push_urls("git", loc, other) is None
    assert git_wrapper._push_urls("git", loc, CONTROL_URL) is None


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_the_git_shim_pushes_to_scratch_by_remote_and_literal_path(leased, tmp_path):
    _, job, plain_broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    with TokenBroker(
        plain_broker.client,
        job,
        push_refs=AUTHORING_REF,
        push_repo=CONTROL,
        push_scratch=True,
    ) as broker:
        remote = pathlib.Path(broker.scratch) / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        _git(repo, plain, "remote", "add", "origin", "fixture://control")
        _git(
            repo,
            plain,
            "config",
            f"url.{remote}.insteadOf",
            "fixture://control",
        )
        _git(repo, plain, "branch", "epic/feature", "side")
        env = job_env(broker, operator)
        subprocess.run(
            ["git", "push", "-q", "origin", "main"],
            cwd=repo,
            env=env,
            check=True,
        )
        subprocess.run(
            ["git", "push", "-q", "origin", "epic/feature"],
            cwd=repo,
            env=env,
            check=True,
        )
        subprocess.run(
            ["git", "push", "-q", str(remote), "side:refs/heads/literal"],
            cwd=repo,
            env=env,
            check=True,
        )
        refs = _git(remote, plain, "for-each-ref", "--format=%(refname)")
        assert set(refs.splitlines()) == {
            "refs/heads/epic/feature",
            "refs/heads/literal",
            "refs/heads/main",
        }


@pytest.mark.parametrize("rewrite", ["insteadOf", "pushInsteadOf"])
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_the_git_shim_refuses_a_literal_scratch_path_rewritten_outside(
    leased, tmp_path, rewrite
):
    _, job, plain_broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    outside = tmp_path / "outside.git"
    subprocess.run(["git", "init", "-q", "--bare", str(outside)], check=True)
    with TokenBroker(
        plain_broker.client,
        job,
        push_refs=AUTHORING_REF,
        push_repo=CONTROL,
        push_scratch=True,
    ) as broker:
        literal = pathlib.Path(broker.scratch) / "remote.git"
        pushed = subprocess.run(
            [
                "git",
                "-c",
                f"url.{outside}.{rewrite}={literal}",
                "push",
                "-q",
                str(literal),
                "main:refs/heads/main",
            ],
            cwd=repo,
            env=job_env(broker, operator),
            capture_output=True,
            text=True,
        )
        assert pushed.returncode == 1
        assert f"may push only to {AUTHORING_REF}" in pushed.stderr
    assert _git(outside, plain, "for-each-ref") == ""


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_the_git_shim_refuses_every_path_outside_broker_scratch(leased, tmp_path):
    _, job, plain_broker = leased
    repo, plain, operator = _operator_repo(tmp_path)
    outside = tmp_path / "outside.git"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(outside)], check=True)
    with TokenBroker(
        plain_broker.client,
        job,
        push_refs=AUTHORING_REF,
        push_repo=CONTROL,
        push_scratch=True,
    ) as broker:
        escape = pathlib.Path(broker.scratch) / "escape.git"
        escape.symlink_to(outside, target_is_directory=True)
        env = job_env(broker, operator)
        attempts = [
            (str(outside), env),
            (str(escape), env),
            (
                str(outside),
                {
                    key: value
                    for key, value in env.items()
                    if key != "AUTOP_TOKEN_SOCKET"
                },
            ),
            (str(outside), {**env, "TMPDIR": str(elsewhere)}),
        ]
        for target, attempt_env in attempts:
            pushed = subprocess.run(
                ["git", "push", "-q", target, f"HEAD:{AUTHORING_REF}"],
                cwd=repo,
                env=attempt_env,
                capture_output=True,
                text=True,
            )
            assert pushed.returncode == 1, target
            assert f"may push only to {CONTROL_URL}" in pushed.stderr
    assert _git(outside, plain, "for-each-ref") == ""


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_the_git_shim_refuses_a_qualified_push_git_matches_to_a_tag(leased, tmp_path):
    """With no `refs/heads/authoring/s1` on the remote, git matches
    `HEAD:refs/heads/authoring/s1` to an existing
    `refs/tags/refs/heads/authoring/s1`; the shim refuses that push rather
    than let it overwrite the tag (FR-038)."""
    _, job, plain = leased
    repo, env0, operator = _operator_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=env0, check=True)
    tag = f"refs/tags/{AUTHORING_REF}"
    _git(repo, env0, "push", "-q", str(remote), f"side:{tag}")
    before = _git(remote, env0, "for-each-ref")
    with TokenBroker(plain.client, job, push_refs=AUTHORING_REF) as broker:
        env = job_env(broker, operator)
        shim = pathlib.Path(env["PATH"].split(os.pathsep)[0]) / "git"
        pushed = subprocess.run(
            [str(shim), "push", "-qf", str(remote), f"HEAD:{AUTHORING_REF}"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )
    assert pushed.returncode == 1
    assert f"may push only to {AUTHORING_REF}, not {tag}" in pushed.stderr
    assert _git(remote, env0, "for-each-ref") == before


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_the_git_shim_refuses_a_push_to_another_repository(leased, tmp_path):
    """A push to the allowed ref of another prepared clone, by path or through
    a remote, never runs when the broker pins the control repository
    (FR-038)."""
    _, job, plain = leased
    repo, env0, operator = _operator_repo(tmp_path)
    other = tmp_path / "app.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], env=env0, check=True)
    _git(repo, env0, "remote", "add", "origin", str(other))
    _git(repo, env0, "remote", "add", "ctl", CONTROL_URL)
    _git(repo, env0, "config", "remote.ctl.pushurl", str(other))
    with TokenBroker(
        plain.client, job, push_refs=AUTHORING_REF, push_repo=CONTROL
    ) as broker:
        env = job_env(broker, operator)
        shim = pathlib.Path(env["PATH"].split(os.pathsep)[0]) / "git"
        env.pop("AUTOP_TOKEN_SOCKET")
        for target, own in (
            ([str(other)], []),
            ([f"file://{other}"], []),
            (["origin"], []),
            (["ctl"], []),
            (["ctl"], ["-c", f"url.{other}.insteadOf={CONTROL_URL}"]),
        ):
            pushed = subprocess.run(
                [str(shim), *own, "push", "-q", *target, f"HEAD:{AUTHORING_REF}"],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
            )
            assert pushed.returncode == 1, target
            assert f"may push only to {CONTROL_URL}" in pushed.stderr
        assert broker.issued == 0
    assert _git(other, env0, "for-each-ref") == ""


def test_gh_shim_runs_the_wrapper(leased):
    """The shim on PATH really launches the wrapper module (no real gh here,
    so it must refuse cleanly rather than fall through to some other gh)."""
    _, _, broker = leased
    env = job_env(broker, {"PATH": "/usr/bin:/bin", "HOME": "/tmp"})
    env.pop("AUTOP_REAL_GH", None)
    shim = pathlib.Path(env["PATH"].split(os.pathsep)[0]) / "gh"
    result = subprocess.run(
        [str(shim), "auth", "status"], capture_output=True, text=True, env=env
    )
    assert result.returncode == 4
    assert "only available inside a job" in result.stderr


# ── refusal evidence (core 0471f06 / f597b8d, adapted: D-A broker) ───────────


def test_client_names_a_422_refusal_but_not_a_validation_error():
    from autop_runner.client import PlaneError, Refused

    plane = FakePlane()
    plane.add_job(duration_seconds=0)
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    job = client.claim(wait_seconds=0, request_id="req-12345678")["job"]
    plane.refuse_tokens = "the project is paused; no publishing tokens"
    with pytest.raises(Refused) as refused:
        client.publishing_token(job)
    assert refused.value.reason == "the project is paused; no publishing tokens"
    # FastAPI's body validation is also a 422, with a list: not a refusal.
    plane.refuse_tokens = None
    import httpx

    bad = PlaneClient(
        "https://api.autop.test",
        CREDENTIAL,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(422, json={"detail": [{"loc": ["body"]}]})
        ),
    )
    with pytest.raises(PlaneError) as other:
        bad.publishing_token(job)
    assert not isinstance(other.value, Refused)


def test_broker_remembers_a_credential_refusal_without_a_token(leased):
    from autop_runner.credentials import broker as brokers

    plane, _, broker = leased
    mark = broker.mark()
    assert broker.refusal_since(mark) is None
    plane.refuse_tokens = "Autop Coder is not installed on this repository"
    answer = request_token(str(broker.socket_path))
    assert "token" not in answer
    refusal = broker.refusal_since(mark)
    assert refusal == brokers.Refusal(
        "credential", "Autop Coder is not installed on this repository"
    )
    # The environment finds its live broker; the probe drops a served token.
    assert brokers.for_env(job_env(broker, {"PATH": "/usr/bin"})) is broker
    plane.refuse_tokens = None
    assert broker.probe() is None and plane.tokens
    later = broker.mark()
    assert broker.refusal_since(later) is None


def test_a_stale_lease_refusal_is_fencing_and_loses_the_session():
    plane = FakePlane()
    plane.add_job(duration_seconds=0)
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    job = client.claim(wait_seconds=0, request_id="req-12345678")["job"]
    lost = []
    with TokenBroker(client, job, on_stale=lambda: lost.append(True)) as broker:
        plane.stale.add(job["attempt_id"])
        refusal = broker.probe()
    assert refusal is not None and refusal.kind == "fenced"
    assert lost == [True]


def test_a_plane_outage_is_not_a_credential_refusal(leased, monkeypatch):
    from autop_runner.credentials import broker as brokers

    plane, _, broker = leased
    monkeypatch.setattr(brokers, "UNAVAILABLE_BUDGET", 0.0)
    plane.down_for = 1
    refusal = broker.probe()
    assert refusal is not None and refusal.kind == "unavailable"


def test_a_stopped_broker_is_no_longer_found():
    from autop_runner.credentials import broker as brokers

    plane = FakePlane()
    plane.add_job(duration_seconds=0)
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    job = client.claim(wait_seconds=0, request_id="req-12345678")["job"]
    with TokenBroker(client, job) as broker:
        env = {"AUTOP_TOKEN_SOCKET": str(broker.socket_path)}
        assert brokers.for_env(env) is broker
    assert brokers.for_env(env) is None
    assert brokers.for_env({}) is None


def test_a_client_that_hangs_up_does_not_stop_the_broker(leased):
    """skills#2: a client that timed out before its answer broke the pipe on
    `sendall`, which ended the serving thread for the rest of the job."""
    import socket as sockets

    _, _, broker = leased
    with sockets.socket(sockets.AF_UNIX, sockets.SOCK_STREAM) as gone:
        gone.connect(str(broker.socket_path))
        gone.sendall(b"token\n")
    assert "token" in request_token(str(broker.socket_path), timeout=5)


def test_a_slow_mint_does_not_block_another_request(leased, monkeypatch):
    import threading

    _, _, broker = leased
    release, entered = threading.Event(), threading.Event()
    real = broker.client.publishing_token

    def slow_once(job):
        if not entered.is_set():
            entered.set()
            release.wait(10)
        return real(job)

    monkeypatch.setattr(broker.client, "publishing_token", slow_once)
    first: dict = {}
    waiter = threading.Thread(
        target=lambda: first.update(request_token(str(broker.socket_path)))
    )
    waiter.start()
    assert entered.wait(5)
    assert "token" in request_token(str(broker.socket_path), timeout=5)
    release.set()
    waiter.join(5)
    assert "token" in first


def test_a_full_backlog_is_retried_until_the_deadline(monkeypatch):
    from autop_runner.credentials import broker as brokers

    class Busy:
        def __init__(self, refusals):
            self.refusals, self.calls = refusals, 0

        def connect(self, _path):
            self.calls += 1
            if self.calls <= self.refusals:
                raise BlockingIOError(11, "Resource temporarily unavailable")

    monkeypatch.setattr(brokers.time, "sleep", lambda _s: None)
    busy = Busy(refusals=2)
    brokers._connect(busy, "/tmp/x.sock", brokers.time.monotonic() + 5)
    assert busy.calls == 3
    with pytest.raises(BlockingIOError):
        brokers._connect(Busy(refusals=99), "/tmp/x.sock", brokers.time.monotonic() - 1)


def test_a_short_plane_outage_is_ridden_out(leased, monkeypatch):
    """atc#188: a plane deploy answered 503 for 2m40s and every token
    request of the running job failed; the broker now waits it out."""
    plane, _, broker = leased
    monkeypatch.setattr(broker._stop, "wait", lambda _s: False)
    plane.down_for = 2
    answer = request_token(str(broker.socket_path), timeout=5)
    assert "token" in answer and plane.tokens


def test_an_outage_past_the_budget_is_reported(leased, monkeypatch):
    from autop_runner.credentials import broker as brokers

    plane, _, broker = leased
    monkeypatch.setattr(brokers, "UNAVAILABLE_BUDGET", 0.0)
    plane.down_for = 1
    refusal = broker.probe()
    assert refusal is not None and refusal.kind == "unavailable"


def test_a_stale_lease_is_never_retried(leased, monkeypatch):
    plane, job, broker = leased
    waits = []
    monkeypatch.setattr(broker._stop, "wait", lambda s: waits.append(s))
    plane.stale.add(job["attempt_id"])
    answer = request_token(str(broker.socket_path), timeout=5)
    assert "token" not in answer and waits == []
