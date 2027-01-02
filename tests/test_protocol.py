from autop_runner import protocol
from autop_runner.client import PlaneClient
from tests.fakeplane import CREDENTIAL, FakePlane


def test_protocol_maximum_is_40():
    plane = FakePlane(plane_range=(16, 34))
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )

    registration = client.register({"name": "macmini-1"})

    assert protocol.PROTOCOL_MIN == 16
    assert protocol.PROTOCOL_MAX == 40
    assert protocol.SOLO_RUNNER == 39
    assert protocol.SOLO_GITHUB == 40
    assert protocol.READY_BLOCKER == 35
    assert plane.requests[0][1]["protocol_min"] == 16
    assert plane.requests[0][1]["protocol_max"] == 40
    assert registration["protocol"] == 34
    assert protocol.PROJECT_AUDIT == 24
    assert "project_audit" in protocol.FLOWS


def test_read_repositories_require_protocol_33():
    """Released max-32 runners must not claim read-repository packets."""
    assert protocol.READ_REPOS == 33 < protocol.PROTOCOL_MAX
    assert protocol.AUTOP_BLOCKERS == 34 < protocol.PROTOCOL_MAX


def test_protocol_26_names_epic_findings():
    assert protocol.EPIC_FINDINGS == 26 < protocol.PROTOCOL_MAX
