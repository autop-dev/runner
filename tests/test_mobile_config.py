import json

import pytest

from autop_runner.config import ConfigError, RunnerConfig


def test_block_loaded(valid_config, tmp_path):
    valid_config["mobile"] = {
        "android_home": str(tmp_path / "android"),
        "java_home": str(tmp_path / "java"),
        "flutter": "3.24.3",
    }
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(valid_config))
    profile = RunnerConfig.load(path).mobile
    assert profile is not None
    assert profile.android_home == tmp_path / "android"
    assert profile.java_home == tmp_path / "java"
    assert profile.flutter == "3.24.3"


def test_absent_block_is_none(valid_config):
    assert RunnerConfig.from_dict(valid_config).mobile is None


@pytest.mark.parametrize(
    ("mobile", "key"),
    [
        ([], "block"),
        (None, "block"),
        ({"java_home": "/java", "flutter": "3.24.3"}, "android_home"),
        (
            {"android_home": "relative", "java_home": "/java", "flutter": "3.24.3"},
            "android_home",
        ),
        (
            {"android_home": "/sdk", "java_home": "/java", "flutter": "stable"},
            "flutter",
        ),
    ],
)
def test_malformed_block_names_key(valid_config, mobile, key):
    valid_config["mobile"] = mobile
    with pytest.raises(ConfigError, match=rf"mobile\.{key}"):
        RunnerConfig.from_dict(valid_config)


@pytest.mark.parametrize("key", ["android_home", "java_home"])
def test_unresolvable_mobile_user_path_names_key(valid_config, key):
    valid_config["mobile"] = {
        "android_home": "/sdk",
        "java_home": "/java",
        "flutter": "3.24.3",
    }
    valid_config["mobile"][key] = "~autop-user-that-does-not-exist/jdk"

    with pytest.raises(ConfigError, match=rf"mobile\.{key}"):
        RunnerConfig.from_dict(valid_config)
