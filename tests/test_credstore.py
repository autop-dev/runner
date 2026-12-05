import os
import stat

import pytest

from autop_runner import credstore


def test_save_is_0600_and_repr_hides_the_token(tmp_path):
    path = tmp_path / "deep" / "cred.json"
    cred = credstore.Credential("https://api.autop.test", "r1", "autop_runner_secret")
    credstore.save(path, cred)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert "secret" not in repr(credstore.load(path, env={}))


def test_environment_wins_and_must_be_complete(tmp_path):
    env = {"AUTOP_RUNNER_TOKEN": "t", "AUTOP_URL": "https://x.test"}
    assert credstore.load(tmp_path / "none", env=env).token == "t"
    with pytest.raises(credstore.CredentialError, match="AUTOP_URL"):
        credstore.load(tmp_path / "none", env={"AUTOP_RUNNER_TOKEN": "t"})


def test_missing_file_says_how_to_fix(tmp_path):
    with pytest.raises(credstore.CredentialError, match="autop runner enroll"):
        credstore.load(tmp_path / "none", env={})


def test_token_env_is_removed_after_load(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOP_RUNNER_TOKEN", "runner-secret")
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", "enroll-secret")
    monkeypatch.setenv("AUTOP_URL", "https://api.autop.test")
    credential = credstore.load(tmp_path / "none")
    assert credential.token == "runner-secret"
    assert "AUTOP_RUNNER_TOKEN" not in os.environ
    assert "AUTOP_ENROLL_TOKEN" not in os.environ
