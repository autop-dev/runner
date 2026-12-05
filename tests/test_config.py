# Discovery tests below run real, local, offline `git init`/`remote add`
# against tmp_path directories instead of monkeypatching `subprocess.run`
# (the AGENTS.md default): the behaviour under test is `git`'s own handling
# of `-C` and its repo-selection env vars, which a mocked subprocess cannot
# exercise. No network access, no identity/config required, nothing beyond
# tmp_path is touched.
import json
import os
import pathlib
import subprocess

import pytest

from autop_runner import gitenv
from autop_runner.config import ConfigError, RunnerConfig, git_read_env
from tests.conftest import git_metadata


def test_valid_config_round_trips(valid_config, tmp_path):
    cfg = RunnerConfig.from_dict(valid_config)
    assert cfg.name == "macmini-1"
    assert cfg.labels == ("local-ssd",)
    assert cfg.max_concurrent_jobs == 2
    assert [r.full_name for r in cfg.repos] == ["autop-dev/example"]
    assert cfg.repos[0].workspace == tmp_path / "ws" / "example"
    assert cfg.runtimes == ("claude", "codex")
    assert [r.full_name for r in cfg.ready_repos()] == ["autop-dev/example"]


def test_discovery_skips_unsafe_clone_and_keeps_healthy_sibling(
    valid_config, tmp_path, monkeypatch
):
    repos = tmp_path / "repos"
    for name in ("bad", "good"):
        metadata = repos / name / ".git"
        git_metadata(metadata)
        (metadata / "config").write_text(
            '[remote "origin"]\nurl = https://github.com/acme/'
            + name
            + "\n"
            + ("uploadpack = /secret/program\n" if name == "bad" else "")
        )
    calls = []

    def run(argv, **kwargs):
        if argv[:3] == ["git", "config", "--file"]:
            assert argv[4:] == ["--no-includes", "--null", "--list"]
            output = (
                b"remote.origin.uploadpack\n/secret/program\0"
                if pathlib.Path(argv[3]).parent.parent.name == "bad"
                else b"remote.origin.url\nhttps://github.com/acme/good\0"
            )
            return subprocess.CompletedProcess(argv, 0, output, b"")
        calls.append(argv)
        assert argv[2] == str(repos / "good")
        return subprocess.CompletedProcess(argv, 0, "https://github.com/acme/good", "")

    monkeypatch.setattr(subprocess, "run", run)
    valid_config.update(repos={}, repos_dir=str(repos))
    cfg = RunnerConfig.from_dict(valid_config)
    assert [r.full_name for r in cfg.ready_repos()] == ["acme/good"]
    assert len(calls) == 1
    with pytest.raises(
        gitenv.UnsafeRepositoryConfig, match=r"remote\.origin\.uploadpack"
    ):
        cfg.clone_of("acme/bad")
    assert len(calls) == 1


def test_load_from_file(valid_config, tmp_path):
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(valid_config))
    assert RunnerConfig.load(path).name == "macmini-1"


def test_missing_workspace_is_not_ready(valid_config):
    valid_config["repos"]["autop-dev/example"]["workspace"] = "/nonexistent/path"
    cfg = RunnerConfig.from_dict(valid_config)
    assert cfg.ready_repos() == ()


def test_a_mapped_empty_directory_is_not_ready(valid_config, tmp_path):
    """Registration must not claim a repo the runner cannot work on: an
    explicit mapping to a directory with no `.git` is not a clone."""
    empty = tmp_path / "ws" / "empty"
    empty.mkdir()
    valid_config["repos"]["acme/empty"] = {"workspace": str(empty)}
    cfg = RunnerConfig.from_dict(valid_config)
    assert [r.full_name for r in cfg.ready_repos()] == ["autop-dev/example"]


@pytest.mark.parametrize(
    ("mutate", "field"),
    [
        (lambda c: c.update(schema_version=2), "schema_version"),
        (lambda c: c.update(name="Bad Name"), "name"),
        (lambda c: c.update(labels=["", "x"]), "labels"),
        (lambda c: c.update(max_concurrent_jobs=0), "max_concurrent_jobs"),
        (lambda c: c.update(max_concurrent_jobs=True), "max_concurrent_jobs"),
        (lambda c: c.update(repos={"not-a-repo": {"workspace": "/x"}}), "repos"),
        (lambda c: c.update(repos={"a/b": {"workspace": "relative"}}), "workspace"),
        (lambda c: c.update(repos={"a/b": {}}), "workspace"),
        (lambda c: c.update(runtimes=["gpt"]), "runtimes"),
    ],
)
def test_invalid_configs_name_the_field(valid_config, mutate, field):
    mutate(valid_config)
    with pytest.raises(ConfigError, match=field):
        RunnerConfig.from_dict(valid_config)


def test_load_errors_are_clear(tmp_path: pathlib.Path):
    with pytest.raises(ConfigError, match="not found"):
        RunnerConfig.load(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(ConfigError, match="not valid JSON"):
        RunnerConfig.load(bad)


def test_runtimes_are_deduplicated(valid_config):
    valid_config["runtimes"] = ["claude", "claude", "codex"]
    assert RunnerConfig.from_dict(valid_config).runtimes == ("claude", "codex")


def _git(cwd, *args):
    # Scrubbed env: a GIT_DIR inherited from a git hook (e.g. running the
    # suite from pre-commit) would otherwise redirect `git init` itself.
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, env=git_read_env()
    )


def test_repos_dir_is_optional_and_must_be_absolute(valid_config):
    assert RunnerConfig.from_dict(valid_config).repos_dir is None
    valid_config["repos_dir"] = "relative/dir"
    with pytest.raises(ConfigError, match="repos_dir must be absolute"):
        RunnerConfig.from_dict(valid_config)


def test_discovers_github_clones_under_repos_dir(valid_config, tmp_path):
    repos = tmp_path / "repos"
    good = repos / "app"
    good.mkdir(parents=True)
    _git(good, "init", "-q")
    _git(good, "remote", "add", "origin", "https://github.com/acme/app.git")
    ssh = repos / "ssh"
    ssh.mkdir()
    _git(ssh, "init", "-q")
    _git(ssh, "remote", "add", "origin", "git@github.com:acme/ssh.git")
    (repos / "notes").mkdir()  # not a repo
    valid_config["repos_dir"] = str(repos)
    cfg = RunnerConfig.from_dict(valid_config)
    ready = {r.full_name: r.workspace for r in cfg.ready_repos()}
    assert ready == {
        "autop-dev/example": tmp_path / "ws" / "example",  # explicit mapping
        "acme/app": good,
        "acme/ssh": ssh,
    }
    assert cfg.workspace_for("acme/app") == good
    absent = cfg.workspace_for("acme/absent")
    assert absent == repos / "acme" / "absent"  # where a clone would go
    assert cfg.workspace_for("AUTOP-DEV/example") == tmp_path / "ws" / "example"


def test_explicit_mapping_wins_over_a_discovered_clone(valid_config, tmp_path):
    repos = tmp_path / "repos"
    dup = repos / "example"
    dup.mkdir(parents=True)
    _git(dup, "init", "-q")
    _git(dup, "remote", "add", "origin", "https://github.com/autop-dev/example")
    valid_config["repos_dir"] = str(repos)
    cfg = RunnerConfig.from_dict(valid_config)
    assert [
        r.workspace for r in cfg.ready_repos() if r.full_name == "autop-dev/example"
    ] == [tmp_path / "ws" / "example"]


def test_workspace_for_without_repos_dir_is_none_for_unknown(valid_config):
    assert RunnerConfig.from_dict(valid_config).workspace_for("acme/absent") is None


def test_discover_scrubs_inherited_git_env(valid_config, tmp_path, monkeypatch):
    """An inherited absolute GIT_DIR overrides `-C <child>` in real git, so
    without scrubbing it every child would report clone a's origin (this was
    reproduced by hand: `GIT_DIR=<a>/.git git -C <b> remote get-url origin`
    prints a's URL). Both clones must still be discovered under their own
    names."""
    repos = tmp_path / "repos"
    a = repos / "a"
    a.mkdir(parents=True)
    _git(a, "init", "-q")
    _git(a, "remote", "add", "origin", "https://github.com/acme/a.git")
    b = repos / "b"
    b.mkdir(parents=True)
    _git(b, "init", "-q")
    _git(b, "remote", "add", "origin", "https://github.com/acme/b.git")
    monkeypatch.setenv("GIT_DIR", str(a / ".git"))
    valid_config["repos_dir"] = str(repos)
    cfg = RunnerConfig.from_dict(valid_config)
    ready = {r.full_name: r.workspace for r in cfg.ready_repos()}
    assert ready["acme/a"] == a
    assert ready["acme/b"] == b


@pytest.mark.parametrize(
    "full_name",
    ["acme/..", "acme/", "../../etc", "acme/.git"],
)
def test_workspace_for_rejects_malformed_names(valid_config, tmp_path, full_name):
    valid_config["repos_dir"] = str(tmp_path / "repos")
    cfg = RunnerConfig.from_dict(valid_config)
    assert cfg.workspace_for(full_name) is None


def test_discover_ignores_a_malformed_origin_name(valid_config, tmp_path):
    repos = tmp_path / "repos"
    bad = repos / "bad"
    bad.mkdir(parents=True)
    _git(bad, "init", "-q")
    _git(bad, "remote", "add", "origin", "https://github.com/../..")
    valid_config["repos_dir"] = str(repos)
    cfg = RunnerConfig.from_dict(valid_config)
    assert [r.full_name for r in cfg.ready_repos()] == ["autop-dev/example"]
    assert cfg.workspace_for("../..") is None


def test_workspace_for_checks_the_likely_path_before_scanning(valid_config, tmp_path):
    """<repos_dir>/<name> is checked directly first; a clone that lives under
    a differently-named directory is still found by falling back to a scan."""
    repos = tmp_path / "repos"
    elsewhere = repos / "renamed-dir"
    elsewhere.mkdir(parents=True)
    _git(elsewhere, "init", "-q")
    _git(elsewhere, "remote", "add", "origin", "https://github.com/acme/app.git")
    valid_config["repos_dir"] = str(repos)
    cfg = RunnerConfig.from_dict(valid_config)
    assert cfg.workspace_for("acme/app") == elsewhere


def test_discover_survives_unreadable_repos_dir(valid_config, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root bypasses permission bits")
    repos = tmp_path / "repos"
    repos.mkdir()
    repos.chmod(0o000)
    try:
        valid_config["repos_dir"] = str(repos)
        cfg = RunnerConfig.from_dict(valid_config)
        assert [r.full_name for r in cfg.ready_repos()] == ["autop-dev/example"]
    finally:
        repos.chmod(0o700)


def test_workspace_for_avoids_a_foreign_flat_clone(valid_config, tmp_path):
    """`workspace_for` is where prepare would clone; `clone_of` is only a
    clone proven to be the repo. A clone of other/app at `<repos_dir>/app`
    stays untouched while acme/app gets an owner-qualified destination."""
    repos = tmp_path / "repos"
    likely = repos / "app"
    likely.mkdir(parents=True)
    _git(likely, "init", "-q")
    _git(likely, "remote", "add", "origin", "https://github.com/other/app.git")
    valid_config["repos_dir"] = str(repos)
    cfg = RunnerConfig.from_dict(valid_config)
    assert cfg.clone_of("acme/app") is None
    assert cfg.workspace_for("acme/app") == repos / "acme" / "app"
    assert cfg.clone_of("OTHER/app") == likely
    assert cfg.clone_of("AUTOP-DEV/example") == tmp_path / "ws" / "example"
    assert cfg.clone_of("../..") is None


def test_origin_repo_name_parses_github_urls():
    from autop_runner.config import origin_repo_name, valid_full_name

    assert origin_repo_name("https://github.com/acme/app.git") == "acme/app"
    assert origin_repo_name("git@github.com:acme/app") == "acme/app"
    assert origin_repo_name("ssh://git@github.com/acme/app/") == "acme/app"
    assert origin_repo_name("https://gitlab.com/acme/app") is None
    assert origin_repo_name("https://github.com/../..") is None
    assert valid_full_name("acme/app") and not valid_full_name("acme/..")


def test_same_named_repos_are_discovered_in_both_layouts(valid_config, tmp_path):
    repos = tmp_path / "repos"
    flat = repos / "skills"
    nested = repos / "example-mail" / "skills"
    for path, name in [(flat, "autop-dev/skills"), (nested, "example-mail/skills")]:
        path.mkdir(parents=True)
        _git(path, "init", "-q")
        _git(path, "remote", "add", "origin", f"https://github.com/{name}.git")
    valid_config["repos_dir"] = str(repos)
    cfg = RunnerConfig.from_dict(valid_config)
    for name, path in [("autop-dev/skills", flat), ("example-mail/skills", nested)]:
        assert cfg.clone_of(name) == path
        assert cfg.workspace_for(name) == path
        assert any(
            r.full_name == name and r.workspace == path for r in cfg.ready_repos()
        )
    assert cfg.workspace_for("THIRD/skills") == repos / "third" / "skills"
