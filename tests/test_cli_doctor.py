import json
import pathlib

from autop_runner import cli
from autop_runner.mobile.probe import Check, Report

NAMES = (
    "host",
    "flutter",
    "java",
    "android-sdk",
    "android-licences",
    "android-emulator-image",
    "xcode",
    "xcode-first-launch",
    "ios-runtime",
    "cocoapods",
)


def _report(*, missing=()):
    checks = [
        Check(name, name not in missing, f"found {name}", f"fix {name}")
        for name in NAMES
    ]
    return Report(checks, {"flutter": "3.24.3"})


def test_lines_capabilities_and_exit_codes(monkeypatch, capsys):
    roots = []

    def probe(_profile, *, flutter_root):
        roots.append(flutter_root)
        return _report()

    monkeypatch.setattr(cli.mobile_probe, "probe", probe)
    assert cli.main(["runner", "doctor", "--config", "/missing/config.json"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "ok        host  found host"
    assert lines[-1] == "Capabilities: mobile-android, mobile-ios"
    assert roots == [pathlib.Path("/missing/toolchains")]

    monkeypatch.setattr(
        cli.mobile_probe,
        "probe",
        lambda _profile, **_kwargs: _report(missing={"cocoapods"}),
    )
    assert cli.main(["runner", "doctor"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert "missing   cocoapods  fix cocoapods" in lines
    assert lines[-1] == "Capabilities: mobile-android"


def test_json_output_only(monkeypatch, capsys):
    monkeypatch.setattr(
        cli.mobile_probe, "probe", lambda _profile, **_kwargs: _report()
    )
    assert cli.main(["runner", "doctor", "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload == {
        "capabilities": ["mobile-android", "mobile-ios"],
        "checks": [
            {
                "found": f"found {name}",
                "name": name,
                "ok": True,
                "remedy": f"fix {name}",
            }
            for name in NAMES
        ],
        "versions": {"flutter": "3.24.3"},
    }
