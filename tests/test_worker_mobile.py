import pathlib

import pytest

from autop_runner.client import Refused
from autop_runner.config import MobileProfile
from autop_runner.mobile.probe import Check, Report
from autop_runner.worker import MOBILE_PROBE_SECONDS, Worker

BASE_REPORT = {
    "name": "mobile-mini",
    "os": "darwin",
    "arch": "arm64",
    "labels": [],
    "max_concurrent_jobs": 1,
    "repos_ready": [],
    "runtimes_ready": [],
}


class Client:
    def __init__(self):
        self.bodies = []
        self.refuse = False

    def register(self, body):
        self.bodies.append(body)
        if self.refuse:
            self.refuse = False
            raise Refused("temporarily unavailable")
        return {
            "runner_id": "runner-1",
            "protocol": 34,
            "capabilities": {"max_concurrent_jobs": 1},
        }


def _report(*ready, version="3.24.3"):
    checks = [
        Check("host", True, "macOS", ""),
        Check("flutter", bool(ready), "Flutter", ""),
    ]
    report = Report(checks)
    report.ready = list(ready)
    report.inventory = {"flutter": version}
    report.capabilities = lambda: list(report.ready)
    return report


class ProbeSequence:
    def __init__(self, *reports):
        self.reports = list(reports)
        self.calls = 0
        self.roots = []

    def probe(self, _profile, *, flutter_root):
        self.roots.append(flutter_root)
        report = self.reports[min(self.calls, len(self.reports) - 1)]
        self.calls += 1
        return report

    @staticmethod
    def inventory(report, _profile, _store):
        return dict(report.inventory)


def _worker(sequence, *, client=None, capabilities=None):
    client = client or Client()
    profile = MobileProfile(pathlib.Path("/android"), pathlib.Path("/java"), "3.24.3")
    return Worker(
        client,
        BASE_REPORT,
        sleep=lambda _seconds: None,
        mobile_profile=profile,
        mobile_store=pathlib.Path("/state/toolchains"),
        mobile_capabilities=capabilities,
        mobile_probe_fn=sequence.probe,
        mobile_inventory_fn=sequence.inventory,
    )


def _next_probe(worker):
    worker.probe_due(worker._mobile_probed_at + MOBILE_PROBE_SECONDS)


def test_register_body_carries_tools_and_versions():
    client = Client()
    capabilities = []
    sequence = ProbeSequence(_report("mobile-android", "mobile-ios"))
    worker = _worker(
        sequence,
        client=client,
        capabilities=capabilities,
    )

    assert worker.run(max_jobs=0) == 0
    assert client.bodies == [
        {
            **BASE_REPORT,
            "tools_ready": ["mobile-android", "mobile-ios"],
            "tool_checks": {"host": "ok", "flutter": "ok"},
            "tool_versions": {"flutter": "3.24.3"},
        }
    ]
    assert capabilities == [("mobile-android", "mobile-ios")]
    assert sequence.roots == [pathlib.Path("/state/toolchains")]


def test_changed_set_reregisters_once_unchanged_does_not():
    client = Client()
    worker = _worker(
        ProbeSequence(
            _report("mobile-android", "mobile-ios"),
            _report("mobile-android"),
            _report("mobile-android"),
        ),
        client=client,
    )
    worker.run(max_jobs=0)

    worker.probe_due(worker._mobile_probed_at + MOBILE_PROBE_SECONDS - 1)
    assert len(client.bodies) == 1
    _next_probe(worker)
    _next_probe(worker)

    assert [body["tools_ready"] for body in client.bodies] == [
        ["mobile-android", "mobile-ios"],
        ["mobile-android"],
    ]


def test_plain_runner_sends_no_keys_and_never_probes():
    client = Client()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("plain runner must not probe mobile tools")

    worker = Worker(
        client,
        BASE_REPORT,
        sleep=lambda _seconds: None,
        mobile_probe_fn=forbidden,
        mobile_inventory_fn=forbidden,
    )

    assert worker.run(max_jobs=0) == 0
    assert not (
        {"tools_ready", "tool_checks", "tool_versions"} & client.bodies[0].keys()
    )


def test_refused_reregistration_is_owed_and_retried():
    client = Client()
    worker = _worker(
        ProbeSequence(_report("mobile-ios"), _report("mobile-android")),
        client=client,
    )
    worker.run(max_jobs=0)
    client.refuse = True

    with pytest.raises(Refused):
        _next_probe(worker)

    assert worker._owed is not None
    assert worker._settle_owed()
    assert worker._owed is None
    assert [body["tools_ready"] for body in client.bodies] == [
        ["mobile-ios"],
        ["mobile-android"],
        ["mobile-android"],
    ]


def test_version_only_change_reregisters_once():
    client = Client()
    worker = _worker(
        ProbeSequence(
            _report("mobile-android", version="3.24.3"),
            _report("mobile-android", version="3.27.0"),
            _report("mobile-android", version="3.27.0"),
        ),
        client=client,
    )
    worker.run(max_jobs=0)

    _next_probe(worker)
    _next_probe(worker)

    assert [body["tool_versions"]["flutter"] for body in client.bodies] == [
        "3.24.3",
        "3.27.0",
    ]
